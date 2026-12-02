"""Exercise the subprocess environment and run() error fallbacks."""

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


def _replace_process_environment(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str]
) -> None:
    """Replace the process environment while keeping mutmut's marker visible.

    mutmut decides which instrumented function ran by reading
    ``MUTANT_UNDER_TEST`` at call time. A test that replaces ``os.environ``
    wholesale would hide the marker, so its calls would never be associated
    with the mutant they exercise.
    """
    replacement = dict(environ)
    marker = os.environ.get("MUTANT_UNDER_TEST")
    if marker is not None:
        replacement["MUTANT_UNDER_TEST"] = marker
    monkeypatch.setattr(process_mod.os, "environ", replacement)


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

    def test_a_filename_less_file_not_found_matches_the_dot_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing filename names the cwd ``.`` rather than a phantom path."""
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


# ---------------------------------------------------------------------------
# is_executable_available
# ---------------------------------------------------------------------------


class TestWindowsLookup:
    """The Windows walk honours the snapshot's suffixes and qualified names."""

    @staticmethod
    def _names(executable: str, suffixes: list[str]) -> list[str]:
        """Return the candidate names the Windows lookup would try."""
        return process_mod._candidate_names(executable, suffixes)

    def test_an_unsuffixed_name_does_not_precede_its_suffixed_variants(self) -> None:
        """An extensionless script is not a candidate when PATHEXT names .exe.

        Windows would not load it, and trying it first would pick a file the
        loader rejects over a valid ``make.exe``.
        """
        names = self._names("make", [".exe", ".cmd"])

        assert names == ["make.exe", "make.cmd"], names
        assert "make" not in names

    def test_a_permitted_suffix_is_tried_before_the_variants(self) -> None:
        """A name that already ends in a permitted suffix is tried as written."""
        names = self._names("make.exe", [".exe"])

        assert names[0] == "make.exe"

    def test_a_directory_qualified_name_is_not_searched(self) -> None:
        """A qualified name describes one entry, not every PATH element."""
        assert process_mod._has_directory("tools" + os.sep + "make.exe")
        assert not process_mod._has_directory("make")


