"""Exercise build-driver discovery and make-target parsing."""

from __future__ import annotations

import dataclasses
import itertools
import re
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from netsuke_install_rules import SEMVER
from observer_support import RecordingObserver
from quality_support import enumerated

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import launch_status as launch_status_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.exhaustion import streams_report_exhaustion

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> process_mod.LaunchedProcess:
    """Build a typed result with the given status and classified output."""
    return process_mod.LaunchedProcess(
        args=["unit-test"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        disk_exhausted=streams_report_exhaustion(stdout, stderr),
    )


def _streamed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> cabc.Callable[..., process_mod.LaunchedProcess]:
    """Return a runner that feeds the streaming callback and a typed result."""

    def runner(
        _cmd: list[str],
        _cwd: Path,
        _max_chars: int,
        *,
        on_stdout_chunk: object = None,
        **_kwargs: object,
    ) -> process_mod.LaunchedProcess:
        """Feed the chunk callback, then return the prepared result."""
        if callable(on_stdout_chunk):
            on_stdout_chunk(stdout)
        return _completed(returncode, stdout=stdout, stderr=stderr)

    return runner


def _chunks(text: str, cuts: list[int]) -> list[str]:
    """Split ``text`` at the supplied positions."""
    positions = sorted({0, len(text), *(min(cut, len(text)) for cut in cuts)})
    return [text[start:end] for start, end in itertools.pairwise(positions)]


def _parse_whole(text: str) -> set[str]:
    """Parse a manifest delivered in one call."""
    parser = driver_mod._NetsukeManifestParser()
    parser.feed(text)
    parser.finish()
    return parser.targets


REPO = Path("/fake/repo")


# ---------------------------------------------------------------------------
# TestGetMakeTargets

# ---------------------------------------------------------------------------


class TestGetMakeTargets:
    """Tests for make target enumeration."""

    def test_parse_makefile_returns_named_targets(self, tmp_path: Path) -> None:
        """Direct Makefile parsing returns named targets with hyphens."""
        makefile = tmp_path / "Makefile"
        makefile.write_text(
            "\n".join([
                ".PHONY: check-fmt lint",
                "check-fmt:",
                "\truff format --check",
                "lint:",
                "\truff check",
                "typecheck: build",
                "docs:",
                "target/file:",
                "_internal-target:",
            ]),
            encoding="utf-8",
        )

        targets = driver_mod.parse_makefile(makefile)

        assert targets == {
            ".PHONY",
            "check-fmt",
            "lint",
            "typecheck",
            "docs",
            "target/file",
            "_internal-target",
        }

    def test_parse_makefile_collects_all_targets_and_make_target_characters(
        self, tmp_path: Path
    ) -> None:
        """Every name in a multi-target rule survives direct Makefile parsing."""
        makefile = tmp_path / "Makefile"
        makefile.write_text(
            "\n".join([
                "lint check-fmt: build",
                "target.with.dots/file+plus@local%pattern?glob*:",
                r"target\ with\ spaces target\:with\:colons:",
                "continued-first \\",
                "    continued-second:",
            ]),
            encoding="utf-8",
        )

        targets = driver_mod.parse_makefile(makefile)

        assert targets == {
            "lint",
            "check-fmt",
            "target.with.dots/file+plus@local%pattern?glob*",
            "target with spaces",
            "target:with:colons",
            "continued-first",
            "continued-second",
        }

    def test_get_make_targets_reads_makefile_without_running_make(
        self, tmp_path: Path
    ) -> None:
        """Make target enumeration reads Makefile text directly."""
        (tmp_path / "Makefile").write_text("check-fmt:\nlint:\n", encoding="utf-8")
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            enumeration = driver_mod.get_make_targets(tmp_path)
        assert enumeration.available == {"check-fmt", "lint"}, (
            f"expected the declared targets but got {enumeration.available!r}"
        )
        assert enumeration.exit_status == 0, (
            "a Makefile read runs no command, so it reports no child status"
        )
        mock_run.assert_not_called()

    def test_make_target_enumeration_does_not_run_default_goal(
        self, tmp_path: Path
    ) -> None:
        """Enumerating targets must not execute recursive default recipes."""
        if shutil.which("make") is None:
            pytest.skip("make not available")

        side_effect = tmp_path / "side-effect"
        (tmp_path / "Makefile").write_text(
            "\n".join([
                ".PHONY: all check-fmt lint",
                "all:",
                f"\t+touch {side_effect}",
                "check-fmt:",
                "lint:",
                "",
            ]),
            encoding="utf-8",
        )

        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            enumeration = driver_mod.get_make_targets(tmp_path)

        targets = enumeration.available
        assert isinstance(targets, frozenset), (
            f"expected a target set but got {targets!r}"
        )
        assert "check-fmt" in targets, (
            f"expected check-fmt among the targets but got {targets!r}"
        )
        assert "lint" in targets, f"expected lint among the targets but got {targets!r}"
        mock_run.assert_not_called()
        assert not side_effect.exists(), (
            f"expected no default-goal side effect at {side_effect}"
        )

    def test_missing_makefile_yields_empty_targets(self, tmp_path: Path) -> None:
        """A repository without a Makefile enumerates no targets and no error."""
        enumeration = driver_mod.get_make_targets(tmp_path)

        assert enumeration.available == frozenset()

    def test_makefile_directory_yields_empty_targets(self, tmp_path: Path) -> None:
        """A directory named ``Makefile`` is not a Makefile, so no targets."""
        (tmp_path / "Makefile").mkdir()

        enumeration = driver_mod.get_make_targets(tmp_path)

        assert enumeration.available == frozenset()

    @pytest.mark.parametrize(
        "exc",
        [
            PermissionError(13, "Permission denied"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ],
        ids=["unreadable", "undecodable"],
    )
    def test_unreadable_makefile_reports_read_error(
        self, tmp_path: Path, exc: Exception
    ) -> None:
        """Read failures surface as a descriptive error rather than propagating."""
        makefile = tmp_path / "Makefile"
        makefile.write_text("lint:\n", encoding="utf-8")

        with mock.patch.object(driver_mod, "parse_makefile", side_effect=exc):
            targets = driver_mod.get_make_targets(tmp_path).available

        assert isinstance(targets, HookError), (
            f"expected a HookError but got {targets!r}"
        )
        assert targets.operation == "get_make_targets", (
            f"expected the get_make_targets operation but got {targets.operation!r}"
        )
        assert str(targets).startswith(f"could not read {makefile}: "), (
            f"expected the read failure to name {makefile} but got {str(targets)!r}"
        )


# ---------------------------------------------------------------------------


#: Targets a generated manifest in the streaming test declares.
_MANIFEST_TARGET_COUNT = 20000

#: Output tokens before ``lint`` on one oversized build edge.
_LONG_EDGE_TOKENS = 150000

#: One output name in a generated manifest. The alphabet excludes the ``$`` and
#: ``|`` prefixes the parser deliberately skips.
_BUILD_TARGET_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_.",
    min_size=1,
    max_size=12,
)


@st.composite
def _build_manifests(draw: st.DrawFn) -> tuple[str, set[str], list[int]]:
    """Draw a manifest of build edges, its targets and boundary cuts."""
    lines: list[str] = []
    expected: set[str] = set()
    for _ in range(draw(st.integers(min_value=1, max_value=8))):
        outputs = draw(st.lists(_BUILD_TARGET_NAME, min_size=1, max_size=4))
        rule = draw(_BUILD_TARGET_NAME)
        lines.append(f"build {' '.join(outputs)}: {rule}")
        expected.update(outputs)
        if draw(st.booleans()):
            lines.append(draw(st.sampled_from(["", "# comment", "phony:"])))
    text = "\n".join(lines)
    if draw(st.booleans()):
        text += "\n"

    cuts = {
        index
        for start in range(len(text))
        if text.startswith("build ", start)
        for index in range(start, min(start + len("build "), len(text)))
    }
    cuts.update(
        index for index, character in enumerate(text) if character in {":", " "}
    )
    cuts.add(len(text))
    cuts.update(
        draw(st.lists(st.integers(min_value=0, max_value=len(text)), max_size=12))
    )
    return text, expected, sorted(cuts)


class TestNetsukeManifestParserProperties:
    """The manifest parser does not depend on how its input is chunked."""

    @given(
        text=st.text(max_size=1000),
        cuts=st.lists(st.integers(min_value=0, max_value=1000), max_size=10),
    )
    def test_chunking_does_not_change_targets(self, text: str, cuts: list[int]) -> None:
        """A chunked parse equals the whole-text parse."""
        parser = driver_mod._NetsukeManifestParser()
        for chunk in _chunks(text, cuts):
            parser.feed(chunk)
        parser.finish()

        assert parser.targets == _parse_whole(text)

    @given(manifest=_build_manifests())
    def test_generated_build_edges_survive_arbitrary_chunks(
        self, manifest: tuple[str, set[str], list[int]]
    ) -> None:
        """Every generated build edge is found however the stream is cut."""
        text, expected, cuts = manifest

        parser = driver_mod._NetsukeManifestParser()
        for chunk in _chunks(text, cuts):
            parser.feed(chunk)
        parser.finish()

        assert parser.targets == expected
        assert parser.targets == _parse_whole(text)


class TestGetNetsukeTargets:
    """Tests for get_netsuke_targets()."""

    def test_a_large_manifest_is_parsed_while_the_window_stays_bounded(
        self, tmp_path: Path
    ) -> None:
        """Streaming discovery sees every line of a manifest over the budget.

        The retained window is far smaller than this manifest. Parsing the
        window alone would lose targets; the line callback must see them all.
        """
        script = tmp_path / "netsuke"
        script.write_text(
            f"""\
#!{sys.executable}
import sys

for index in range({_MANIFEST_TARGET_COUNT}):
    sys.stdout.write(f"build target{{index}}: phony\\n")
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        enumeration = driver_mod.get_netsuke_targets(tmp_path, str(script))

        assert isinstance(enumeration.available, frozenset)
        assert len(enumeration.available) == _MANIFEST_TARGET_COUNT, (
            f"expected every streamed target, got {len(enumeration.available)}"
        )
        assert enumeration.launched is True

    def test_a_target_after_a_megabyte_of_outputs_is_still_found(
        self, tmp_path: Path
    ) -> None:
        """An oversized build edge is parsed incrementally, not by segment.

        The edge puts ``lint`` after more than a megabyte of earlier outputs.
        Treating each captured segment as a complete line would lose it.
        """
        script = tmp_path / "netsuke"
        script.write_text(
            f"""\
#!{sys.executable}
import sys

outputs = " ".join(f"target{{index}}" for index in range({_LONG_EDGE_TOKENS}))
sys.stdout.write(f"build {{outputs}} lint: phony\\n")
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        enumeration = driver_mod.get_netsuke_targets(tmp_path, str(script))

        assert isinstance(enumeration.available, frozenset)
        assert "lint" in enumeration.available, (
            "a target after the evidence limit must still be discovered"
        )
        expected_targets = _LONG_EDGE_TOKENS + 1
        assert len(enumeration.available) == expected_targets

    def test_a_middle_only_disk_report_classifies_the_enumeration_failure(
        self, tmp_path: Path
    ) -> None:
        """The full-stream classification survives the bounded failure window."""
        script = tmp_path / "netsuke"
        script.write_text(
            f"""\
#!{sys.executable}
import sys

sys.stdout.write("x" * 20000 + "\\n")
sys.stdout.write("No space left on device\\n")
sys.stdout.write("x" * 20000 + "\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        targets = driver_mod.get_netsuke_targets(tmp_path, str(script)).available

        assert isinstance(targets, HookError)
        assert targets.disk_exhausted is True, (
            "a report in the dropped middle must classify the failure"
        )

    def test_a_middle_only_watch_limit_still_suppresses_a_disk_phrase(
        self, tmp_path: Path
    ) -> None:
        """The captured flag applies the watch-limit exclusion globally."""
        script = tmp_path / "netsuke"
        script.write_text(
            f"""\
#!{sys.executable}
import sys

sys.stdout.write("No space left on device\\n")
sys.stdout.write("x" * 20000 + "\\n")
sys.stdout.write("System limit for number of file watchers reached\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        targets = driver_mod.get_netsuke_targets(tmp_path, str(script)).available

        assert isinstance(targets, HookError)
        assert targets.disk_exhausted is False, (
            "the watch limit must not be reported as disk exhaustion"
        )

    def test_the_failure_report_stays_within_the_configured_budget(
        self, tmp_path: Path
    ) -> None:
        """Both retained streams are combined and then truncated once."""
        script = tmp_path / "netsuke"
        script.write_text(
            f"""\
#!{sys.executable}
import sys

sys.stdout.write("o" * 20000)
sys.stderr.write("e" * 20000)
sys.exit(1)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        targets = driver_mod.get_netsuke_targets(tmp_path, str(script)).available

        assert isinstance(targets, HookError)
        message = str(targets)
        assert len(message) <= driver_mod._NETSUKE_ENUMERATION_OUTPUT_CHARS, (
            f"expected the report budget, got {len(message)} characters"
        )
        assert "... (output truncated) ..." in message, (
            "the omitted middle must be marked"
        )

    def test_returns_targets(self) -> None:
        """Successful netsuke generate call -> parsed target set."""
        enumeration = driver_mod.get_netsuke_targets(
            REPO,
            runner=_streamed(
                0,
                stdout="\n".join([
                    "ninja_required_version = 1.11",
                    "build check-fmt: phony",
                    "build lint: phony",
                ]),
            ),
        )

        assert enumeration.available == {"check-fmt", "lint"}, (
            f"expected target set but got {enumeration.available!r}"
        )
        assert enumeration.exit_status == 0, (
            f"expected a successful status but got {enumeration.exit_status!r}"
        )

    def test_returns_error_on_failure(self) -> None:
        """Non-zero exit from netsuke -> error message."""
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(1, stderr="netsuke: not found")
            enumeration = driver_mod.get_netsuke_targets(REPO)
        targets = enumeration.available
        assert isinstance(targets, HookError), (
            f"expected an enumeration error but got {targets!r}"
        )
        assert "netsuke: not found" in str(targets), (
            f"expected error message but got {targets!r}"
        )
        assert enumeration.exit_status == 1, (
            "the record must carry the status the child itself returned"
        )
        mock_run.assert_called_once_with(
            ["netsuke", "generate"],
            REPO,
            driver_mod._NETSUKE_ENUMERATION_OUTPUT_CHARS,
            environ=None,
            home=None,
            on_stdout_chunk=mock.ANY,
        )

    def test_a_coloured_watch_limit_is_not_disk_exhaustion(self) -> None:
        """An escape inside the watch phrase does not hide the watch limit."""
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(
                1,
                stderr=(
                    "Error: ENOSPC: System limit for number of file "
                    "\x1b[31mwatchers\x1b[0m reached"
                ),
            )
            targets = driver_mod.get_netsuke_targets(REPO).available
        assert isinstance(targets, HookError), (
            f"expected an enumeration error but got {targets!r}"
        )
        assert targets.disk_exhausted is False, (
            f"expected the watch limit not to classify but got {targets!r}"
        )

    def test_a_coloured_disk_phrase_is_disk_exhaustion(self) -> None:
        """An escape inside the disk phrase is stripped before matching."""
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(
                1,
                stderr=("write failed: No space left on \x1b[31mdevice\x1b[0m"),
            )
            targets = driver_mod.get_netsuke_targets(REPO).available
        assert isinstance(targets, HookError), (
            f"expected an enumeration error but got {targets!r}"
        )
        assert targets.disk_exhausted is True, (
            f"expected the disk phrase to classify but got {targets!r}"
        )

    def test_returns_error_when_executable_missing(self) -> None:
        """FileNotFoundError -> error message, no targets."""
        with mock.patch.object(
            driver_mod,
            "run_bounded",
            side_effect=FileNotFoundError(2, "No such file or directory", "netsuke"),
        ):
            enumeration = driver_mod.get_netsuke_targets(REPO)
        targets = enumeration.available
        assert isinstance(targets, HookError), (
            f"expected an enumeration error when netsuke is missing but got {targets!r}"
        )
        assert "netsuke not found on PATH" in str(targets), (
            f"expected missing-executable error but got {targets!r}"
        )
        assert (
            enumeration.recorded_exit_status == launch_status_mod.LAUNCH_FAILURE_STATUS
        ), "a command that never started has no child status to record"

    def test_returns_a_launch_failure_when_the_executable_cannot_run(self) -> None:
        """PermissionError -> error message, no targets, launch-failure status."""
        with mock.patch.object(
            driver_mod,
            "run_bounded",
            side_effect=PermissionError(13, "Permission denied", "netsuke"),
        ):
            enumeration = driver_mod.get_netsuke_targets(REPO)
        targets = enumeration.available
        assert isinstance(targets, HookError), (
            f"expected an enumeration error but got {targets!r}"
        )
        assert "cannot be executed" in str(targets), (
            f"expected the execution failure to be named but got {targets!r}"
        )
        assert enumeration.launched is False, (
            "an executable that never ran must not be reported as launched"
        )
        assert (
            enumeration.recorded_exit_status == launch_status_mod.LAUNCH_FAILURE_STATUS
        ), "a launch failure is not a child status"

    def test_any_launch_os_error_becomes_a_launch_failure(self) -> None:
        """Every ``OSError`` from launching is a launch failure, not a crash.

        ``execve`` reports a file with no shebang and no execute bit as
        ``ENOEXEC``, which is neither ``FileNotFoundError`` nor
        ``PermissionError``. No child ran, so the answer is the launch-failure
        result and the message names the file that failed.
        """
        launch_error = OSError(8, "Exec format error", "netsuke")
        with mock.patch.object(driver_mod, "run_bounded", side_effect=launch_error):
            enumeration = driver_mod.get_netsuke_targets(REPO)

        targets = enumeration.available
        assert isinstance(targets, HookError), (
            f"expected a launch failure but got an escaping error: {targets!r}"
        )
        assert "netsuke cannot be executed" in str(targets), (
            f"the message must name the executable that failed: {targets!r}"
        )
        assert enumeration.launched is False
        assert (
            enumeration.recorded_exit_status == launch_status_mod.LAUNCH_FAILURE_STATUS
        ), "a command that never started has no child status to record"

    def test_a_working_directory_failure_names_the_directory(self) -> None:
        """A refused working directory is named instead of the executable."""
        launch_error = PermissionError(13, "Permission denied", str(REPO))
        with mock.patch.object(driver_mod, "run_bounded", side_effect=launch_error):
            enumeration = driver_mod.get_netsuke_targets(REPO)

        targets = enumeration.available
        assert isinstance(targets, HookError), (
            f"expected a launch failure but got an escaping error: {targets!r}"
        )
        assert str(REPO) in str(targets), (
            f"the message must name the directory that failed: {targets!r}"
        )
        assert "netsuke cannot be executed" not in str(targets), (
            f"the executable did not fail, so it must not be blamed: {targets!r}"
        )
        assert enumeration.launched is False


# ---------------------------------------------------------------------------
# TestNetsukeCliContract

#: `netsuke --version` output for any released build, pre-releases included.
RELEASED_VERSION = re.compile(rf"netsuke {SEMVER}")

# ---------------------------------------------------------------------------


class TestNetsukeCliContract:
    """Tests against the supported released Netsuke CLI surface."""

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ("netsuke 0.1.0-beta4", True),
            ("netsuke 1.2.3", True),
            ("netsuke 10.0.0+build.7", True),
            ("netsuke 1.2.3-rc.1+sha.5114f85", True),
            ("netsuke 1.2", False),
            ("netsuke 01.2.3", False),
            ("netsuke 1.2.3-beta..4", False),
            ("netsuke-dev 1.2.3", False),
            ("netsuke 1\u0662.2.3", False),
            ("netsuke 1.2.3-\u0662beta", False),
        ],
    )
    def test_released_version_pattern(self, output: str, *, expected: bool) -> None:
        """Any SemVer release is accepted, build metadata included."""
        assert bool(RELEASED_VERSION.fullmatch(output)) is expected

    def test_released_generate_outputs_a_ninja_manifest(self, tmp_path: Path) -> None:
        """Released Netsuke exposes generate and emits target build edges."""
        netsuke = shutil.which("netsuke")
        assert netsuke is not None, "a released netsuke is required for this test"

        version = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: executable comes from PATH lookup and arguments are static.
            [netsuke, "--version"],
            capture_output=True,
            check=False,
            text=True,
        )
        assert version.returncode == 0, version.stderr
        # The workflows choose which release is installed; this contract only
        # needs a released build, so it checks the shape, not the number.
        assert RELEASED_VERSION.fullmatch(version.stdout.strip()), version.stdout

        (tmp_path / "Netsukefile").write_text(
            "\n".join([
                'netsuke_version: "1.0.0"',
                "",
                "targets: []",
                "",
                "actions:",
                "  - name: check-fmt",
                '    command: "true"',
                "  - name: markdownlint",
                '    command: "true"',
                "",
            ]),
            encoding="utf-8",
        )

        result = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: executable comes from PATH lookup and arguments are static.
            [netsuke, "generate"],
            cwd=tmp_path,
            capture_output=True,
            check=False,
            text=True,
        )

        assert result.returncode == 0, result.stderr
        assert _parse_whole(result.stdout) == {
            "check-fmt",
            "markdownlint",
        }


# ---------------------------------------------------------------------------
# TestBuildDriverSelection


class TestBuildDriverSelection:
    """Tests for build-driver selection."""

    def test_auto_prefers_netsuke_when_both_manifests_exist(
        self, tmp_path: Path
    ) -> None:
        """Check auto mode prefers netsuke when a Netsukefile and Makefile exist."""
        (tmp_path / "Netsukefile").write_text("actions: {}\n", encoding="utf-8")
        (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value="/usr/bin/tool"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            )
        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected a build driver but got {driver!r}"
        )
        assert driver.name == "netsuke", (
            f"expected auto mode to prefer netsuke but got {driver.name!r}"
        )

    def test_auto_uses_make_when_only_makefile_exists(self, tmp_path: Path) -> None:
        """Check auto mode selects make when only a Makefile exists."""
        (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value="/usr/bin/make"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            )
        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected a build driver but got {driver!r}"
        )
        assert driver.name == "make", (
            f"expected auto mode to select make but got {driver.name!r}"
        )

    def test_make_override_uses_make_when_netsuke_exists(self, tmp_path: Path) -> None:
        """Check a make override wins over a Netsukefile when both exist."""
        (tmp_path / "Netsukefile").write_text("actions: {}\n", encoding="utf-8")
        (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value="/usr/bin/make"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(
                    always_fetch=False,
                    max_out=12000,
                    build_driver="make",
                ),
            )
        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected a build driver but got {driver!r}"
        )
        assert driver.name == "make", (
            f"expected the make override to win but got {driver.name!r}"
        )

    def test_netsuke_override_errors_when_binary_missing(self, tmp_path: Path) -> None:
        """Check a netsuke override reports an error when the binary is missing."""
        (tmp_path / "Netsukefile").write_text("actions: {}\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value=None):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(
                    always_fetch=False,
                    max_out=12000,
                    build_driver="netsuke",
                ),
            )
        assert isinstance(driver, HookError), f"expected a HookError but got {driver!r}"
        assert "netsuke not found" in str(driver), (
            f"expected the missing-binary message but got {str(driver)!r}"
        )

    def test_auto_skips_when_no_supported_manifest_exists(self, tmp_path: Path) -> None:
        """No Makefile or Netsukefile in auto mode means no quality driver."""
        with mock.patch.object(shutil, "which", return_value="/usr/bin/tool"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            )

        assert driver is None, (
            f"expected no driver without a manifest but got {driver!r}"
        )

    @pytest.mark.parametrize("requested", ["make", "netsuke"])
    def test_an_explicit_selection_records_a_fixed_reason(
        self, tmp_path: Path, requested: str
    ) -> None:
        """An explicit selection records why it was chosen, without a path."""
        manifest = "Makefile" if requested == "make" else "Netsukefile"
        (tmp_path / manifest).write_text("all:\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value="/usr/bin/tool"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(
                    always_fetch=False,
                    max_out=12000,
                    build_driver=requested,
                    make_bin="/opt/tools/make",
                    netsuke_bin="/opt/tools/netsuke",
                ),
            )

        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected the explicit driver but got {driver!r}"
        )
        assert driver.selection_reason == driver_mod.EXPLICIT_DRIVER_REASON, (
            f"expected the fixed explicit reason but got {driver.selection_reason!r}"
        )
        assert "/opt/tools" not in driver.selection_reason, (
            "the reason must not carry an executable path"
        )

    @pytest.mark.parametrize(
        ("manifest", "driver_name"),
        [("Makefile", "make"), ("Netsukefile", "netsuke")],
        ids=["make", "netsuke"],
    )
    def test_an_automatic_selection_records_a_fixed_reason(
        self, tmp_path: Path, manifest: str, driver_name: str
    ) -> None:
        """An automatic selection names the manifest, never a path."""
        (tmp_path / manifest).write_text("all:\n", encoding="utf-8")
        with mock.patch.object(shutil, "which", return_value="/opt/tools/tool"):
            driver = driver_mod.select_build_driver(
                tmp_path,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            )

        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected an automatic driver but got {driver!r}"
        )
        assert driver.name == driver_name
        assert driver.selection_reason == (
            f"selected automatically from the {manifest}"
        ), f"expected a fixed manifest-based reason, got {driver.selection_reason!r}"
        assert "/opt/tools" not in driver.selection_reason, (
            "the reason must not carry an executable path"
        )


class TestInvocationEnvironment:
    """Driver probes and launches read the invocation's environment once."""

    def test_the_probe_uses_the_supplied_environment(self, tmp_path: Path) -> None:
        """A captured PATH decides selection, not a PATH changed since.

        An embedding process that edits ``PATH`` after the hook captured its
        environment must not make the probe reject a ``make`` the captured
        ``PATH`` still names.
        """
        (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")
        captured = {"PATH": "/captured/bin", "HOME": "/captured/home"}
        options = state_mod.StopCheckOptions(
            always_fetch=False, max_out=12000, environ=captured
        )

        with mock.patch.object(
            process_mod.shutil, "which", return_value="/captured/bin/make"
        ) as which:
            driver = driver_mod.select_build_driver(tmp_path, options)

        assert isinstance(driver, driver_mod.BuildDriver), (
            f"expected the make driver but got {driver!r}"
        )
        assert driver.name == "make"
        assert all(
            call.kwargs["path"] == "/captured/bin" for call in which.call_args_list
        ), f"every probe must use the captured PATH, got {which.call_args_list!r}"

    def test_netsuke_enumeration_launches_with_the_supplied_environment(
        self,
    ) -> None:
        """Enumeration passes the snapshot on, so probe and launch agree."""
        captured = {"PATH": "/captured/bin", "HOME": "/captured/home"}
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            mock_run.side_effect = _streamed(0, stdout="build lint: phony\n")
            driver_mod.get_netsuke_targets(REPO, environ=captured)

        mock_run.assert_called_once_with(
            ["netsuke", "generate"],
            REPO,
            driver_mod._NETSUKE_ENUMERATION_OUTPUT_CHARS,
            environ=captured,
            home=None,
            on_stdout_chunk=mock.ANY,
        )


class TestNetsukeTargets:
    """Tests for Netsuke target enumeration and execution."""

    def test_parse_netsuke_targets_from_manifest(self) -> None:
        """Check build targets are parsed from the build lines of a manifest."""
        targets = _parse_whole(
            "\n".join([
                "ninja_required_version = 1.11",
                "build check-fmt: phony",
                "build lint: phony",
                "build markdownlint: phony",
            ])
        )
        assert targets == {"check-fmt", "lint", "markdownlint"}

    def test_missing_requested_targets_skip_without_blocking(self) -> None:
        """Absent requested targets are recorded but do not block the hook."""
        state = state_mod.HookState(changed_files=("src/app.py",))
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        mock_run_targets = mock.Mock()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"build"}),
            run_commands=mock_run_targets,
        )
        evaluation = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )

        assert evaluation.blocked is False, (
            f"expected a non-blocking evaluation but got {evaluation!r}"
        )
        assert evaluation.targets_requested == ("check-fmt", "lint", "typecheck"), (
            f"expected the requested targets to be retained but got "
            f"{evaluation.targets_requested!r}"
        )
        assert evaluation.targets_present == (), (
            f"expected no present targets but got {evaluation.targets_present!r}"
        )
        assert evaluation.targets_skipped == ("check-fmt", "lint", "typecheck"), (
            f"expected every requested target to be skipped but got "
            f"{evaluation.targets_skipped!r}"
        )
        assert evaluation.commands == (), (
            f"expected no commands to run but got {evaluation.commands!r}"
        )
        mock_run_targets.assert_not_called()

    def test_markdown_changes_run_netsuke_markdownlint(self) -> None:
        """Check markdown changes run the markdownlint target through netsuke."""
        state = state_mod.HookState(changed_files=("docs/users-guide.md",))
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        mock_run_targets = mock.Mock(
            return_value=exec_mod.CommandResult(
                kind="markdown",
                cmd="netsuke build markdownlint",
                exit_code=0,
                stdout="",
                stderr="",
            )
        )
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({
                "check-fmt",
                "lint",
                "markdownlint",
            }),
            run_commands=mock_run_targets,
        )
        evaluation = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )
        assert evaluation.blocked is False, (
            f"expected a non-blocking evaluation but got {evaluation!r}"
        )
        assert evaluation.targets_present == ("markdownlint",), (
            f"expected markdownlint to be selected but got "
            f"{evaluation.targets_present!r}"
        )
        mock_run_targets.assert_called_once_with(
            REPO,
            exec_mod.BuildTargetRequest(driver, "markdown", ["markdownlint"]),
            12000,
        )

    def test_rust_changes_run_netsuke_code_targets(self) -> None:
        """Check Rust changes run the code targets through netsuke."""
        state = state_mod.HookState(changed_files=("src/lib.rs",))
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        mock_run_targets = mock.Mock(
            return_value=exec_mod.CommandResult(
                kind="code",
                cmd="netsuke build check-fmt lint",
                exit_code=0,
                stdout="",
                stderr="",
            )
        )
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({
                "check-fmt",
                "lint",
                "markdownlint",
            }),
            run_commands=mock_run_targets,
        )
        evaluation = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )
        assert evaluation.blocked is False, (
            f"expected a non-blocking evaluation but got {evaluation!r}"
        )
        assert evaluation.targets_present == ("check-fmt", "lint"), (
            f"expected the code targets to be selected but got "
            f"{evaluation.targets_present!r}"
        )
        assert mock_run_targets.call_args_list == [
            mock.call(
                REPO, exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"]), 12000
            ),
            mock.call(
                REPO, exec_mod.BuildTargetRequest(driver, "code", ["lint"]), 12000
            ),
        ], f"expected one invocation per target but got {mock_run_targets.mock_calls!r}"

    def test_python_changes_run_netsuke_typecheck(self) -> None:
        """Check Python changes run the code targets, including typecheck."""
        state = state_mod.HookState(changed_files=("src/app.py",))
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        mock_run_targets = mock.Mock(
            return_value=exec_mod.CommandResult(
                kind="code",
                cmd="netsuke build check-fmt lint typecheck",
                exit_code=0,
                stdout="",
                stderr="",
            )
        )
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({
                "check-fmt",
                "lint",
                "typecheck",
            }),
            run_commands=mock_run_targets,
        )
        evaluation = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )
        assert evaluation.blocked is False, (
            f"expected a non-blocking evaluation but got {evaluation!r}"
        )
        assert evaluation.targets_present == ("check-fmt", "lint", "typecheck"), (
            f"expected typecheck to be selected for Python changes but got "
            f"{evaluation.targets_present!r}"
        )
        assert mock_run_targets.call_args_list == [
            mock.call(
                REPO, exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"]), 12000
            ),
            mock.call(
                REPO, exec_mod.BuildTargetRequest(driver, "code", ["lint"]), 12000
            ),
            mock.call(
                REPO,
                exec_mod.BuildTargetRequest(driver, "code", ["typecheck"]),
                12000,
            ),
        ], f"expected one invocation per target but got {mock_run_targets.mock_calls!r}"

    def test_failed_build_target_is_recorded_in_the_evaluation(self) -> None:
        """A failed build target is recorded with its label and command."""
        state = state_mod.HookState(changed_files=("docs/users-guide.md",))
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"markdownlint"}),
            run_commands=lambda _repo, _request, _max_out: exec_mod.CommandResult(
                kind="markdown",
                cmd="netsuke build markdownlint",
                exit_code=1,
                stdout="bad docs",
                stderr="",
            ),
        )
        evaluation = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )
        assert evaluation.blocked is True, (
            f"expected a failed target to block but got {evaluation!r}"
        )
        assert evaluation.commands == (
            exec_mod.CommandResult(
                kind="markdown",
                cmd="netsuke build markdownlint",
                exit_code=1,
                stdout="bad docs",
                stderr="",
            ),
        ), f"expected the failed command to be recorded but got {evaluation.commands!r}"


