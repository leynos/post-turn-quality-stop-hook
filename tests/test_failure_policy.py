"""Exercise the pure classification of quality failures."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from quality_support import command as _command

from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError

# ---------------------------------------------------------------------------
# QualityEvaluation disk-exhaustion classification

# ---------------------------------------------------------------------------


def _evaluation_with(
    *commands: exec_mod.CommandResult, error: HookError | None = None
) -> state_mod.QualityEvaluation:
    """Build an evaluation from prepared command results."""
    return state_mod.QualityEvaluation(
        categories=frozenset({"code"}),
        build_driver="make",
        commands=commands,
        error=error,
    )


def _exhausted(kind: str = "code") -> exec_mod.CommandResult:
    """Build a failed command whose output reports a full disk."""
    return exec_mod.CommandResult(
        kind=kind,
        cmd="make --no-print-directory lint",
        exit_code=1,
        stdout="",
        stderr="No space left on device",
        disk_exhausted=True,
    )


class TestQualityEvaluationDiskExhaustion:
    """Disk exhaustion makes a failing evaluation indeterminate, not blocking."""

    def test_every_failure_showing_disk_exhaustion_is_indeterminate(self) -> None:
        """A run whose failures are all disk exhaustion allows the stop."""
        evaluation = _evaluation_with(_exhausted("code"), _exhausted("markdown"))

        assert evaluation.indeterminate is True, (
            f"expected an indeterminate evaluation but got {evaluation!r}"
        )
        assert evaluation.blocked is False, (
            f"expected the indeterminate evaluation not to block but got {evaluation!r}"
        )

    def test_a_passing_group_does_not_prevent_indeterminacy(self) -> None:
        """A passing group alongside an exhausted failure still allows the stop."""
        evaluation = _evaluation_with(_exhausted(), _command(kind="markdown"))

        assert evaluation.indeterminate is True, (
            f"expected the passing group not to block indeterminacy but got "
            f"{evaluation!r}"
        )

    def test_mixed_failures_still_block(self) -> None:
        """A genuine failure alongside disk exhaustion remains a block."""
        genuine = _command(kind="markdown", exit_code=1)

        evaluation = _evaluation_with(_exhausted(), genuine)

        assert evaluation.indeterminate is False, (
            f"expected a mixed failure not to be indeterminate but got {evaluation!r}"
        )
        assert evaluation.blocked is True, (
            f"expected the mixed failure to block but got {evaluation!r}"
        )

    def test_disk_exhaustion_message_without_the_flag_still_blocks(self) -> None:
        """The classification belongs to the adapter, not to the raw text."""
        unclassified = exec_mod.CommandResult(
            kind="code",
            cmd="make --no-print-directory lint",
            exit_code=1,
            stdout="",
            stderr="No space left on device",
        )

        evaluation = _evaluation_with(unclassified)

        assert evaluation.indeterminate is False, (
            f"expected an unclassified failure to block but got {evaluation!r}"
        )
        assert evaluation.blocked is True, (
            f"expected the unclassified failure to block but got {evaluation!r}"
        )

    def test_enumeration_error_showing_disk_exhaustion_is_indeterminate(self) -> None:
        """A target read that failed for lack of space allows the stop."""
        evaluation = _evaluation_with(
            error=HookError(
                "get_make_targets", "write failed: ENOSPC", disk_exhausted=True
            )
        )

        assert evaluation.indeterminate is True, (
            f"expected the enumeration failure to be indeterminate but got "
            f"{evaluation!r}"
        )
        assert evaluation.blocked is False, (
            f"expected the enumeration failure not to block but got {evaluation!r}"
        )

    def test_other_enumeration_error_still_blocks(self) -> None:
        """An ordinary enumeration failure keeps blocking the stop."""
        evaluation = _evaluation_with(
            error=HookError("get_make_targets", "permission denied")
        )

        assert evaluation.indeterminate is False, (
            f"expected the enumeration failure to block but got {evaluation!r}"
        )
        assert evaluation.blocked is True, (
            f"expected the enumeration failure to block but got {evaluation!r}"
        )

    def test_no_failures_are_never_indeterminate(self) -> None:
        """A passing evaluation is a pass, not an indeterminate outcome."""
        evaluation = _evaluation_with(_command())

        assert evaluation.indeterminate is False, (
            f"expected a passing evaluation not to be indeterminate but got "
            f"{evaluation!r}"
        )
        assert evaluation.blocked is False, (
            f"expected a passing evaluation not to block but got {evaluation!r}"
        )

    def test_an_empty_evaluation_is_never_indeterminate(self) -> None:
        """No commands and no error is a pass with nothing to classify."""
        evaluation = state_mod.QualityEvaluation()

        assert evaluation.indeterminate is False, (
            f"expected an empty evaluation not to be indeterminate but got "
            f"{evaluation!r}"
        )
        assert evaluation.blocked is False, (
            f"expected an empty evaluation not to block but got {evaluation!r}"
        )


# ---------------------------------------------------------------------------
# QualityEvaluation properties

# ---------------------------------------------------------------------------


class TestQualityEvaluationProperties:
    """Hypothesis properties for the immutable quality result."""

    @given(
        st.lists(
            st.tuples(st.integers(min_value=-5, max_value=5), st.booleans()),
            max_size=4,
        ),
        st.booleans(),
        st.booleans(),
    )
    def test_failure_classification_follows_errors_and_exit_codes(
        self,
        commands: list[tuple[int, bool]],
        has_error: bool,
        error_is_exhaustion: bool,
    ) -> None:
        """Blocking needs a failure, and not every failure disk-exhausted."""
        error = (
            HookError(
                "test",
                "No space left on device" if error_is_exhaustion else "boom",
                disk_exhausted=error_is_exhaustion,
            )
            if has_error
            else None
        )
        results = tuple(
            _command(exit_code=code, disk_exhausted=flag) for code, flag in commands
        )
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            commands=results,
            error=error,
        )

        failure_flags = [
            command.disk_exhausted for command in results if command.exit_code != 0
        ]
        if error is not None:
            failure_flags.append(error_is_exhaustion)
        has_failures = bool(failure_flags)
        indeterminate = has_failures and all(failure_flags)

        assert evaluation.indeterminate is indeterminate, (
            f"expected indeterminate={indeterminate} for commands={results!r} "
            f"and error={error!r} but got {evaluation!r}"
        )
        assert evaluation.blocked is (has_failures and not indeterminate), (
            f"expected blocked={has_failures and not indeterminate} for "
            f"commands={results!r} and error={error!r} but got {evaluation!r}"
        )

    def test_an_iterator_is_classified_as_one_snapshot(self) -> None:
        """A generator input cannot be consumed differently by the two checks."""
        commands = (_exhausted() for _ in range(1))

        evaluation = state_mod.QualityEvaluation(commands=tuple(commands))

        assert evaluation.indeterminate is True, (
            f"expected one exhausted failure to be indeterminate but got {evaluation!r}"
        )
        # A generator would be consumed by the first read; this pins that the
        # policy collects one snapshot before deciding.
        from post_turn_quality_stop_hook import failure_policy as policy_mod

        assert policy_mod.is_blocked(iter((_exhausted(),)), None) is False, (
            "expected a single exhausted iterator to allow the stop"
        )

    @given(st.booleans())
    def test_empty_commands_block_only_with_an_error(self, has_error: bool) -> None:
        """No commands and no error never blocks."""
        evaluation = state_mod.QualityEvaluation(
            commands=(),
            error=HookError("test", "boom") if has_error else None,
        )

        assert evaluation.blocked is has_error, (
            f"expected blocked={has_error} with no commands but got {evaluation!r}"
        )