class TestIsExecutableAvailable:
    """The executable probe never fails on an environment without PATH."""

    def test_an_environment_without_path_uses_the_standard_search_path(
        self,
    ) -> None:
        """No PATH and no home must fall back to os.defpath, not raise.

        The real environment builder runs; only ``shutil.which`` is stubbed.
        A stubbed builder returning ``{"NO_COLOR": "1"}`` would also pass if
        the builder actually inserted ``PATH=""``, because the empty string
        would never reach the fallback this test exists to guard.
        """
        with mock.patch.object(
            process_mod.shutil, "which", return_value="/usr/bin/git"
        ) as which:
            assert process_mod.is_executable_available("git", environ={}) is True

        (
            which.assert_called_once_with("git", path=os.defpath),
            ("a missing PATH must fall back to the search path shutil.which uses"),
        )

    def test_a_direct_probe_searches_the_live_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A probe with no snapshot looks where a direct launch will look.

        ``run`` keeps the live home for this caller, so the probe must too; a
        probe that answered ``False`` would reject a driver that the launch
        which follows it can start.
        """
        live_home = tmp_path / "live"
        tool_dir = live_home / ".local" / "bin"
        tool_dir.mkdir(parents=True)
        monkeypatch.setattr(process_mod, "_live_home", lambda: live_home)
        _replace_process_environment(monkeypatch, {"PATH": "/usr/bin"})

        recorded: dict[str, str | None] = {}

        def which(executable: str, *, path: str | None = None) -> str | None:
            """Record the search path and claim the tool was found."""
            recorded.update(executable=executable, path=path)
            return "/found"

        monkeypatch.setattr(process_mod.shutil, "which", which)

        assert process_mod.is_executable_available("netsuke") is True

        entries = (recorded["path"] or "").split(os.pathsep)
        assert str(tool_dir) in entries, (
            "a direct probe must search the live home's tool directory, got "
            f"{entries!r}"
        )

    def test_a_resolved_path_decides_availability(self) -> None:
        """A PATH the child would receive is used unchanged when present."""
        with (
            mock.patch.object(
                process_mod,
                "_subprocess_env",
                return_value={"PATH": "/opt/tools/bin"},
            ),
            mock.patch.object(process_mod.shutil, "which", return_value=None) as which,
        ):
            assert process_mod.is_executable_available("make") is False

        which.assert_called_once_with("make", path="/opt/tools/bin")

    def test_a_supplied_environment_decides_availability(self) -> None:
        """A probe uses the snapshot, not a PATH the process changed since.

        The embedding process can change ``PATH`` after the hook captured its
        environment. A probe that read the live process would then reject an
        executable the captured ``PATH`` still names, so the snapshot must
        decide the answer.
        """
        captured = {"PATH": "/captured/bin", "HOME": "/captured/home"}
        with (
            mock.patch.dict(os.environ, {"PATH": "/live/bin"}),
            mock.patch.object(
                process_mod.shutil, "which", return_value="/captured/bin/make"
            ) as which,
        ):
            assert process_mod.is_executable_available("make", environ=captured) is True

        which.assert_called_once_with("make", path="/captured/bin")

    def test_the_answer_tracks_what_which_finds(self) -> None:
        """Availability is exactly whether which resolved the executable."""
        with (
            mock.patch.object(
                process_mod,
                "_subprocess_env",
                return_value={"PATH": "/opt/tools/bin"},
            ),
            mock.patch.object(
                process_mod.shutil, "which", return_value="/opt/tools/bin/git"
            ),
        ):
            assert process_mod.is_executable_available("git") is True


# ---------------------------------------------------------------------------
# _subprocess_env
# ---------------------------------------------------------------------------


_EXTRA_DIR_PARTS = (
    (".local", "bin"),
    (".bun", "bin"),
    (".cargo", "bin"),
    (".lody", "bin"),
    ("go", "bin"),
)


class TestSubprocessEnv:
    """Tests for _subprocess_env() PATH enrichment.

    Kills the ``_subprocess_env`` PATH-enrichment survivors tracked in #30.
    """

    def test_prepends_each_tool_dir_once_in_order(self, tmp_path: Path) -> None:
        """Existing tool dirs are prepended, longest-standing last, once each."""
        for parts in _EXTRA_DIR_PARTS:
            tmp_path.joinpath(*parts).mkdir(parents=True)

        entries = process_mod._subprocess_env(
            environ={"HOME": str(tmp_path), "PATH": "/usr/bin"}
        )["PATH"].split(os.pathsep)

        # extra_dirs are inserted at index 0 in list order, so the final
        # ordering reverses them and places the pre-existing PATH last.
        expected = [
            str(tmp_path.joinpath("go", "bin")),
            str(tmp_path.joinpath(".lody", "bin")),
            str(tmp_path.joinpath(".cargo", "bin")),
            str(tmp_path.joinpath(".bun", "bin")),
            str(tmp_path.joinpath(".local", "bin")),
            "/usr/bin",
        ]
        assert entries == expected, f"expected {expected!r} but got {entries!r}"

    def test_handles_unset_path(self, tmp_path: Path) -> None:
        """An unset PATH defaults to empty, so only tool dirs are added."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.mkdir(parents=True)

        entries = process_mod._subprocess_env(environ={"HOME": str(tmp_path)})[
            "PATH"
        ].split(os.pathsep)

        # env.get("PATH", "") must default to "", whose split yields [""].
        assert entries == [str(local_bin), ""], (
            f"expected only the tool dir and the empty tail but got {entries!r}"
        )

    def test_a_file_named_like_a_tool_dir_is_not_added(self, tmp_path: Path) -> None:
        """Only directories are prepended; a file of the same name is ignored."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("not a directory", encoding="utf-8")

        entries = process_mod._subprocess_env(
            environ={"HOME": str(tmp_path), "PATH": "/usr/bin"}
        )["PATH"].split(os.pathsep)

        assert entries == ["/usr/bin"], (
            f"a file must not be treated as a tool directory, got {entries!r}"
        )

    def test_an_empty_path_keeps_its_empty_entry(self, tmp_path: Path) -> None:
        """An explicitly empty PATH still yields its empty entry after the tools."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.mkdir(parents=True)

        entries = process_mod._subprocess_env(
            environ={"HOME": str(tmp_path), "PATH": ""}
        )["PATH"].split(os.pathsep)

        assert entries == [str(local_bin), ""], (
            f"expected the tool dir before the empty entry but got {entries!r}"
        )

    def test_existing_entries_keep_their_order_and_repeats(
        self, tmp_path: Path
    ) -> None:
        """The existing PATH is preserved; only missing tool dirs are added."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.mkdir(parents=True)
        existing = [str(local_bin), "/usr/bin", "/usr/bin", "/bin"]

        entries = process_mod._subprocess_env(
            environ={"HOME": str(tmp_path), "PATH": os.pathsep.join(existing)}
        )["PATH"].split(os.pathsep)

        assert entries == existing, (
            f"existing entries must keep their order and repeats, got {entries!r}"
        )

    def test_the_supplied_mapping_is_copied_not_mutated(self, tmp_path: Path) -> None:
        """The caller's mapping is unchanged and stays a separate object."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.mkdir(parents=True)
        snapshot = {"HOME": str(tmp_path), "PATH": "/usr/bin", "KEEP": "yes"}

        env = process_mod._subprocess_env(environ=snapshot)

        assert env is not snapshot, "the builder must return its own mapping"
        assert env["KEEP"] == "yes", "unrelated variables must survive the copy"
        assert snapshot == {
            "HOME": str(tmp_path),
            "PATH": "/usr/bin",
            "KEEP": "yes",
        }, f"the supplied mapping must not be mutated, got {snapshot!r}"

    def test_an_explicit_home_supplies_the_tool_directories(
        self, tmp_path: Path
    ) -> None:
        """The ``home`` argument wins over the snapshot's own HOME."""
        snapshot_home = tmp_path / "snapshot"
        explicit_home = tmp_path / "explicit"
        (snapshot_home / ".local" / "bin").mkdir(parents=True)
        (explicit_home / ".local" / "bin").mkdir(parents=True)

        entries = process_mod._subprocess_env(
            environ={"HOME": str(snapshot_home), "PATH": "/usr/bin"},
            home=explicit_home,
        )["PATH"].split(os.pathsep)

        assert entries == [str(explicit_home / ".local" / "bin"), "/usr/bin"], (
            f"the explicit home must decide the tool dirs, got {entries!r}"
        )

    def test_removes_colour_forcing_variables(self) -> None:
        """Captured child output must not inherit colour-forcing settings."""
        env = process_mod._subprocess_env(
            environ={
                "HOME": "/home/test",
                "FORCE_COLOR": "1",
                "CLICOLOR_FORCE": "1",
            }
        )

        assert "FORCE_COLOR" not in env, "expected FORCE_COLOR to be removed"
        assert "CLICOLOR_FORCE" not in env, "expected CLICOLOR_FORCE to be removed"
        assert env["NO_COLOR"] == "1", (
            f"expected NO_COLOR '1' but got {env['NO_COLOR']!r}"
        )

    def test_skips_missing_dirs_and_does_not_duplicate(self, tmp_path: Path) -> None:
        """Only existing dirs are added, and present entries are not repeated."""
        local_bin = tmp_path / ".local" / "bin"
        local_bin.mkdir(parents=True)  # only this tool dir exists

        entries = process_mod._subprocess_env(
            environ={
                "HOME": str(tmp_path),
                "PATH": os.pathsep.join([str(local_bin), "/usr/bin"]),
            }
        )["PATH"].split(os.pathsep)

        # The absent dirs (guard requires is_dir()) must not appear, and the
        # already-present .local/bin must not be duplicated.
        assert entries == [str(local_bin), "/usr/bin"], (
            f"expected no additions or duplicates but got {entries!r}"
        )

    def test_path_uses_the_snapshotted_home(self, tmp_path: Path) -> None:
        """Tool directories come from the home the supplied snapshot names.

        The child receives the snapshot's ``HOME``, so a directory beneath the
        live home would select an executable the child's own environment does
        not describe.
        """
        snapshot_home = tmp_path / "snapshot"
        live_home = tmp_path / "live"
        (snapshot_home / ".local" / "bin").mkdir(parents=True)
        (live_home / ".local" / "bin").mkdir(parents=True)

        env = process_mod._subprocess_env(
            environ={"HOME": str(snapshot_home), "PATH": "/usr/bin"}
        )

        entries = env["PATH"].split(os.pathsep)
        assert entries == [str(snapshot_home / ".local" / "bin"), "/usr/bin"], (
            f"expected the snapshot home's tool directory only but got {entries!r}"
        )

    def test_a_snapshot_without_a_home_never_reads_the_live_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A snapshot that names no home adds no tool directories.

        ``Path.home()`` describes the live process, not the environment the
        child receives. A snapshot without ``HOME`` must therefore leave the
        child's ``PATH`` alone rather than offer it directories beneath a home
        its own environment never named.
        """
        live_home = tmp_path / "live"
        (live_home / ".local" / "bin").mkdir(parents=True)

        def _fail() -> Path:
            """Fail the live home lookup the environment builder must not make."""
            message = "the live home must not be read for a supplied snapshot"
            raise AssertionError(message)

        monkeypatch.setattr(process_mod.Path, "home", _fail)

        env = process_mod._subprocess_env(environ={"PATH": "/usr/bin"})

        entries = env["PATH"].split(os.pathsep)
        assert entries == ["/usr/bin"], (
            f"expected the child's own PATH unchanged but got {entries!r}"
        )

    def test_a_direct_caller_keeps_the_live_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no snapshot, the live home still supplies tool directories.

        ``run`` is called directly by test helpers and by any embedding code
        that never built a snapshot. Such a caller has no child environment to
        disagree with, so removing the live home would silently drop the
        user-local directories the child previously searched.
        """
        live_home = tmp_path / "live"
        (live_home / ".local" / "bin").mkdir(parents=True)
        monkeypatch.setattr(process_mod, "_live_home", lambda: live_home)
        # Pin the environment this test controls in two places: the process
        # environment ``run`` falls back to when no snapshot is supplied, and
        # ``HOME``, whose absence is what lets the live home answer.
        _replace_process_environment(monkeypatch, {"PATH": "/usr/bin"})

        result = process_mod.run(
            [sys.executable, "-c", "import os; print(os.environ['PATH'])"], tmp_path
        )

        assert result.returncode == 0, result.stderr
        entries = result.stdout.split(os.pathsep)
        tool_dir = str(live_home / ".local" / "bin")
        assert tool_dir in entries, (
            "expected the live home's tool directory in the child PATH, got "
            f"{entries!r}"
        )

    def test_a_supplied_snapshot_keeps_the_live_home_out_of_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A supplied snapshot must not gain directories beneath the live home.

        The child receives the snapshot, so a directory the snapshot never
        described could select an executable its own ``PATH`` cannot find.
        """
        live_home = tmp_path / "live"
        (live_home / ".local" / "bin").mkdir(parents=True)
        monkeypatch.setattr(process_mod, "_live_home", lambda: live_home)

        result = process_mod.run(
            [sys.executable, "-c", "import os; print(os.environ['PATH'])"],
            tmp_path,
            environ={"PATH": "/usr/bin"},
        )

        assert result.returncode == 0, result.stderr
        entries = result.stdout.split(os.pathsep)
        assert str(live_home / ".local" / "bin") not in entries, (
            f"a supplied snapshot must not borrow the live home, got {entries!r}"
        )

    def test_unset_names_are_removed_for_one_command_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A named variable is dropped from the copy, not from the process."""
        monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/index")
        environ = dict(os.environ)

        env = process_mod._subprocess_env(("GIT_INDEX_FILE",), environ=environ)

        assert "GIT_INDEX_FILE" not in env, (
            "an inherited index file must be removed from the child environment"
        )
        assert os.environ["GIT_INDEX_FILE"] == "/elsewhere/index", (
            "the process environment must be left untouched for other commands"
        )
        assert "GIT_INDEX_FILE" in process_mod._subprocess_env(environ=environ), (
            "a command that does not name the variable keeps the inherited value"
        )

    def test_run_passes_the_removed_names_to_the_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``run(unset=...)`` removes a variable the child would inherit.

        The inherited value is seeded first. Without it the test would pass
        even if ``run`` ignored ``unset``, because an absent variable also
        prints the fallback.
        """
        monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/index")
        result = process_mod.run(
            ["sh", "-c", 'printf "%s" "${GIT_INDEX_FILE-unset}"'],
            tmp_path,
            unset=("GIT_INDEX_FILE",),
        )

        assert result.returncode == 0, (
            f"the child must launch successfully, got status {result.returncode!r}"
            f" and stderr {result.stderr!r}"
        )
        assert result.stdout == "unset", (
            f"expected the variable to be absent in the child but got {result.stdout!r}"
        )


# ---------------------------------------------------------------------------
# _enriched_path cache
# ---------------------------------------------------------------------------


class TestEnrichedPathCache:
    """The PATH enrichment is memoized on the inputs it depends on."""

    def test_repeated_calls_reuse_one_computation(self, tmp_path: Path) -> None:
        """The same PATH and home are enriched once, however often they are asked.

        Every subprocess the hook starts asks for this answer, so repeating the
        filesystem probes is the regression this cache exists to remove.
        """
        process_mod._cached_enriched_path.cache_clear()

        first = process_mod._enriched_path("/usr/bin", str(tmp_path))
        second = process_mod._enriched_path("/usr/bin", str(tmp_path))

        assert first == second
        info = process_mod._cached_enriched_path.cache_info()
        assert info.misses == 1, f"expected one computation, got {info!r}"
        assert info.hits == 1, f"expected the second call to hit, got {info!r}"

    def test_a_relative_home_is_probed_in_each_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative home names different directories under different cwds."""
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        (second / "home" / ".local" / "bin").mkdir(parents=True)

        monkeypatch.chdir(first)
        without_tool = process_mod._subprocess_env(
            environ={"HOME": "home", "PATH": "/usr/bin"}
        )
        monkeypatch.chdir(second)
        with_tool = process_mod._subprocess_env(
            environ={"HOME": "home", "PATH": "/usr/bin"}
        )

        tool = "home" + os.sep + ".local" + os.sep + "bin"
        assert tool not in without_tool["PATH"].split(os.pathsep), (
            "the first working directory has no tool directory"
        )
        assert tool in with_tool["PATH"].split(os.pathsep), (
            "a relative home must be probed in the new working directory"
        )

    def test_a_changed_input_is_computed_again(self, tmp_path: Path) -> None:
        """A different PATH or home must not reuse another environment's answer."""
        process_mod._cached_enriched_path.cache_clear()

        process_mod._enriched_path("/usr/bin", str(tmp_path))
        process_mod._enriched_path("/opt/bin", str(tmp_path))
        process_mod._enriched_path("/usr/bin", str(tmp_path / "other"))

        info = process_mod._cached_enriched_path.cache_info()
        expected_misses = 3
        assert info.misses == expected_misses, (
            f"each distinct input must compute once, got {info!r}"
        )

    def test_returned_environments_are_independent_copies(self, tmp_path: Path) -> None:
        """Caching the PATH string must not share the mutable environment dict.

        ``_subprocess_env`` returns a dictionary each caller may pop from or
        extend. Returning a cached dictionary would make one command's
        environment edits visible to the next.
        """
        environ = {"HOME": str(tmp_path), "PATH": "/usr/bin"}

        first = process_mod._subprocess_env(environ=environ)
        first["PATH"] = "/mutated"
        first["EXTRA"] = "1"

        second = process_mod._subprocess_env(environ=environ)

        assert second["PATH"] == process_mod._enriched_path(
            "/usr/bin", str(tmp_path)
        ), f"the cached PATH must be reintroduced, got {second['PATH']!r}"
        assert "EXTRA" not in second, (
            f"one caller's addition must not reach another, got {second!r}"
        )
        assert "EXTRA" not in environ, "the source mapping must stay untouched"


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------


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
        _replace_process_environment(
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


class TestLaunchedProcessDefaults:
    """The synthetic result's defaults are the values callers compare."""

    def test_default_streams_are_empty_and_the_command_is_launched(self) -> None:
        """A directly built result defaults to empty streams and launched."""
        result = process_mod.LaunchedProcess(args=["tool"], returncode=0)

        assert result.stdout == "", f"expected empty stdout but got {result.stdout!r}"
        assert result.stderr == "", f"expected empty stderr but got {result.stderr!r}"
        assert result.launched is True, "a directly built result ran"
