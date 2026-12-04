"""Exercise merge-base, ancestry and launch-failure history queries."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from git_assertions import assert_mocked_failure

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook.errors import HookError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


REPO = Path("/fake/repo")


class TestMergeBase:
    """Tests for merge_base()."""

    def test_returns_commit_hash(self) -> None:
        """Successful merge-base -> stripped commit hash."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                0, stdout="abc123def4567890abc123def4567890abc123\n"
            )
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit == "abc123def4567890abc123def4567890abc123", (
            f"expected commit hash but got {commit!r}"
        )
        assert err is None, f"expected no error but got {err!r}"

    def test_returns_none_on_failure(self) -> None:
        """Non-zero exit from merge-base -> None + error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1, stderr="fatal: not a thing")
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit is None, f"expected None on failure but got {commit!r}"
        assert "fatal: not a thing" in str(err or ""), (
            f"expected error message but got {err!r}"
        )

    def test_asserts_merge_base_command(self) -> None:
        """run() is called with the correct merge-base command."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="abc\n")
            git_mod.merge_base(REPO, "origin/main")
        mock_run.assert_called_once_with(
            ["git", "merge-base", "origin/main", "HEAD"], REPO
        )

    def test_empty_stdout_returns_none(self) -> None:
        """Empty stdout -> None + error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="")
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit is None, f"expected None for empty output but got {commit!r}"
        assert err is not None, "expected an error for empty merge-base output"
        assert (err.operation, err.message) == (
            "merge_base",
            "git merge-base returned empty output",
        ), f"expected the exact empty-output error but got {err!r}"

    def test_a_custom_commit_is_compared(self) -> None:
        """A captured commit replaces the live HEAD in the argv."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="abc\n")
            commit, err = git_mod.merge_base(REPO, "origin/main", commit="deadbeef")
        assert (commit, err) == ("abc", None)
        mock_run.assert_called_once_with(
            ["git", "merge-base", "origin/main", "deadbeef"], REPO
        )

    def test_success_output_is_stripped(self) -> None:
        """Surrounding whitespace is not part of the commit hash."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="  abc123  \n")
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert (commit, err) == ("abc123", None)

    def test_a_failure_prefers_stderr_and_names_the_command(self) -> None:
        """Git's diagnostic wins over stdout and the command is quoted."""
        assert_mocked_failure(
            lambda: git_mod.merge_base(REPO, "origin/main"),
            _completed(1, stderr="fatal: not a thing", stdout="ignored\n"),
            "merge_base",
            "git merge-base origin/main HEAD failed: fatal: not a thing",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        assert_mocked_failure(
            lambda: git_mod.merge_base(REPO, "origin/main"),
            _completed(1, stdout="output only\n"),
            "merge_base",
            "git merge-base origin/main HEAD failed: output only",
        )

    def test_a_launch_failure_is_reported_exactly(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        assert_mocked_failure(
            lambda: git_mod.merge_base(REPO, "origin/main"),
            PermissionError(13, "Permission denied"),
            "merge_base",
            "git merge-base origin/main HEAD could not be started: Permission denied",
        )


class TestIsAncestor:
    """Tests for is_ancestor().

    ``git merge-base --is-ancestor`` answers with status ``0`` or ``1``, and a
    launch failure is reported with the same status ``1``. The launch check is
    what keeps "Git never ran" from being read as "not an ancestor".
    """

    def test_an_ancestor_answers_true(self) -> None:
        """Status 0 reports an ancestor with no error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0)
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert (ancestor, err) == (True, None)
        mock_run.assert_called_once_with(
            ["git", "merge-base", "--is-ancestor", "base", "HEAD"], REPO
        )

    def test_a_launched_status_one_reports_not_an_ancestor(self) -> None:
        """A launched command's status 1 is Git's own negative answer."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert (ancestor, err) == (False, None), (
            "a launched status 1 must stay a definite negative answer"
        )

    def test_a_launched_status_one_ignores_its_diagnostics(self) -> None:
        """Non-empty standard error does not turn status 1 into an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1, stderr="fatal: not an ancestor")
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert (ancestor, err) == (False, None), (
            "status 1 must stay a negative answer despite its diagnostics"
        )

    def test_a_launch_failure_is_undetermined(self) -> None:
        """A command Git never started cannot answer the comparison."""
        failure = process_mod.LaunchedProcess(
            args=["unit-test"],
            returncode=1,
            stderr="git could not be started",
            launched=False,
        )
        with mock.patch.object(git_mod, "run", return_value=failure):
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None, (
            "a launch failure must not be read as the status 1 negative answer"
        )
        assert err is not None, "a launch failure must explain itself"
        assert err.operation == "is_ancestor"

    def test_a_launch_oserror_names_the_command(self) -> None:
        """The launch failure message names the comparison that never ran."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None, "a launch error must be undetermined"
        assert err is not None, "a launch error must explain itself"
        assert (
            str(err) == "git merge-base --is-ancestor could not be started: "
            "Permission denied"
        ), "the launch error must name the command and cause"

    def test_another_status_is_reported_as_the_git_failure(self) -> None:
        """Any other status keeps Git's diagnostic as the failure."""
        assert_mocked_failure(
            lambda: git_mod.is_ancestor(REPO, "base", "HEAD"),
            _completed(128, stderr="fatal: bad revision", stdout="ignored\n"),
            "is_ancestor",
            "git merge-base --is-ancestor failed: fatal: bad revision",
        )

    def test_a_failure_prefers_stderr_over_stdout(self) -> None:
        """Git's standard error is reported when both streams carry text."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                2, stdout="stdout noise", stderr=" fatal: bad object \n"
            )
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None, "a Git failure must be undetermined"
        assert err is not None, "a Git failure must explain itself"
        assert err.operation == "is_ancestor", "the failure must name is_ancestor"
        assert str(err) == "git merge-base --is-ancestor failed: fatal: bad object", (
            "the failure must prefer stderr"
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A Git failure with no standard error reports standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(2, stdout=" fatal: bad object \n")
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None, "a Git failure must be undetermined"
        assert err is not None, "a Git failure must explain itself"
        assert str(err) == "git merge-base --is-ancestor failed: fatal: bad object", (
            "the failure must fall back to stdout"
        )

    def test_a_failure_without_output_still_names_the_comparison(self) -> None:
        """A silent failure ends at the command and an empty diagnostic."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(2)
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None, "a silent failure must be undetermined"
        assert err is not None, "a silent failure must explain itself"
        assert str(err) == "git merge-base --is-ancestor failed: ", (
            "the failure must name the command and empty diagnostic"
        )

    def test_a_launch_failure_message_is_exact(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        assert_mocked_failure(
            lambda: git_mod.is_ancestor(REPO, "base", "HEAD"),
            PermissionError(13, "Permission denied"),
            "is_ancestor",
            "git merge-base --is-ancestor could not be started: Permission denied",
        )


class TestLaunchFailures:
    """Every history query answers a launch failure instead of raising.

    Git can become unavailable after preparation, for example when the
    executable loses its execute bit. Each query returns an undetermined
    answer so the gate that asked records a skip rather than crashing.
    """

    @pytest.mark.parametrize(
        ("call", "operation"),
        [
            (lambda: git_mod.merge_base(REPO, "origin/main"), "merge_base"),
            (lambda: git_mod.head_commit(REPO), "head_commit"),
            (
                lambda: git_mod.is_ancestor(REPO, "base", "HEAD"),
                "is_ancestor",
            ),
        ],
        ids=["merge-base", "head-commit", "is-ancestor"],
    )
    def test_a_launch_oserror_is_reported(
        self, call: typ.Callable[[], tuple[object, object]], operation: str
    ) -> None:
        """A PermissionError becomes a HookError naming the operation."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            value, err = call()

        assert value is None, "a query that never ran has no answer"
        assert isinstance(err, HookError), f"expected a HookError, got {err!r}"
        assert err.operation == operation
