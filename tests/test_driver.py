"""Exercise build-driver discovery and make-target parsing."""

from __future__ import annotations

import contextlib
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

#: The PATH the controlled probe searches. The fake ``which`` answers only for
#: this path, so a probe that discards the enriched PATH cannot borrow an
#: answer from the host.
CONTROLLED_PATH = "/controlled/bin"

#: Environment snapshot and home the controlled selection supplies. They are
#: deliberately unlike the live process so a probe that drops either argument
#: is observable rather than accidentally equivalent.
CAPTURED_ENVIRON = {"PATH": "/captured/bin", "HOME": "/captured/home"}
CAPTURED_HOME = Path("/captured/home")

#: Executable names the controlled scenarios configure. They do not exist on
#: any host, so only the fake lookup can report them available.
NETSUKE_BIN = "t-netsuke"
MAKE_BIN = "t-make"

#: The driver facts for each supported explicit request.
_DRIVER_FACTS = {
    "make": ("Makefile", MAKE_BIN),
    "netsuke": ("Netsukefile", NETSUKE_BIN),
}


class _ExecutableProbe:
    """A ``shutil.which`` replacement that records every search.

    Parameters
    ----------
    available
        Executable names the controlled PATH contains.

    Attributes
    ----------
    calls
        Every ``(name, path)`` pair the production code searched.
    environment_calls
        Every ``(environ, home)`` pair handed to the environment builder.

    """

    def __init__(self, available: cabc.Iterable[str]) -> None:
        """Remember the available names and start empty search logs."""
        self._available = frozenset(available)
        self.calls: list[tuple[str, str | None]] = []
        self.environment_calls: list[tuple[cabc.Mapping[str, str], Path | None]] = []

    def __call__(self, executable: str, *, path: str | None = None) -> str | None:
        """Record one lookup and answer from the controlled PATH."""
        self.calls.append((executable, path))
        if path != CONTROLLED_PATH or executable not in self._available:
            return None
        return f"{CONTROLLED_PATH}/{executable}"


@contextlib.contextmanager
def _controlled_probe(
    available: cabc.Iterable[str] = (),
) -> typ.Iterator[_ExecutableProbe]:
    """Pin executable lookup to a sentinel PATH for the duration of a test."""
    probe = _ExecutableProbe(available)

    def fixed_environment(
        *_args: object,
        environ: cabc.Mapping[str, str],
        home: Path | None = None,
        **_kwargs: object,
    ) -> dict[str, str]:
        """Record the environment inputs and return the sentinel PATH."""
        probe.environment_calls.append((environ, home))
        return {"PATH": CONTROLLED_PATH}

    with (
        mock.patch.object(process_mod, "_subprocess_env", fixed_environment),
        mock.patch.object(process_mod.shutil, "which", probe),
    ):
        yield probe


def _options(
    *,
    build_driver: str = "auto",
    netsuke_bin: str = NETSUKE_BIN,
    make_bin: str = MAKE_BIN,
) -> state_mod.StopCheckOptions:
    """Return the runtime options a driver-selection test uses."""
    return state_mod.StopCheckOptions(
        always_fetch=False,
        max_out=12000,
        build_driver=build_driver,
        netsuke_bin=netsuke_bin,
        make_bin=make_bin,
        environ=CAPTURED_ENVIRON,
        environment_home=CAPTURED_HOME,
    )


def _assert_probe_used_controlled_path(
    probe: _ExecutableProbe, configured: cabc.Iterable[str]
) -> None:
    """Assert every lookup searched the controlled PATH for a configured tool."""
    names = set(configured)
    for name, path in probe.calls:
        assert name in names, f"unexpected executable probe {name!r}"
        assert path == CONTROLLED_PATH, (
            f"the probe for {name!r} searched {path!r}, not the supplied PATH"
        )
    for environment, home in probe.environment_calls:
        assert environment == CAPTURED_ENVIRON, (
            f"the probe used {environment!r}, not the supplied environment"
        )
        assert home == CAPTURED_HOME, (
            f"the probe used home {home!r}, not the supplied home"
        )


@dataclasses.dataclass(slots=True, frozen=True)
class _SelectionCase:
    """One automatic-selection scenario and the exact outcome it must produce."""

    files: tuple[str, ...]
    directories: tuple[str, ...]
    available: tuple[str, ...]
    expected: driver_mod.BuildDriver | HookError | None


