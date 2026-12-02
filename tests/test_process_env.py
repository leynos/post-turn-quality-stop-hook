"""Exercise the subprocess environment and home resolution."""

from __future__ import annotations

import os
import sys
import typing as typ

import pytest
from process_support import replace_process_environment

from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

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

    def test_a_mixed_path_keeps_present_candidates_and_orders_the_rest(
        self, tmp_path: Path
    ) -> None:
        """Present candidates stay put; every missing one is prepended in order."""
        for parts in _EXTRA_DIR_PARTS:
            tmp_path.joinpath(*parts).mkdir(parents=True)
        cargo_bin = str(tmp_path / ".cargo" / "bin")
        local_bin = str(tmp_path / ".local" / "bin")
        inherited = ["/usr/bin", cargo_bin, "/usr/bin", local_bin, "/bin"]

        entries = process_mod._subprocess_env(
            environ={"HOME": str(tmp_path), "PATH": os.pathsep.join(inherited)}
        )["PATH"].split(os.pathsep)

        expected = [
            str(tmp_path / "go" / "bin"),
            str(tmp_path / ".lody" / "bin"),
            str(tmp_path / ".bun" / "bin"),
            "/usr/bin",
            cargo_bin,
            "/usr/bin",
            local_bin,
            "/bin",
        ]
        assert entries == expected, (
            f"expected the mixed PATH order {expected!r} but got {entries!r}"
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
        replace_process_environment(monkeypatch, {"PATH": "/usr/bin"})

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
