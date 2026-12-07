"""Exercise blocking-reason formatting for failed quality checks.

These tests kill the ``formatting`` failure-render survivors tracked in
#36.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook.disk_space import LowSpace
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.execution import CommandResult
from post_turn_quality_stop_hook.state import HookState, QualityReport


def _command(
    *,
    cmd: str = "make lint",
    exit_code: int = 1,
    stdout: str = "",
    stderr: str = "",
) -> CommandResult:
    """Build a CommandResult from defaults, applying keyword overrides."""
    return CommandResult(
        kind="code",
        cmd=cmd,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
    )


class TestFormatCommandFailure:
    """Tests for _format_command_failure()."""

    def test_both_streams_combined(self) -> None:
        """Stdout and stderr join with a newline, stripped, and fenced."""
        result = formatting_mod._format_command_failure(
            _command(exit_code=2, stdout="out\n", stderr="err\n")
        )
        assert result == [
            "",
            "Command failed (exit 2): make lint",
            "```",
            "out\n\nerr",
            "```",
        ], f"unexpected failure block: {result!r}"

    def test_stdout_only(self) -> None:
        """With only stdout, the complete block omits stderr."""
        result = formatting_mod._format_command_failure(
            _command(stdout="just out\n", stderr="")
        )
        assert result == [
            "",
            "Command failed (exit 1): make lint",
            "```",
            "just out",
            "```",
        ], f"expected the stdout-only block but got {result!r}"

    def test_stderr_only(self) -> None:
        """With only stderr, the complete block omits stdout."""
        result = formatting_mod._format_command_failure(
            _command(stdout="", stderr="just err\n")
        )
        assert result == [
            "",
            "Command failed (exit 1): make lint",
            "```",
            "just err",
            "```",
        ], f"expected the stderr-only block but got {result!r}"

    def test_no_output_captured(self) -> None:
        """Empty stdout and stderr yield the complete placeholder block."""
        result = formatting_mod._format_command_failure(_command(stdout="", stderr=""))
        assert result == [
            "",
            "Command failed (exit 1): make lint",
            "```",
            "(no output captured)",
            "```",
        ], f"expected the no-output block but got {result!r}"

    def test_whitespace_only_streams_render_the_placeholder(self) -> None:
        """Streams that strip to nothing are treated as no output."""
        result = formatting_mod._format_command_failure(
            _command(stdout="   \n", stderr="\t\n")
        )
        assert result == [
            "",
            "Command failed (exit 1): make lint",
            "```",
            "(no output captured)",
            "```",
        ], f"expected the placeholder for blank streams but got {result!r}"

    def test_only_outer_whitespace_is_stripped(self) -> None:
        """Outer padding is removed while interior spacing and breaks survive."""
        result = formatting_mod._format_command_failure(
            _command(stdout="  out  \n", stderr="  err  \n")
        )
        assert result == [
            "",
            "Command failed (exit 1): make lint",
            "```",
            "out  \n\n  err",
            "```",
        ], f"expected outer-only stripping but got {result!r}"

    def test_an_empty_command_renders_an_empty_header_name(self) -> None:
        """An unrecorded command name leaves the header otherwise intact."""
        result = formatting_mod._format_command_failure(
            _command(cmd="", stdout="boom\n")
        )
        assert result == [
            "",
            "Command failed (exit 1): ",
            "```",
            "boom",
            "```",
        ], f"expected the empty-name header but got {result!r}"


class TestDetectedCategoryLabels:
    """Tests for _detected_category_labels()."""

    @pytest.mark.parametrize(
        ("categories", "expected"),
        [
            (set(), []),
            ({"code"}, ["Code"]),
            ({"markdown"}, ["Markdown"]),
            ({"code", "markdown"}, ["Code", "Markdown"]),
            ({"other"}, []),
            ({"other", "code"}, ["Code"]),
        ],
        ids=[
            "none",
            "code",
            "markdown",
            "both",
            "unknown",
            "unknown-and-code",
        ],
    )
    def test_labels_follow_category_membership(
        self, categories: set[str], expected: list[str]
    ) -> None:
        """Only code and markdown contribute their exact labels, in order."""
        result = formatting_mod._detected_category_labels(categories)

        assert result == expected, (
            f"expected {expected!r} for {categories!r} but got {result!r}"
        )


class TestFormatChangedFiles:
    """Tests for _format_changed_files()."""

    def test_the_default_reference_and_empty_list(self) -> None:
        """The default base reference renders a zero-file section."""
        result = formatting_mod._format_changed_files(HookState())

        assert result == ["", "Changed files vs origin/main: 0"], (
            f"expected the empty section but got {result!r}"
        )

    def test_an_empty_reference_renders_a_question_mark(self) -> None:
        """A missing base reference falls back to ``?`` in both places."""
        result = formatting_mod._format_changed_files(
            HookState(base_ref="", changed_files=("a.py",))
        )

        assert result == ["", "Changed files vs ?: 1", "- a.py"], (
            f"expected the fallback reference but got {result!r}"
        )

    def test_sixty_files_fit_without_a_remainder(self) -> None:
        """The cap admits exactly the configured number of files."""
        files = tuple(f"f{index}.py" for index in range(60))

        result = formatting_mod._format_changed_files(HookState(changed_files=files))

        assert result == [
            "",
            "Changed files vs origin/main: 60",
            *(f"- {path}" for path in files),
        ], f"expected all sixty files but got {result!r}"

    def test_sixty_one_files_gain_one_more_line(self) -> None:
        """One file over the cap is replaced by the exact remainder line."""
        files = tuple(f"f{index}.py" for index in range(61))

        result = formatting_mod._format_changed_files(HookState(changed_files=files))

        assert result == [
            "",
            "Changed files vs origin/main: 61",
            *(f"- {path}" for path in files[:60]),
            "- ... (+1 more)",
        ], f"expected the capped list and remainder but got {result!r}"


class TestFormatTargetSummary:
    """Tests for _format_target_summary()."""

    def test_every_populated_field_renders_its_exact_label_and_values(self) -> None:
        """Each target section keeps its label, separator and blank lines."""
        report = QualityReport(
            build_driver="make",
            targets_requested=("check-fmt", "lint"),
            targets_present=("check-fmt", "lint"),
            targets_run=("check-fmt", "lint", "typecheck"),
            targets_skipped=("markdownlint", "nixie"),
        )

        result = formatting_mod._format_target_summary(report)

        assert result == [
            "",
            "Build driver: make",
            "",
            "Requested build targets: check-fmt lint",
            "Targets present: check-fmt lint",
            "Targets run: check-fmt lint typecheck",
            "Targets skipped (missing): markdownlint nixie",
        ], f"expected the full target summary but got {result!r}"

    def test_an_empty_report_renders_nothing(self) -> None:
        """A report with no target fields contributes no lines."""
        summary = formatting_mod._format_target_summary(QualityReport())

        assert summary == [], f"expected no target lines but got {summary!r}"


class TestFormatReason:
    """Golden and filter tests for format_reason()."""

    def test_golden_failure_reason(self) -> None:
        """A representative failing state renders the exact blocking reason."""
        state = HookState(
            base_ref="origin/main",
            base_commit="abc1234",
            changed_files=("src/a.py",),
        )
        report = QualityReport(
            categories=frozenset({"code"}),
            commands=(
                _command(cmd="make lint", exit_code=1, stdout="boom", stderr="err!"),
            ),
        )
        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: origin/main (abc1234)",
            "",
            "Changed files vs origin/main: 1",
            "- src/a.py",
            "",
            "Detected change types: Code",
            "",
            "Command failed (exit 1): make lint",
            "```",
            "boom\nerr!",
            "```",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, report)
        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_only_failing_commands_are_reported(self) -> None:
        """Commands with exit_code 0 are filtered out; non-zero ones remain."""
        state = HookState(
            base_ref="origin/main",
            base_commit="abc1234",
        )
        report = QualityReport(
            commands=(
                _command(cmd="make good", exit_code=0, stdout="ok"),
                _command(cmd="make bad", exit_code=1, stderr="nope"),
            ),
        )
        reason = formatting_mod.format_reason(state, report)
        assert "Command failed (exit 1): make bad" in reason
        assert "make good" not in reason, "passing command must not be reported"

    def test_a_passing_only_report_renders_no_command_block(self) -> None:
        """A zero-status command contributes no failure section at all."""
        state = HookState(base_ref="main", base_commit="abc")
        report = QualityReport(
            commands=(_command(cmd="make good", exit_code=0, stdout="ok"),),
        )

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: main (abc)",
            "",
            "Changed files vs main: 0",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, report)
        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_the_default_reason_is_exact(self) -> None:
        """A bare state renders the headline, base and closing instruction."""
        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: origin/main (?)",
            "",
            "Changed files vs origin/main: 0",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(HookState(), QualityReport())

        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_an_empty_error_is_omitted_and_missing_base_falls_back(self) -> None:
        """Empty text and missing values take the documented fallbacks."""
        state = HookState(base_ref="", base_commit=None)
        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: ? (?)",
            "",
            "Changed files vs ?: 0",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, QualityReport(error=""))

        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_an_error_is_reported_after_the_headline(self) -> None:
        """A non-empty error renders its own labelled paragraph."""
        state = HookState(base_ref="main", base_commit="abc")
        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Error: git not found on PATH",
            "",
            "Diff base: main (abc)",
            "",
            "Changed files vs main: 0",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(
            state, QualityReport(error="git not found on PATH")
        )
        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_a_full_report_renders_every_section_exactly(self) -> None:
        """Categories, target fields and ordered failures keep their exact text."""
        changed_files = tuple(f"src/f{index:02d}.py" for index in range(60))
        state = HookState(
            base_ref="main",
            base_commit="c0ffee",
            changed_files=changed_files,
        )
        report = QualityReport(
            categories=frozenset({"code", "markdown"}),
            build_driver="make",
            targets_requested=("check-fmt", "lint", "markdownlint"),
            targets_present=("check-fmt", "lint", "markdownlint"),
            targets_run=("check-fmt", "lint"),
            targets_skipped=("markdownlint",),
            commands=(
                _command(cmd="make check-fmt", exit_code=0, stdout="ok"),
                _command(cmd="make lint", exit_code=2, stdout="boom\n", stderr="err\n"),
                _command(cmd="make typecheck", exit_code=-1, stderr="killed\n"),
                _command(cmd="make nixie", exit_code=1, stdout="  ", stderr="\t"),
            ),
        )

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: main (c0ffee)",
            "",
            "Changed files vs main: 60",
            *(f"- {path}" for path in changed_files),
            "",
            "Detected change types: Code, Markdown",
            "",
            "Build driver: make",
            "",
            "Requested build targets: check-fmt lint markdownlint",
            "Targets present: check-fmt lint markdownlint",
            "Targets run: check-fmt lint",
            "Targets skipped (missing): markdownlint",
            "",
            "Command failed (exit 2): make lint",
            "```",
            "boom\n\nerr",
            "```",
            "",
            "Command failed (exit -1): make typecheck",
            "```",
            "killed",
            "```",
            "",
            "Command failed (exit 1): make nixie",
            "```",
            "(no output captured)",
            "```",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, report)
        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_sixty_one_files_render_the_cap_and_remainder(self) -> None:
        """The changed-file list truncates at the cap with the exact remainder."""
        changed_files = tuple(f"docs/f{index:02d}.md" for index in range(61))
        state = HookState(
            base_ref="main",
            base_commit=None,
            changed_files=changed_files,
        )

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: main (?)",
            "",
            "Changed files vs main: 61",
            *(f"- {path}" for path in changed_files[:60]),
            "- ... (+1 more)",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])
        reason = formatting_mod.format_reason(state, QualityReport())

        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_an_unknown_category_adds_no_detected_line(self) -> None:
        """A category outside code and markdown renders no detected section."""
        state = HookState(base_ref="main", base_commit="abc")
        report = QualityReport(categories=frozenset({"other"}))

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: main (abc)",
            "",
            "Changed files vs main: 0",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, report)
        assert reason == expected, f"expected the exact reason but got {reason!r}"

    def test_a_markdown_only_reason_names_the_markdown_label(self) -> None:
        """A complete reason with one category renders only that label."""
        state = HookState(base_ref="main", base_commit="abc")
        report = QualityReport(categories=frozenset({"markdown"}))

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Diff base: main (abc)",
            "",
            "Changed files vs main: 0",
            "",
            "Detected change types: Markdown",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])

        reason = formatting_mod.format_reason(state, report)
        assert reason == expected, f"expected the exact reason but got {reason!r}"


# ---------------------------------------------------------------------------
# Skip notices

# ---------------------------------------------------------------------------


class TestLowSpaceNotice:
    """Tests for low_space_notice()."""

    def test_notice_names_each_volume_and_its_free_space(self) -> None:
        """Every filled volume is reported with its measured free space."""
        data = Path("/data")
        scratch = Path("/scratch")
        notice = formatting_mod.low_space_notice((
            LowSpace(path=data, free_bytes=0),
            LowSpace(path=scratch, free_bytes=1024),
        ))

        assert notice == (
            f"quality gates skipped: {data} has 0 B free, "
            f"{scratch} has 1.0 KiB free; free disk space and re-run"
        ), f"expected the exact notice but got {notice!r}"

    def test_a_path_with_a_newline_stays_on_one_line(self) -> None:
        """A legal newline in a path is escaped rather than splitting the notice."""
        notice = formatting_mod.low_space_notice((
            LowSpace(path=Path("/a\nb"), free_bytes=0),
        ))

        expected = str(Path("/a\nb")).replace("\n", "\\n")
        assert "\n" not in notice, f"expected one line but got {notice!r}"
        assert expected in notice, (
            f"expected the escaped path in the notice but got {notice!r}"
        )

    def test_a_path_with_a_carriage_return_is_escaped(self) -> None:
        """A carriage return in a path is escaped like the other line breaks."""
        notice = formatting_mod.low_space_notice((
            LowSpace(path=Path("/a\rb"), free_bytes=0),
        ))

        expected = str(Path("/a\rb")).replace("\r", "\\r")
        assert "\r" not in notice, f"expected one line but got {notice!r}"
        assert expected in notice, (
            f"expected the escaped carriage return but got {notice!r}"
        )

    def test_a_repo_with_a_newline_stays_on_one_line(self) -> None:
        """The exhaustion notice escapes a repository path with a newline."""
        notice = formatting_mod.disk_exhaustion_notice(
            repo=Path("/a\nb"), groups=("code",)
        )

        expected = str(Path("/a\nb")).replace("\n", "\\n")
        assert "\n" not in notice, f"expected one line but got {notice!r}"
        assert expected in notice, (
            f"expected the escaped repository in the notice but got {notice!r}"
        )

    def test_notice_is_a_single_line(self) -> None:
        """The notice stays on one stderr line for log collectors."""
        notice = formatting_mod.low_space_notice((
            LowSpace(path=Path("/data"), free_bytes=0),
        ))

        assert "\n" not in notice, f"expected one line but got {notice!r}"


class TestDiskExhaustionNotice:
    """Tests for disk_exhaustion_notice()."""

    def test_notice_names_the_groups_and_repository(self) -> None:
        """The notice names every affected group and the repository."""
        repo = Path("/repo")
        notice = formatting_mod.disk_exhaustion_notice(
            repo=repo,
            groups=("code", "markdown"),
        )

        assert notice == (
            f"quality gates skipped: {repo} reported disk exhaustion while "
            "running code, markdown targets (No space left on device); "
            "free disk space and re-run"
        ), f"expected the exact notice but got {notice!r}"

    def test_notice_without_groups_names_the_enumeration(self) -> None:
        """No affected group means the failure happened while reading targets."""
        repo = Path("/repo")
        notice = formatting_mod.disk_exhaustion_notice(repo=repo, groups=())

        assert notice == (
            f"quality gates skipped: {repo} reported disk exhaustion while "
            "reading build targets (No space left on device); "
            "free disk space and re-run"
        ), f"expected the enumeration notice but got {notice!r}"


class TestPreparationFailureDecision:
    """The preparation stage has its own decision builder."""

    def test_the_decision_names_the_preparation_error(self) -> None:
        """A preparation failure renders its error without quality fields."""
        state = HookState(base_ref="origin/main", base_commit="abc1234")
        error = HookError("prepare_run_stop_checks", "git not found on PATH")

        with mock.patch.object(
            formatting_mod, "quality_failure_decision"
        ) as quality_builder:
            decision = formatting_mod.preparation_failure_decision(state, error)

        assert decision.decision == "block"
        assert "Error: git not found on PATH" in decision.reason, (
            f"expected the preparation error but got {decision.reason!r}"
        )
        quality_builder.assert_not_called()

    def test_the_preparation_reason_is_exact(self) -> None:
        """Preparation renders the shared header and footer without quality fields."""
        state = HookState(
            base_ref="main",
            base_commit="abc",
            changed_files=("a.md",),
        )
        error = HookError("prepare_run_stop_checks", "git not found on PATH")

        decision = formatting_mod.preparation_failure_decision(state, error)

        expected = "\n".join([
            "Post-turn checks failed.",
            "",
            "Error: git not found on PATH",
            "",
            "Diff base: main (abc)",
            "",
            "Changed files vs main: 1",
            "- a.md",
            "",
            (
                "Fix the failures above. The checks will re-run at the end of "
                "the next turn."
            ),
        ])
        assert decision.reason == expected, (
            f"expected the exact preparation reason but got {decision.reason!r}"
        )