#: Automatic selection decides from two manifest presences and two executable
#: availabilities. Each case states all four inputs, so a mutation to any
#: branch or conjunction changes at least one expected outcome.
_AUTO_SELECTION_CASES = (
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=driver_mod.BuildDriver(
                "netsuke",
                NETSUKE_BIN,
                "Netsukefile",
                "selected automatically from the Netsukefile",
            ),
        ),
        id="both-manifests-prefer-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(NETSUKE_BIN,),
            expected=driver_mod.BuildDriver(
                "netsuke",
                NETSUKE_BIN,
                "Netsukefile",
                "selected automatically from the Netsukefile",
            ),
        ),
        id="netsukefile-only-with-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Makefile",),
            directories=(),
            available=(MAKE_BIN,),
            expected=driver_mod.BuildDriver(
                "make",
                MAKE_BIN,
                "Makefile",
                "selected automatically from the Makefile",
            ),
        ),
        id="makefile-only-with-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Makefile",),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                "No supported build driver available. Add a Netsukefile with "
                "netsuke on PATH, or add a Makefile with make on PATH.",
            ),
        ),
        id="makefile-only-without-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                f"Cannot use netsuke: {NETSUKE_BIN} not found",
            ),
        ),
        id="netsukefile-only-without-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(MAKE_BIN,),
            expected=HookError(
                "select_build_driver",
                f"Cannot use netsuke: {NETSUKE_BIN} not found",
            ),
        ),
        id="netsukefile-only-without-netsuke-but-with-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(MAKE_BIN,),
            expected=driver_mod.BuildDriver(
                "make",
                MAKE_BIN,
                "Makefile",
                "selected automatically from the Makefile",
            ),
        ),
        id="both-manifests-netsuke-missing-make-fallback",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                "No supported build driver available. Add a Netsukefile with "
                "netsuke on PATH, or add a Makefile with make on PATH.",
            ),
        ),
        id="both-manifests-without-either-tool",
    ),
    pytest.param(
        _SelectionCase(
            files=(),
            directories=(),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=None,
        ),
        id="no-manifests",
    ),
    pytest.param(
        _SelectionCase(
            files=(),
            directories=("Netsukefile", "Makefile"),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=None,
        ),
        id="manifest-named-directories",
    ),
)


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
            enumeration = driver_mod.get_make_targets(tmp_path)

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError(
                "get_make_targets", f"could not read {makefile}: {exc}"
            ),
            launched=False,
        ), f"expected the exact read failure but got {enumeration!r}"

    def test_a_variable_expanded_target_line_does_not_abort_parsing(
        self, tmp_path: Path
    ) -> None:
        """A target line containing a make reference is scanned without raising."""
        makefile = tmp_path / "Makefile"
        makefile.write_text("$(TARGETS): dep\nlint:\n", encoding="utf-8")

        targets = driver_mod.parse_makefile(makefile)

        assert "lint" in targets, (
            f"expected the ordinary rule to survive the reference line but got "
            f"{targets!r}"
        )

    def test_missing_makefile_reports_an_unlaunched_enumeration(
        self, tmp_path: Path
    ) -> None:
        """A repository without a Makefile reports the exact launched sentinel."""
        enumeration = driver_mod.get_make_targets(tmp_path)

        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset(), exit_status=0, launched=False
        ), f"expected the unlaunched empty enumeration but got {enumeration!r}"

    def test_makefile_directory_reports_an_unlaunched_enumeration(
        self, tmp_path: Path
    ) -> None:
        """A directory named Makefile is not read, so it reports no launch."""
        (tmp_path / "Makefile").mkdir()

        enumeration = driver_mod.get_make_targets(tmp_path)

        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset(), exit_status=0, launched=False
        ), f"expected the unlaunched empty enumeration but got {enumeration!r}"