_EVALUATION_DRIVER = driver_mod.BuildDriver(
    "make",
    "/opt/tools/make",
    "Makefile",
    selection_reason="selected by the test",
)

_EVALUATION_MAX_OUT = 4321

_FAILED_EXIT_CODE = 2

_FAILED_READ_PUBLICATIONS = 2


def _make_result(
    request: exec_mod.BuildTargetRequest,
    *,
    exit_code: int = 0,
    launched: bool = True,
) -> exec_mod.CommandResult:
    """Build the command result one target request would return."""
    target = request.targets[0]
    return exec_mod.CommandResult(
        kind=request.kind,
        cmd=f"{_EVALUATION_DRIVER.executable} {target}",
        exit_code=exit_code,
        stdout="" if exit_code == 0 else "boom",
        stderr="",
        launched=launched,
        targets=(target,),
    )


@dataclasses.dataclass(slots=True)
class _PartialRun:
    """One partial-selection evaluation and the requests it issued."""

    evaluation: quality_mod.QualityEvaluation
    requests: list[tuple[Path, exec_mod.BuildTargetRequest, int]]
    observer: RecordingObserver
    selection: state_mod.CategorySelection


def _run_partial_selection() -> _PartialRun:
    """Evaluate a code-and-Markdown change with one target missing each."""
    selection = quality_mod.select_categories(("src/app.py", "docs/guide.md"))
    requests: list[tuple[Path, exec_mod.BuildTargetRequest, int]] = []

    def run_commands(
        repo: Path,
        request: exec_mod.BuildTargetRequest,
        max_out: int,
    ) -> exec_mod.CommandResult:
        """Record each request and return a not-launched result."""
        requests.append((repo, request, max_out))
        return _make_result(request, launched=False)

    observer = RecordingObserver()
    stage = quality_mod.QualityStage(
        repo=REPO,
        driver=_EVALUATION_DRIVER,
        max_out=_EVALUATION_MAX_OUT,
        enumerate_targets=lambda _repo, _driver: enumerated(
            {"check-fmt", "markdownlint"}, launched=False
        ),
        run_commands=run_commands,
        observer=observer,
    )
    evaluation = quality_mod.evaluate_changes(stage, selection)
    return _PartialRun(
        evaluation=evaluation,
        requests=requests,
        observer=observer,
        selection=selection,
    )


