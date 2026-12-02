"""Exercise working-tree, upstream-ref, and branch plumbing."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.observer import CommandToken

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

#: Queries the two quiet diffs make before a supplied untracked snapshot decides.
_EXPECTED_QUERIES_WITHOUT_UNTRACKED = 2

URL_REMOTE = "https://example.invalid/hub.git"


class _RecordingFetchObserver:
    """Fetch observer that records each callback it receives."""

    def __init__(self) -> None:
        """Start with no recorded callbacks."""
        self.starts = 0
        self.finishes: list[tuple[CommandToken | None, int]] = []

    def fetch_started(self) -> CommandToken | None:
        """Count one fetch start and return no token."""
        self.starts += 1
        return None

    def fetch_finished(self, token: CommandToken | None, exit_code: int) -> None:
        """Record one fetch finish with its token and status."""
        self.finishes.append((token, exit_code))


class TestHasUncommittedChanges:
    """Tests for has_uncommitted_changes()."""

    def test_clean_working_tree(self) -> None:
        """All three checks pass -> False."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),  # git diff --quiet
                _completed(0),  # git diff --cached --quiet
                _completed(0, stdout=""),  # git ls-files
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is False, f"expected dirty to be False but was {dirty!r}"
        assert err is None, f"expected no error but got {err!r}"
        expected_calls = 3
        assert mock_run.call_count == expected_calls
        assert mock_run.call_args_list[0] == mock.call(["git", "diff", "--quiet"], REPO)
        assert mock_run.call_args_list[1] == mock.call(
            ["git", "diff", "--cached", "--quiet"], REPO
        )
        assert mock_run.call_args_list[2] == mock.call(
            ["git", "ls-files", "--others", "--exclude-standard"], REPO
        )

    def test_unstaged_changes(self) -> None:
        """Git diff --quiet exits 1 -> True."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is True, f"expected dirty to be True but was {dirty!r}"
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)

    def test_staged_changes(self) -> None:
        """Git diff --cached --quiet exits 1 -> True."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),  # unstaged clean
                _completed(1),  # staged dirty
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is True, f"expected dirty to be True but was {dirty!r}"
        assert err is None, f"expected no error but got {err!r}"
        expected_calls = 2
        assert mock_run.call_count == expected_calls
        assert mock_run.call_args_list[0] == mock.call(["git", "diff", "--quiet"], REPO)
        assert mock_run.call_args_list[1] == mock.call(
            ["git", "diff", "--cached", "--quiet"], REPO
        )

    def test_untracked_files(self) -> None:
        """ls-files returns output -> True."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),
                _completed(0),
                _completed(0, stdout="newfile.py\n"),
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is True, f"expected dirty to be True but was {dirty!r}"
        assert err is None, f"expected no error but got {err!r}"
        assert mock_run.call_args_list[2] == mock.call(
            ["git", "ls-files", "--others", "--exclude-standard"], REPO
        )

    def test_diff_error(self) -> None:
        """Non-0/1 exit from diff -> None + error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad")
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None, f"expected dirty to be None on error but was {dirty!r}"
        assert err is not None, "expected an error message from git diff failure"
        assert "fatal: bad" in str(err), (
            f"expected fatal error in message but got {err!r}"
        )
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)

    def test_a_diff_that_never_started_is_an_error_not_dirty(self) -> None:
        """A launch failure is the unknown answer, never a dirty worktree.

        ``process.run`` reports a launch failure with the synthetic status
        ``1``, which ``git diff --quiet`` also uses for a dirty worktree.
        Reading that status as dirty would report a repository Git never
        inspected as having uncommitted work, so the flag decides first.
        """
        unlaunched = process_mod.LaunchedProcess(
            args=["git", "diff", "--quiet"],
            returncode=1,
            stdout="",
            stderr="cannot enter the repository",
            launched=False,
        )
        with mock.patch.object(git_mod, "run", return_value=unlaunched) as run:
            dirty, err = git_mod.has_uncommitted_changes(REPO)

        assert dirty is None, (
            f"a launch failure must be unknown, not dirty, got {dirty!r}"
        )
        assert err is not None, "a launch failure must be reported as an error"
        assert "could not be started" in str(err), (
            f"expected the launch failure in the message but got {err!r}"
        )
        assert run.call_count == 1, (
            "the first failed query must stop the check, not fall through to"
            " the staged-diff query"
        )

    def test_a_staged_diff_launch_failure_is_also_an_error(self) -> None:
        """The staged-diff query gets the same launch-failure handling."""
        launched = process_mod.LaunchedProcess(
            args=["git", "diff", "--quiet"], returncode=0, launched=True
        )
        unlaunched = process_mod.LaunchedProcess(
            args=["git", "diff", "--cached", "--quiet"],
            returncode=1,
            stderr="cannot enter the repository",
            launched=False,
        )
        with mock.patch.object(git_mod, "run", side_effect=[launched, unlaunched]):
            dirty, err = git_mod.has_uncommitted_changes(REPO)

        assert dirty is None
        assert err is not None
        assert "git diff --cached --quiet" in str(err), (
            f"the failed query must be named, got {err!r}"
        )

    def test_ls_files_error(self) -> None:
        """ls-files failure -> None + error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),
                _completed(0),
                _completed(128, stderr="fatal: oops"),
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None, f"expected dirty to be None on error but was {dirty!r}"
        assert err is not None, "expected an error message from git ls-files failure"
        assert "git ls-files failed" in str(err), (
            f"expected ls-files failure in message but got {err!r}"
        )
        assert mock_run.call_args_list[2] == mock.call(
            ["git", "ls-files", "--others", "--exclude-standard"], REPO
        )

    def test_a_supplied_empty_untracked_list_answers_clean_without_a_query(
        self,
    ) -> None:
        """A discovery snapshot with no untracked paths replaces ls-files."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [_completed(0), _completed(0)]
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=())

        assert (dirty, err) == (False, None)
        assert mock_run.call_count == _EXPECTED_QUERIES_WITHOUT_UNTRACKED, (
            "the supplied snapshot must replace the untracked query, got "
            f"{mock_run.call_args_list!r}"
        )

    def test_a_supplied_non_empty_untracked_list_answers_dirty_without_a_query(
        self,
    ) -> None:
        """A discovered untracked path is enough to report the tree dirty."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [_completed(0), _completed(0)]
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=("new.py",))

        assert (dirty, err) == (True, None)
        assert mock_run.call_count == _EXPECTED_QUERIES_WITHOUT_UNTRACKED, (
            "the supplied snapshot must replace the untracked query, got "
            f"{mock_run.call_args_list!r}"
        )

    def test_a_dirty_diff_short_circuits_before_the_supplied_list(self) -> None:
        """An unstaged change is definite, so the snapshot is never consulted."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=())

        assert (dirty, err) == (True, None)
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)

    def test_a_failing_diff_stays_an_error_with_a_supplied_list(self) -> None:
        """An unreadable diff is unknown even when untracked paths are known."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad index")
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=("new.py",))

        assert dirty is None
        assert err is not None
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)


# ---------------------------------------------------------------------------
# get_upstream_ref
# ---------------------------------------------------------------------------


class TestFetchRemoteBranchLaunchFailure:
    """A fetch whose transport cannot start still finishes its observation."""

    def test_a_launch_oserror_finishes_the_observation(self) -> None:
        """An ``OSError`` while starting Git is a failed fetch, not an escape.

        The start is already reported when Git is launched, so an exception
        here would leave an unmatched command in the log and would reach the
        pull-request gate as an exception rather than a failed-fetch answer.
        The launch failure is reported with the documented synthetic value.
        """
        observer = _RecordingFetchObserver()

        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError("git lost its execute bit")
        ):
            ok, error = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert ok is False
        assert error is not None, "a launch failure must be reported"
        assert "could not be started" in str(error)
        assert observer.starts == 1
        assert observer.finishes == [(None, git_mod.FETCH_LAUNCH_FAILURE_STATUS)], (
            "a launch failure must finish the observation with the synthetic"
            f" status, got {observer.finishes!r}"
        )

    def test_a_started_fetch_keeps_its_own_return_code(self) -> None:
        """A Git that ran and failed reports its real status, not the sentinel."""
        observer = _RecordingFetchObserver()

        with mock.patch.object(
            git_mod, "run", return_value=_completed(1, stderr="fatal: offline")
        ):
            ok, error = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert ok is False
        assert error is not None
        assert observer.finishes == [(None, 1)], (
            f"a started fetch must report its own status, got {observer.finishes!r}"
        )


class TestGetUpstreamRef:
    """Tests for get_upstream_ref()."""

    def test_returns_upstream(self) -> None:
        """Check the upstream ref is read from rev-parse output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="origin/main\n")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref == "origin/main", (
            f"expected upstream ref origin/main but got {ref!r}"
        )
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            REPO,
        )

    def test_no_upstream(self) -> None:
        """Check a failed rev-parse yields no upstream ref and an error message."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="no upstream")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None, f"expected no upstream ref but got {ref!r}"
        assert "no upstream" in str(err or ""), (
            f"expected no-upstream message but got {err!r}"
        )
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            REPO,
        )

    def test_empty_stdout(self) -> None:
        """Check empty rev-parse output yields no upstream ref and an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None, f"expected no upstream ref but got {ref!r}"
        assert err is not None, "expected an error when upstream stdout is empty"
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            REPO,
        )


# ---------------------------------------------------------------------------
# git_config_get
# ---------------------------------------------------------------------------


class TestCurrentBranch:
    """Tests for current_branch()."""

    def test_returns_branch_name(self) -> None:
        """The current branch name is returned with no error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="feature\n")
            branch, err = git_mod.current_branch(REPO)
        assert (branch, err) == ("feature", None)

    def test_detached_head_is_not_an_error(self) -> None:
        """A detached HEAD exits 0 with no name, which is not a failure."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="\n")
            branch, err = git_mod.current_branch(REPO)
        assert (branch, err) == (None, None)

    def test_command_failure_returns_error(self) -> None:
        """A failing branch lookup is surfaced, not swallowed."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: not a repo")
            branch, err = git_mod.current_branch(REPO)
        assert branch is None
        assert "fatal: not a repo" in str(err or "")


# ---------------------------------------------------------------------------
# resolve_upstream
# ---------------------------------------------------------------------------
