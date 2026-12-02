"""Exercise run()'s subprocess construction and launch results."""

from __future__ import annotations

import os
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from unittest import mock

import pytest
from process_support import replace_process_environment

from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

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
