"""Exercise executable lookup and availability probes."""

from __future__ import annotations

import os
import typing as typ
from unittest import mock

import pytest
from process_support import replace_process_environment

from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path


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

    def test_the_platform_walk_finds_an_executable_on_the_search_path(
        self, tmp_path: Path
    ) -> None:
        """The filesystem walk finds an executable in a search directory."""
        tool = tmp_path / "tool"
        tool.write_text("", encoding="utf-8")
        tool.chmod(0o755)

        found = process_mod._search_path(["tool"], [tmp_path])

        assert found == str(tool.absolute()), (
            f"expected the executable path but got {found!r}"
        )


class TestIsExecutableAvailable:
    """The executable probe never fails on an environment without PATH."""

    def test_an_environment_without_path_uses_the_standard_search_path(
        self,
    ) -> None:
        """No PATH and no home must fall back to os.defpath, not raise.

        The real environment builder runs; only the platform-independent
        lookup is stubbed. A stubbed builder returning ``{"NO_COLOR": "1"}``
        would also pass if the builder actually inserted ``PATH=""``, because
        the empty string would never reach the fallback this test guards.
        """
        with mock.patch.object(
            process_mod, "_which_in", return_value="/usr/bin/git"
        ) as which:
            assert process_mod.is_executable_available("git", environ={}) is True

        which.assert_called_once_with("git", os.defpath, {})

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
        replace_process_environment(monkeypatch, {"PATH": "/usr/bin"})

        recorded: dict[str, str] = {}

        def which_in(
            _executable: str,
            path: str,
            _environ: object,
        ) -> str | None:
            """Record the search path and claim the tool was found."""
            recorded["path"] = path
            return "/found"

        monkeypatch.setattr(process_mod, "_which_in", which_in)

        assert process_mod.is_executable_available("netsuke") is True

        entries = recorded["path"].split(os.pathsep)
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
            mock.patch.object(process_mod, "_which_in", return_value=None) as which,
        ):
            assert process_mod.is_executable_available("make") is False

        assert which.call_args.args[1] == "/opt/tools/bin", (
            f"expected the supplied PATH but got {which.call_args!r}"
        )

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
                process_mod, "_which_in", return_value="/captured/bin/make"
            ) as which,
        ):
            assert process_mod.is_executable_available("make", environ=captured) is True

        which.assert_called_once_with("make", "/captured/bin", captured)

    def test_the_answer_tracks_what_the_lookup_finds(self) -> None:
        """Availability is exactly whether the lookup resolved the executable."""
        with (
            mock.patch.object(
                process_mod,
                "_subprocess_env",
                return_value={"PATH": "/opt/tools/bin"},
            ),
            mock.patch.object(
                process_mod, "_which_in", return_value="/opt/tools/bin/git"
            ),
        ):
            assert process_mod.is_executable_available("git") is True


class TestResolveExecutable:
    """The resolved path is the one a launch must use."""

    @pytest.mark.parametrize(
        "answer",
        ["absolute", "relative"],
        ids=["absolute", "relative"],
    )
    def test_resolution_returns_the_absolute_found_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        answer: str,
    ) -> None:
        """A found executable is made absolute against its own location."""
        tool = tmp_path / "git"
        if answer == "absolute":
            found = str(tool)
            expected = str(tool)
        else:
            monkeypatch.chdir(tmp_path)
            found = "nested/git"
            expected = str(tool.parent / "nested" / "git")

        with (
            mock.patch.object(
                process_mod,
                "_subprocess_env",
                return_value={"PATH": str(tmp_path)},
            ),
            mock.patch.object(process_mod, "_which_in", return_value=found),
        ):
            resolved = process_mod.resolve_executable("git")

        assert resolved == expected, (
            f"expected the resolved absolute path but got {resolved!r}"
        )

    def test_the_lookup_receives_the_resolved_environment(self) -> None:
        """The platform lookup reads the environment the probe resolved."""
        environ = {"PATH": "/tools/bin", "HOME": "/captured/home"}
        with mock.patch.object(process_mod, "_which_in", return_value=None) as which:
            resolved = process_mod.resolve_executable("make", environ=environ)

        assert resolved is None
        which.assert_called_once_with("make", "/tools/bin", environ)