class TestMakefileHelpers:
    """Direct tests for the Makefile line and word parsing helpers."""

    def test_a_trailing_continuation_is_emitted(self) -> None:
        """A final continued line is kept even without a terminating line."""
        result = driver_mod._logical_makefile_lines("tail \\")

        assert result == ["tail  "], f"expected the continued line but got {result!r}"

    def test_a_continuation_joins_the_indented_following_line(self) -> None:
        """The continuation strips the following line's indentation."""
        result = driver_mod._logical_makefile_lines("first \\\n   second")

        assert result == ["first  second"], (
            f"expected the joined logical line but got {result!r}"
        )

    def test_an_even_trailing_backslash_count_is_literal(self) -> None:
        """Two trailing backslashes are literal, so the line does not continue."""
        result = driver_mod._logical_makefile_lines("even \\\\\nnext")

        assert result == ["even \\\\", "next"], (
            f"expected two literal lines but got {result!r}"
        )

    def test_recipe_and_comment_lines_declare_no_targets(self) -> None:
        """Tabs mark recipes and hashes mark comments, so neither names targets."""
        assert driver_mod._make_rule_target_names("\tfoo: bar") == set()
        assert driver_mod._make_rule_target_names("# docs: build") == set()

    def test_an_indented_rule_line_keeps_its_target_words(self) -> None:
        """Indentation before a rule does not change its target words."""
        result = driver_mod._make_rule_target_names("  lint check-fmt: build")

        assert result == {"lint", "check-fmt"}, (
            f"expected both targets but got {result!r}"
        )

    def test_an_uppercase_target_survives_the_separator_scan(self) -> None:
        """A target name containing X is not mistaken for a comment or assignment."""
        line = "Xtarget: dep"

        result = driver_mod._make_rule_separator_index(line)

        assert result == line.index(":"), f"expected the rule colon but got {result!r}"

    def test_a_leading_assignment_operator_stops_the_scan(self) -> None:
        """A line beginning with an assignment operator has no rule colon."""
        result = driver_mod._make_rule_separator_index("= value: x")

        assert result is None, f"expected no separator but got {result!r}"

    @pytest.mark.parametrize(
        "assignment",
        ["VAR := value", "VAR ::= value"],
        ids=["simple", "immediate"],
    )
    def test_an_assignment_is_not_a_rule_separator(self, assignment: str) -> None:
        """Both assignment spellings contain a colon but declare no target."""
        assert driver_mod._make_rule_target_names(assignment) == set()

    @pytest.mark.parametrize(
        ("line", "index", "expected"),
        [
            ("$(x)", 0, True),
            ("${x}", 0, True),
            ("$", 0, False),
            ("$x", 0, False),
            ("$X(", 0, False),
            ("a(b", 0, False),
            ("x$(", 1, True),
            ("$(x", 0, True),
            ("$(", 0, True),
        ],
        ids=[
            "parenthesised",
            "braced",
            "bare-dollar",
            "dollar-letter",
            "dollar-uppercase",
            "non-dollar-open",
            "qualified-dollar",
            "unclosed-reference",
            "reference-at-end",
        ],
    )
    def test_reference_detection_requires_a_dollar_and_an_opener(
        self, line: str, index: int, *, expected: bool
    ) -> None:
        """Only ``$(`` and ``${`` begin a make reference."""
        assert driver_mod._starts_make_reference(line, index) is expected

    def test_escaped_whitespace_stays_inside_one_target(self) -> None:
        """An escaped space does not split the target word."""
        result = driver_mod._split_make_target_words("target\\ with\\ spaces")

        assert result == {"target with spaces"}, (
            f"expected one escaped target but got {result!r}"
        )

    def test_a_leading_space_is_not_part_of_a_target(self) -> None:
        """A leading separator splits before any word, leaving no empty target."""
        assert driver_mod._split_make_target_words(" leading") == {"leading"}

    def test_a_trailing_escape_is_kept_in_the_target(self) -> None:
        """A final backslash is literal because it escapes no character."""
        result = driver_mod._split_make_target_words("trailing\\")

        assert result == {"trailing\\"}, (
            f"expected the literal backslash but got {result!r}"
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

        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset({"check-fmt", "lint"}),
            exit_status=0,
            launched=True,
        ), f"expected the exact successful enumeration but got {enumeration!r}"

    def test_a_synthetic_launch_failure_keeps_the_enumeration_unlaunched(
        self,
    ) -> None:
        """A synthetic unlaunched result is carried into the enumeration."""

        def runner(
            _cmd: list[str],
            _cwd: Path,
            _max_chars: int,
            *,
            on_stdout_chunk: object = None,
            **_kwargs: object,
        ) -> process_mod.LaunchedProcess:
            """Stream one edge and report a synthetic launch failure."""
            if callable(on_stdout_chunk):
                on_stdout_chunk("build lint: phony\n")
            return process_mod.LaunchedProcess(
                args=["netsuke", "generate"],
                returncode=0,
                stdout="build lint: phony\n",
                stderr="",
                launched=False,
            )

        enumeration = driver_mod.get_netsuke_targets(REPO, runner=runner)

        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset({"lint"}), exit_status=0, launched=False
        ), f"expected the unlaunched enumeration but got {enumeration!r}"

    def test_returns_error_on_failure(self) -> None:
        """Non-zero exit from netsuke -> error message."""
        with mock.patch.object(driver_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(1, stderr="netsuke: not found")
            enumeration = driver_mod.get_netsuke_targets(REPO)
        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError("get_netsuke_targets", "netsuke: not found"),
            exit_status=1,
            launched=True,
        ), f"expected the exact failed enumeration but got {enumeration!r}"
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
        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError("get_netsuke_targets", "netsuke not found on PATH"),
            launched=False,
        ), f"expected the exact missing-executable result but got {enumeration!r}"
        assert (
            enumeration.recorded_exit_status == launch_status_mod.LAUNCH_FAILURE_STATUS
        ), "a command that never started has no child status to record"

    def test_returns_a_launch_failure_when_the_executable_cannot_run(self) -> None:
        """PermissionError -> exact launch failure with the shared status."""
        launch_error = PermissionError(13, "Permission denied", "netsuke")
        with mock.patch.object(driver_mod, "run_bounded", side_effect=launch_error):
            enumeration = driver_mod.get_netsuke_targets(REPO)

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError(
                "get_netsuke_targets",
                f"netsuke cannot be executed: {launch_error}",
            ),
            launched=False,
        ), f"expected the exact launch failure but got {enumeration!r}"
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

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError(
                "get_netsuke_targets",
                f"netsuke cannot be executed: {launch_error}",
            ),
            launched=False,
        ), f"expected the exact launch failure but got {enumeration!r}"
        assert (
            enumeration.recorded_exit_status == launch_status_mod.LAUNCH_FAILURE_STATUS
        ), "a command that never started has no child status to record"

    def test_a_launch_error_without_a_filename_names_the_executable(self) -> None:
        """An error naming no file falls back to the executable's own name."""
        launch_error = OSError(8, "Exec format error")
        with mock.patch.object(driver_mod, "run_bounded", side_effect=launch_error):
            enumeration = driver_mod.get_netsuke_targets(REPO)

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError(
                "get_netsuke_targets",
                f"netsuke could not be launched: {launch_error}",
            ),
            launched=False,
        ), f"expected the executable fallback but got {enumeration!r}"

    def test_a_working_directory_failure_names_the_directory(self) -> None:
        """A refused working directory is named instead of the executable."""
        launch_error = PermissionError(13, "Permission denied", str(REPO))
        with mock.patch.object(driver_mod, "run_bounded", side_effect=launch_error):
            enumeration = driver_mod.get_netsuke_targets(REPO)

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError(
                "get_netsuke_targets",
                f"{REPO} could not be used as the working directory: {launch_error}",
            ),
            launched=False,
        ), f"expected the working-directory message but got {enumeration!r}"

    def test_a_synthetic_failure_keeps_the_child_status_and_flags(
        self,
    ) -> None:
        """A synthetic unlaunched failure keeps its status and remains unlaunched."""

        def runner(
            _cmd: list[str],
            _cwd: Path,
            _max_chars: int,
            **_kwargs: object,
        ) -> process_mod.LaunchedProcess:
            """Report a synthetic nonzero launch failure."""
            return process_mod.LaunchedProcess(
                args=["netsuke", "generate"],
                returncode=3,
                stdout="",
                stderr="generate failed",
                launched=False,
            )

        enumeration = driver_mod.get_netsuke_targets(REPO, runner=runner)

        assert enumeration == driver_mod.TargetEnumeration(
            available=HookError("get_netsuke_targets", "generate failed"),
            exit_status=3,
            launched=False,
        ), f"expected the synthetic failure result but got {enumeration!r}"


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

    @pytest.mark.parametrize("case", _AUTO_SELECTION_CASES)
    def test_automatic_selection_returns_the_exact_outcome(
        self, tmp_path: Path, case: _SelectionCase
    ) -> None:
        """Automatic selection maps the four facts to one exact outcome."""
        for name in case.files:
            (tmp_path / name).write_text("", encoding="utf-8")
        for name in case.directories:
            (tmp_path / name).mkdir()

        with _controlled_probe(case.available) as probe:
            result = driver_mod.select_build_driver(tmp_path, _options())

        assert result == case.expected, f"expected {case.expected!r} but got {result!r}"
        _assert_probe_used_controlled_path(probe, (NETSUKE_BIN, MAKE_BIN))

    @pytest.mark.parametrize("requested", ["make", "netsuke"])
    def test_an_explicit_request_returns_its_configured_driver(
        self, tmp_path: Path, requested: str
    ) -> None:
        """An explicit request wins over the automatic preference."""
        for manifest in ("Makefile", "Netsukefile"):
            (tmp_path / manifest).write_text("", encoding="utf-8")
        manifest, executable = _DRIVER_FACTS[requested]

        with _controlled_probe((NETSUKE_BIN, MAKE_BIN)) as probe:
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == driver_mod.BuildDriver(
            requested, executable, manifest, "selected by configuration"
        ), f"expected the explicit {requested} driver but got {result!r}"
        _assert_probe_used_controlled_path(probe, (NETSUKE_BIN, MAKE_BIN))

    @pytest.mark.parametrize(
        ("requested", "expected_name"),
        [(" MAKE ", "make"), (" Netsuke ", "netsuke")],
        ids=["make", "netsuke"],
    )
    def test_a_padded_request_is_normalized_before_use(
        self, tmp_path: Path, requested: str, expected_name: str
    ) -> None:
        """A request differing only in padding selects the same driver."""
        manifest, executable = _DRIVER_FACTS[expected_name]
        (tmp_path / manifest).write_text("", encoding="utf-8")

        with _controlled_probe((executable,)):
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == driver_mod.BuildDriver(
            expected_name, executable, manifest, "selected by configuration"
        ), f"expected the normalized {expected_name} driver but got {result!r}"

    @pytest.mark.parametrize(
        ("requested", "expected_message"),
        [
            ("make", "Cannot use make: Makefile is missing"),
            ("netsuke", "Cannot use netsuke: Netsukefile is missing"),
        ],
    )
    def test_a_missing_manifest_is_reported_before_a_missing_executable(
        self, tmp_path: Path, requested: str, expected_message: str
    ) -> None:
        """The manifest check precedes the executable check for a forced driver."""
        with _controlled_probe():
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == HookError("select_build_driver", expected_message), (
            f"expected {expected_message!r} but got {result!r}"
        )

    @pytest.mark.parametrize(
        ("requested", "expected_message"),
        [
            ("make", f"Cannot use make: {MAKE_BIN} not found"),
            ("netsuke", f"Cannot use netsuke: {NETSUKE_BIN} not found"),
        ],
    )
    def test_an_explicit_request_reports_a_missing_executable(
        self, tmp_path: Path, requested: str, expected_message: str
    ) -> None:
        """A present manifest with a missing tool explains the configured name."""
        manifest, _executable = _DRIVER_FACTS[requested]
        (tmp_path / manifest).write_text("", encoding="utf-8")

        with _controlled_probe():
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == HookError("select_build_driver", expected_message), (
            f"expected {expected_message!r} but got {result!r}"
        )

    def test_an_explicit_make_request_does_not_fall_back_to_netsuke(
        self, tmp_path: Path
    ) -> None:
        """A forced make request fails on its own manifest, not another's."""
        (tmp_path / "Netsukefile").write_text("", encoding="utf-8")

        with _controlled_probe((NETSUKE_BIN, MAKE_BIN)):
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver="make")
            )

        assert result == HookError(
            "select_build_driver", "Cannot use make: Makefile is missing"
        ), f"expected the make manifest failure but got {result!r}"

    def test_an_unsupported_request_is_rejected_before_any_probe(
        self, tmp_path: Path
    ) -> None:
        """The unsupported-driver message keeps the request's original text."""
        with _controlled_probe() as probe:
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=" Bogus ")
            )

        assert result == HookError(
            "select_build_driver",
            "Unsupported build driver ' Bogus '. Use auto, make, netsuke.",
        ), f"expected the unsupported-driver message but got {result!r}"
        assert probe.calls == [], (
            "an unsupported request must be rejected before probing executables"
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


class TestGetBuildTargets:
    """Tests for get_build_targets() driver dispatch."""

    def test_a_netsuke_driver_runs_generate_with_the_configured_executable(
        self, tmp_path: Path
    ) -> None:
        """Netsuke dispatch runs ``generate`` from the repository root."""
        calls: list[tuple[object, ...]] = []

        def runner(  # ruff:ignore[too-many-arguments]  # mirrors the bounded-runner seam.
            cmd: list[str],
            cwd: Path,
            max_chars: int,
            *,
            environ: cabc.Mapping[str, str] | None = None,
            home: Path | None = None,
            on_stdout_chunk: object = None,
        ) -> process_mod.LaunchedProcess:
            """Record the launch and stream one build edge."""
            calls.append((cmd, cwd, max_chars, environ, home))
            if callable(on_stdout_chunk):
                on_stdout_chunk("build lint: phony\n")
            return _completed(0)

        enumeration = driver_mod.get_build_targets(
            tmp_path,
            driver_mod.BuildDriver("netsuke", "custom-netsuke", "Netsukefile"),
            environ={"PATH": "/captured/bin"},
            home=Path("/captured/home"),
            runner=runner,
        )

        assert calls == [
            (
                ["custom-netsuke", "generate"],
                tmp_path,
                driver_mod._NETSUKE_ENUMERATION_OUTPUT_CHARS,
                {"PATH": "/captured/bin"},
                Path("/captured/home"),
            )
        ], f"expected one generate launch but got {calls!r}"
        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset({"lint"}), exit_status=0, launched=True
        ), f"expected the generated targets but got {enumeration!r}"

    def test_a_make_driver_reads_the_makefile_without_running_a_command(
        self, tmp_path: Path
    ) -> None:
        """Make dispatch parses the Makefile and never invokes the runner."""
        (tmp_path / "Makefile").write_text("check-fmt:\nlint:\n", encoding="utf-8")
        launches: list[object] = []

        def runner(*_args: object, **_kwargs: object) -> process_mod.LaunchedProcess:
            """Record any launch attempt by the make dispatch."""
            launches.append(_args)
            return _completed(0)

        enumeration = driver_mod.get_build_targets(
            tmp_path,
            driver_mod.BuildDriver("make", "custom-make", "Makefile"),
            runner=runner,
        )

        assert launches == [], "make target discovery must not run a command"
        assert enumeration == driver_mod.TargetEnumeration(
            available=frozenset({"check-fmt", "lint"}),
            exit_status=0,
            launched=False,
        ), f"expected the parsed Makefile targets but got {enumeration!r}"