class TestEvaluateChanges:
    """The evaluation retains every selected and observed value."""

    def test_no_requested_targets_returns_the_categories_and_driver(
        self,
    ) -> None:
        """A selection without targets never enumerates or runs a command."""
        observer = RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: pytest.fail(
                "a targetless selection must not enumerate"
            ),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "a targetless selection must not run a command"
            ),
            observer=observer,
        )
        selection = state_mod.CategorySelection(categories=frozenset({"code"}))

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_EVALUATION_DRIVER.name,
        ), f"expected the bare evaluation, got {evaluation!r}"
        assert observer.events == [], (
            f"a targetless selection reports nothing, got {observer.events!r}"
        )

    def test_a_partial_selection_returns_the_complete_evaluation(self) -> None:
        """The evaluation retains requested, present, skipped and commands."""
        run = _run_partial_selection()

        assert run.evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code", "markdown"}),
            build_driver=_EVALUATION_DRIVER.name,
            targets_requested=(
                "check-fmt",
                "lint",
                "typecheck",
                "markdownlint",
                "nixie",
            ),
            targets_present=("check-fmt", "markdownlint"),
            targets_skipped=("lint", "typecheck", "nixie"),
            commands=(
                _make_result(
                    exec_mod.BuildTargetRequest(
                        _EVALUATION_DRIVER, "code", ["check-fmt"]
                    ),
                    launched=False,
                ),
                _make_result(
                    exec_mod.BuildTargetRequest(
                        _EVALUATION_DRIVER, "markdown", ["markdownlint"]
                    ),
                    launched=False,
                ),
            ),
            worktree_may_have_changed=False,
        ), f"expected the complete partial evaluation, got {run.evaluation!r}"

    def test_a_partial_selection_requests_one_invocation_per_target(self) -> None:
        """Present targets run once each, in code-then-Markdown order."""
        run = _run_partial_selection()

        assert run.requests == [
            (
                REPO,
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, "code", ["check-fmt"]),
                _EVALUATION_MAX_OUT,
            ),
            (
                REPO,
                exec_mod.BuildTargetRequest(
                    _EVALUATION_DRIVER, "markdown", ["markdownlint"]
                ),
                _EVALUATION_MAX_OUT,
            ),
        ], f"expected one request per present target, got {run.requests!r}"

    def test_a_partial_selection_publishes_three_record_snapshots(self) -> None:
        """The pre-enumeration, enumerated and final facts are published."""
        run = _run_partial_selection()

        assert run.observer.selections == [
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": [],
                "targets_available_count": 0,
                "targets_skipped": [],
                "targets_run": [],
            },
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": ["check-fmt", "markdownlint"],
                "targets_available_count": 2,
                "targets_skipped": ["lint", "typecheck", "nixie"],
                "targets_run": [],
            },
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": ["check-fmt", "markdownlint"],
                "targets_available_count": 2,
                "targets_skipped": ["lint", "typecheck", "nixie"],
                "targets_run": [],
            },
        ], (
            "expected the pre-, post-enumeration and final snapshots, got "
            f"{run.observer.selections!r}"
        )

    @pytest.mark.parametrize(
        ("enumeration_launched", "command_launched", "expected"),
        [
            (False, False, False),
            (True, False, True),
            (False, True, True),
        ],
        ids=["quiet", "enumeration", "command"],
    )
    def test_the_worktree_flag_covers_the_enumeration_and_each_command(
        self,
        enumeration_launched: bool,
        command_launched: bool,
        expected: bool,
    ) -> None:
        """A mutation is reported when either a read or a command launched."""
        selection = quality_mod.select_categories(("src/app.py",))

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Return the one target result with the requested launch flag."""
            return _make_result(request, launched=command_launched)

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(
                {"check-fmt"}, launched=enumeration_launched
            ),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.worktree_may_have_changed is expected, (
            "expected the worktree flag to cover every launched operation, got "
            f"{evaluation.worktree_may_have_changed!r}"
        )
        assert evaluation.commands == (
            _make_result(
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, "code", ["check-fmt"]),
                launched=command_launched,
            ),
        ), f"expected the one command, got {evaluation.commands!r}"

    def test_the_worktree_flag_accumulates_across_commands(self) -> None:
        """An earlier launch keeps the flag true after a later quiet target."""
        selection = quality_mod.select_categories(("src/app.py",))
        available = {"check-fmt", "lint"}
        launch_by_target = {"check-fmt": True, "lint": False}

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Launch only the first target of the pair."""
            target = request.targets[0]
            return _make_result(request, launched=launch_by_target[target])

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(
                available, launched=False
            ),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.worktree_may_have_changed is True, (
            "an earlier launched command must keep the flag true even when the "
            f"last command did not launch, got {evaluation!r}"
        )
        assert [command.launched for command in evaluation.commands] == [
            True,
            False,
        ], f"expected one launched and one quiet command, got {evaluation.commands!r}"
        assert [command.targets for command in evaluation.commands] == [
            ("check-fmt",),
            ("lint",),
        ], f"expected the code targets in order, got {evaluation.commands!r}"

    def test_a_failed_code_target_does_not_stop_the_markdown_group(
        self,
    ) -> None:
        """Both groups run and the failures are retained in request order."""
        selection = quality_mod.select_categories(("src/app.py", "docs/guide.md"))
        available = {
            "check-fmt",
            "lint",
            "typecheck",
            "markdownlint",
            "nixie",
        }
        failures = {"lint"}

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Fail the lint target and pass every other target."""
            target = request.targets[0]
            return _make_result(
                request, exit_code=_FAILED_EXIT_CODE if target in failures else 0
            )

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(available),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.blocked is True, (
            f"expected the failed target to block, got {evaluation!r}"
        )
        assert evaluation.commands == tuple(
            _make_result(
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, kind, [target]),
                exit_code=_FAILED_EXIT_CODE if target in failures else 0,
            )
            for kind, target in (
                ("code", "check-fmt"),
                ("code", "lint"),
                ("code", "typecheck"),
                ("markdown", "markdownlint"),
                ("markdown", "nixie"),
            )
        ), f"expected both groups in order, got {evaluation.commands!r}"

    def test_an_enumeration_failure_retains_the_requested_targets(
        self,
    ) -> None:
        """A read failure records the categories, driver and launched read."""
        error = HookError("get_make_targets", "permission denied")
        selection = quality_mod.select_categories(("src/app.py",))
        observer = RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(error, launched=True),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "no command runs after an enumeration failure"
            ),
            observer=observer,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_EVALUATION_DRIVER.name,
            targets_requested=("check-fmt", "lint", "typecheck"),
            error=error,
            worktree_may_have_changed=True,
        ), f"expected the complete failure, got {evaluation!r}"
        assert observer.warnings == [
            (
                "Could not enumerate build targets (get_make_targets): "
                "the declared targets are unavailable"
            )
        ], f"expected one fixed warning, got {observer.warnings!r}"
        assert len(observer.selections) == _FAILED_READ_PUBLICATIONS, (
            "the stage must publish before and after the failed read, got "
            f"{observer.selections!r}"
        )
        assert all(
            fields["targets_available"] == []
            and fields["targets_available_count"] == 0
            and fields["targets_run"] == []
            for fields in observer.selections
        ), f"a failed read has no targets, got {observer.selections!r}"


# ---------------------------------------------------------------------------
# truncate
