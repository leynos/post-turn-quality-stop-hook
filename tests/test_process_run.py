"""Exercise run()'s subprocess construction and launch results."""

from __future__ import annotations

import os
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from branch_support import gate_ports
from observer_support import no_warnings as _no_warnings
from process_support import replace_process_environment
from quality_support import (
    UnusedRepositoryFacts,
    UnusedRepositoryOperationsFactory,
)

from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream as upstream_mod
from post_turn_quality_stop_hook.preparation_git import GitRepositoryPreparation

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.state import GitFacts

#: The status the real child in ``TestRunConstruction`` exits with, so the
#: assertion proves the child's status is propagated rather than remapped.
_CHILD_EXIT_STATUS = 7


class TestRunConstruction:
    """Tests for the subprocess call ``run`` constructs."""

    def test_subprocess_run_receives_the_full_argument_set(
        self, tmp_path: Path
    ) -> None:
        """The child starts in text mode with the enriched environment."""
        environ = {"PATH": "/snapshot/bin", "HOME": str(tmp_path), "KEEP": "1"}
        completed = subprocess.CompletedProcess(
            args=["tool", "--flag"], returncode=3, stdout="out", stderr="err"
        )
        expected_env = process_mod._subprocess_env(environ=environ)

        with mock.patch.object(
            process_mod.subprocess, "run", return_value=completed
        ) as subprocess_run:
            result = process_mod.run(["tool", "--flag"], tmp_path, environ=environ)

        subprocess_run.assert_called_once_with(
            ["tool", "--flag"],
            cwd=str(tmp_path),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            env=expected_env,
        )
        assert isinstance(result, process_mod.LaunchedProcess), (
            f"expected a LaunchedProcess but got {type(result)!r}"
        )
        assert result.launched is True, "a completed command must report as launched"
        assert (
            result.args,
            result.returncode,
            result.stdout,
            result.stderr,
        ) == (["tool", "--flag"], 3, "out", "err"), (
            "the completed process must be returned unchanged"
        )

    def test_the_environment_builder_receives_the_resolved_inputs(
        self, tmp_path: Path
    ) -> None:
        """``run`` passes its unset, environ and home through to the builder."""
        sentinel_env = {"PATH": "/sentinel"}
        completed = subprocess.CompletedProcess(
            args=["tool"], returncode=0, stdout="", stderr=""
        )
        environ = {"PATH": "/snapshot/bin", "HOME": str(tmp_path)}

        with (
            mock.patch.object(
                process_mod, "_subprocess_env", return_value=sentinel_env
            ) as build_env,
            mock.patch.object(
                process_mod.subprocess, "run", return_value=completed
            ) as subprocess_run,
        ):
            process_mod.run(["tool"], tmp_path, unset=("DROP",), environ=environ)

        build_env.assert_called_once_with(("DROP",), environ=environ, home=None)
        assert subprocess_run.call_args.kwargs["env"] is sentinel_env, (
            "the environment built for this launch must be the one supplied"
        )

    def test_a_started_command_returns_text_and_does_not_raise_on_failure(
        self, tmp_path: Path
    ) -> None:
        """A non-zero exit is data, and captured output is decoded text."""
        script = f"import sys; print('hello'); sys.exit({_CHILD_EXIT_STATUS})"
        result = process_mod.run([sys.executable, "-c", script], tmp_path)

        assert result.returncode == _CHILD_EXIT_STATUS, (
            f"expected the child's status {_CHILD_EXIT_STATUS} but got"
            f" {result.returncode!r}"
        )
        assert isinstance(result.stdout, str), (
            f"text mode must decode stdout, got {type(result.stdout)!r}"
        )
        assert result.stdout == "hello\n", (
            f"expected the child's output but got {result.stdout!r}"
        )
        assert isinstance(result, process_mod.LaunchedProcess)
        assert result.launched is True, "a child that ran must report as launched"

    def test_invalid_utf8_output_is_replaced_not_raised(self, tmp_path: Path) -> None:
        """Undecodable output keeps a diagnostic instead of aborting the hook."""
        result = process_mod.run(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok\\xff')"],
            tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout == "ok\ufffd", (
            f"expected replacement decoding but got {result.stdout!r}"
        )

    def test_an_explicit_home_supplies_the_child_path(self, tmp_path: Path) -> None:
        """``run(home=...)`` adds that home's tool directories, not another's."""
        explicit_home = tmp_path / "explicit"
        (explicit_home / ".local" / "bin").mkdir(parents=True)
        script = "import os; print(os.environ['PATH'])"

        result = process_mod.run(
            [sys.executable, "-c", script],
            tmp_path,
            environ={"PATH": "/usr/bin"},
            home=explicit_home,
        )

        assert result.returncode == 0, result.stderr
        entries = result.stdout.strip().split(os.pathsep)
        assert str(explicit_home / ".local" / "bin") in entries, (
            f"the explicit home's tool dir must reach the child, got {entries!r}"
        )
        assert "/usr/bin" in entries, "the snapshot's PATH must survive"

    def test_a_direct_caller_with_a_home_does_not_add_the_live_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A named HOME means there is no need to fall back to the live home."""
        snapshot_home = tmp_path / "snapshot"
        live_home = tmp_path / "live"
        (snapshot_home / ".local" / "bin").mkdir(parents=True)
        (live_home / ".local" / "bin").mkdir(parents=True)
        monkeypatch.setattr(process_mod, "_live_home", lambda: live_home)
        replace_process_environment(
            monkeypatch, {"PATH": "/usr/bin", "HOME": str(snapshot_home)}
        )
        script = "import os; print(os.environ['PATH'])"

        result = process_mod.run([sys.executable, "-c", script], tmp_path)

        assert result.returncode == 0, result.stderr
        entries = result.stdout.strip().split(os.pathsep)
        assert str(snapshot_home / ".local" / "bin") in entries, (
            f"the snapshot's home must decide the tool dirs, got {entries!r}"
        )
        assert str(live_home / ".local" / "bin") not in entries, (
            f"the live home must not be consulted when HOME is named, got {entries!r}"
        )

    def test_a_timed_command_receives_the_explicit_home(self, tmp_path: Path) -> None:
        """The timeout path passes the same home as an untimed launch."""
        explicit_home = tmp_path / "explicit"
        (explicit_home / ".local" / "bin").mkdir(parents=True)
        script = "import os; print(os.environ['PATH'])"

        result = process_mod.run(
            [sys.executable, "-c", script],
            tmp_path,
            timeout=10.0,
            environ={"PATH": "/usr/bin"},
            home=explicit_home,
        )

        assert result.returncode == 0, result.stderr
        entries = result.stdout.strip().split(os.pathsep)
        assert str(explicit_home / ".local" / "bin") in entries, (
            f"the timed path must pass the explicit home, got {entries!r}"
        )

    def test_a_direct_caller_leaves_the_process_path_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct child gains the tool dir without mutating the live PATH."""
        live_home = tmp_path / "live"
        tool_dir = live_home / ".local" / "bin"
        tool_dir.mkdir(parents=True)
        replace_process_environment(
            monkeypatch, {"PATH": "/usr/bin", "HOME": str(live_home)}
        )
        before = dict(process_mod.os.environ)
        script = "import os; print(os.environ['PATH'], end='')"

        result = process_mod.run([sys.executable, "-c", script], tmp_path)

        assert result.returncode == 0, result.stderr
        entries = result.stdout.split(os.pathsep)
        assert str(tool_dir) in entries, (
            f"the child must receive the tool dir, got {entries!r}"
        )
        assert process_mod.os.environ["PATH"] == before["PATH"], (
            "the live process PATH must be unchanged, got"
            f" {process_mod.os.environ['PATH']!r} instead of {before['PATH']!r}"
        )
        assert dict(process_mod.os.environ) == before, (
            "building the child environment must not mutate the live environment"
        )

    def test_a_real_child_reports_stderr_cwd_and_the_complete_path(
        self, tmp_path: Path
    ) -> None:
        """The child runs in the cwd and receives the full enriched PATH."""
        explicit_home = tmp_path / "explicit"
        (explicit_home / ".local" / "bin").mkdir(parents=True)
        script = (
            "import os, sys\n"
            "print(os.getcwd(), file=sys.stderr)\n"
            "print(os.environ['PATH'], end='')\n"
        )

        result = process_mod.run(
            [sys.executable, "-c", script],
            tmp_path,
            environ={"PATH": "/usr/bin"},
            home=explicit_home,
        )

        assert result.returncode == 0, result.stderr
        assert result.stderr == f"{tmp_path.resolve()}\n", (
            f"expected the child's cwd on stderr but got {result.stderr!r}"
        )
        entries = result.stdout.split(os.pathsep)
        expected = [str(explicit_home / ".local" / "bin"), "/usr/bin"]
        assert entries == expected, (
            f"expected the complete child PATH {expected!r} but got {entries!r}"
        )


class TestLaunchedProcessDefaults:
    """The synthetic result's defaults are the values callers compare."""

    def test_default_streams_are_empty_and_the_command_is_launched(self) -> None:
        """A directly built result defaults to empty streams and launched."""
        result = process_mod.LaunchedProcess(args=["tool"], returncode=0)

        assert result.stdout == "", f"expected empty stdout but got {result.stdout!r}"
        assert result.stderr == "", f"expected empty stderr but got {result.stderr!r}"
        assert result.launched is True, "a directly built result ran"
        assert result.disk_exhausted is False, (
            "a directly built result has no disk classification"
        )


def _unused_upstream_source(
    _repo: Path,
    _facts: GitFacts | None,
    _observer: object,
) -> upstream_mod.GitUpstreamHeadSource:
    """Build a port that a preparation failure must never consult."""
    return upstream_mod.GitUpstreamHeadSource(
        _repo,
        _facts,
        refresh_upstream=True,
        fetch_timeout_seconds=10.0,
        on_warning=lambda _message: None,
    )


class TestRunOSError:
    """Tests for run() handling of OSError (e.g. missing cwd)."""

    def test_nonexistent_cwd_returns_error(self) -> None:
        """run() with a nonexistent cwd returns rc=1 instead of raising."""
        missing_path = Path("/nonexistent/path")
        result = process_mod.run(["git", "status"], missing_path)
        assert result.returncode == 1, (
            f"expected returncode 1 for missing cwd but got {result.returncode!r}"
        )
        assert result.args == ["git", "status"], (
            f"expected args preserved but got {result.args!r}"
        )
        assert result.stdout == "", f"expected empty stdout but got {result.stdout!r}"
        assert result.stderr, "expected stderr to describe missing cwd"
        assert str(missing_path) in result.stderr, (
            f"expected missing path in stderr but got {result.stderr!r}"
        )
        assert isinstance(result, process_mod.LaunchedProcess)
        assert result.launched is False, (
            "a synthetic launch failure must say the command never started"
        )

    def test_a_cwd_that_is_a_file_returns_a_launch_failure(
        self, tmp_path: Path
    ) -> None:
        """A non-directory cwd is answered like every other launch failure."""
        not_a_directory = tmp_path / "not-a-directory"
        not_a_directory.write_text("a file, not a directory", encoding="utf-8")

        result = process_mod.run(["git", "status"], not_a_directory)

        assert result.returncode == 1, (
            f"expected returncode 1 for a file cwd but got {result.returncode!r}"
        )
        assert result.args == ["git", "status"], (
            f"expected args preserved but got {result.args!r}"
        )
        assert result.stdout == "", f"expected empty stdout but got {result.stdout!r}"
        assert str(not_a_directory) in result.stderr, (
            f"expected the cwd in stderr but got {result.stderr!r}"
        )
        assert isinstance(result, process_mod.LaunchedProcess)
        assert result.launched is False, (
            "a synthetic launch failure must say the command never started"
        )

    def test_a_missing_executable_outside_the_cwd_still_raises(
        self, tmp_path: Path
    ) -> None:
        """Only a missing cwd becomes a synthetic result, not a missing tool."""
        with pytest.raises(FileNotFoundError):
            process_mod.run(["definitely-not-an-installed-executable"], tmp_path)

    def test_a_controlled_mismatched_filename_still_raises(
        self, tmp_path: Path
    ) -> None:
        """A controlled failure whose filename is not the cwd is re-raised."""
        expected = FileNotFoundError(
            2, "No such file or directory", "another-executable"
        )
        with (
            mock.patch.object(process_mod.subprocess, "run", side_effect=expected),
            pytest.raises(FileNotFoundError),
        ):
            process_mod.run(["tool"], tmp_path)

    @pytest.mark.parametrize(
        ("exception", "command", "cwd_for"),
        [
            (
                lambda path: FileNotFoundError(
                    2, "No such file or directory", str(path / "missing")
                ),
                ["tool", "--flag"],
                lambda path: path / "missing",
            ),
            (
                lambda path: NotADirectoryError(20, "Not a directory", "/elsewhere"),
                ["tool"],
                lambda path: path,
            ),
        ],
        ids=["file-not-found-cwd", "not-a-directory-elsewhere"],
    )
    def test_a_converted_oserror_reports_every_field(
        self,
        tmp_path: Path,
        exception: typ.Callable[[Path], OSError],
        command: list[str],
        cwd_for: typ.Callable[[Path], Path],
    ) -> None:
        """A converted failure preserves its exception text and every field."""
        expected = exception(tmp_path)

        with mock.patch.object(process_mod.subprocess, "run", side_effect=expected):
            result = process_mod.run(command, cwd_for(tmp_path))

        assert result.args == command
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == str(expected), (
            f"expected the exception text {str(expected)!r} but got {result.stderr!r}"
        )
        assert isinstance(result, process_mod.LaunchedProcess)
        assert result.launched is False

    def test_a_filename_less_file_not_found_matches_the_dot_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing filename names the cwd ``.`` rather than a phantom path."""
        # mutmut's stats trampoline resolves its source paths against the live
        # working directory, so the directory this test switches to needs a
        # stand-in package entry.
        (tmp_path / "post_turn_quality_stop_hook").mkdir()
        monkeypatch.chdir(tmp_path)
        missing = FileNotFoundError(2, "No such file or directory")

        with mock.patch.object(process_mod.subprocess, "run", side_effect=missing):
            result = process_mod.run(["tool"], Path())

        assert result.returncode == 1, (
            f"a filename-less cwd failure must be synthetic, got {result!r}"
        )
        assert isinstance(result, process_mod.LaunchedProcess)
        assert result.launched is False

    def test_run_stop_checks_nonexistent_cwd(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Full pipeline exits cleanly when start_cwd does not exist."""
        with mock.patch("shutil.which", return_value="/usr/bin/git"):
            rc = pipeline_mod.run_stop_checks(
                Path("/nonexistent/path"),
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=GitRepositoryPreparation,
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=UnusedRepositoryOperationsFactory(),
                warn=_no_warnings,
            )
        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert capsys.readouterr().out == "", (
            "expected no hook output when start_cwd does not exist"
        )