class TestNetsukeManifestParsing:
    """Direct tests for the line-oriented Netsuke manifest parser."""

    def test_only_unindented_build_edges_contribute_targets(self) -> None:
        """Headers, indented edges and near-miss prefixes declare no targets."""
        manifest = "\n".join([
            "ninja_required_version = 1.11",
            "  build indented: phony",
            "builder: phony",
            "buildx: phony",
            "build",
            "build first: phony",
        ])

        assert _parse_whole(manifest) == {"first"}

    def test_special_outputs_are_skipped_without_stopping_the_parse(self) -> None:
        """``$`` and ``|`` outputs are filtered while later edges stay visible."""
        manifest = "\n".join([
            "build first after-dollar: phony",
            "build $dollar after-pipe |pipe second: phony",
            "build last: phony",
        ])

        assert _parse_whole(manifest) == {
            "first",
            "after-dollar",
            "after-pipe",
            "second",
            "last",
        }

    def test_an_overlong_output_token_is_discarded(self) -> None:
        """A token past the retention limit is dropped, not truncated and kept."""
        oversize = "x" * (driver_mod._NETSUKE_TARGET_LIMIT + 1)

        assert _parse_whole(f"build {oversize} lint: phony") == {"lint"}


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


# ---------------------------------------------------------------------------
# truncate
