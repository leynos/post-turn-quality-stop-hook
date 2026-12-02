"""Exercise working-tree, upstream-ref, and branch plumbing."""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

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


class _TokenFetchObserver:
    """Fetch observer that returns a distinct token for each fetch."""

    def __init__(self) -> None:
        """Create the token and empty recordings."""
        self.token = object()
        self.starts = 0
        self.finishes: list[tuple[object, int]] = []

    def fetch_started(self) -> object:
        """Count one fetch start and return the token."""
        self.starts += 1
        return self.token

    def fetch_finished(self, token: object, exit_code: int) -> None:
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

    def test_the_diff_failure_message_is_exact(self) -> None:
        """The first failing query is named with its complete message."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad")
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_uncommitted_changes",
            "git diff --quiet failed: fatal: bad",
        )

    def test_the_staged_diff_failure_falls_back_to_stdout(self) -> None:
        """Each query names its own argv and falls back to stdout."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),
                _completed(128, stdout="staged output\n"),
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_uncommitted_changes",
            "git diff --cached --quiet failed: staged output",
        )

    def test_the_ls_files_failure_message_is_exact(self) -> None:
        """The untracked query reports its own hard-coded failure message."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),
                _completed(0),
                _completed(128, stdout="ls output\n"),
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_uncommitted_changes",
            "git ls-files failed: ls output",
        )

    def test_whitespace_only_untracked_output_is_clean(self) -> None:
        """Blank ls-files output is no files, not a dirty worktree."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0),
                _completed(0),
                _completed(0, stdout=" \n\t\n"),
            ]
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert (dirty, err) == (False, None)

    def test_the_launch_failure_message_is_exact(self) -> None:
        """A synthetic result names the query and its captured diagnostic."""
        unlaunched = process_mod.LaunchedProcess(
            args=["git", "diff", "--quiet"],
            returncode=1,
            stderr="cannot enter the repository",
            launched=False,
        )
        with mock.patch.object(git_mod, "run", return_value=unlaunched):
            dirty, err = git_mod.has_uncommitted_changes(REPO)
        assert dirty is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_uncommitted_changes",
            "git diff --quiet could not be started: cannot enter the repository",
        )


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


class TestFetchRemoteBranch:
    """Tests for fetch_remote_branch()'s command and observations."""

    def test_a_successful_fetch_uses_the_exact_command(self) -> None:
        """The fetch is the documented argv in the requested repository."""
        observer = _TokenFetchObserver()
        with mock.patch.object(git_mod, "run", return_value=_completed(0)) as run:
            ok, err = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert (ok, err) == (True, None)
        run.assert_called_once_with(["git", "fetch", "--quiet", "origin", "main"], REPO)
        assert observer.finishes == [(observer.token, 0)], (
            f"the fetch's own status must be reported, got {observer.finishes!r}"
        )

    def test_a_failed_fetch_prefers_stderr_and_names_the_operation(self) -> None:
        """The exact failure names the fetch and carries Git's stderr."""
        observer = _TokenFetchObserver()
        with mock.patch.object(
            git_mod,
            "run",
            return_value=_completed(128, stderr="fatal: offline", stdout="ignored"),
        ):
            ok, err = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert ok is False
        assert err is not None
        assert (err.operation, err.message) == (
            "fetch_remote_branch",
            "git fetch origin main failed: fatal: offline",
        )
        assert observer.finishes == [(observer.token, 128)]

    def test_a_failed_fetch_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(128, stdout="output only\n")
        ):
            ok, err = git_mod.fetch_remote_branch(REPO, "origin", "main")

        assert ok is False
        assert err is not None
        assert err.message == "git fetch origin main failed: output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )

    def test_a_launch_oserror_reports_the_token_and_exact_message(self) -> None:
        """An unstartable fetch still finishes the observation with its token."""
        observer = _TokenFetchObserver()
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            ok, err = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert ok is False
        assert err is not None
        assert (err.operation, err.message) == (
            "fetch_remote_branch",
            "git fetch origin main could not be started: [Errno 13] Permission denied",
        )
        assert observer.finishes == [
            (observer.token, git_mod.FETCH_LAUNCH_FAILURE_STATUS)
        ], (
            "a launch failure must finish the observation with the sentinel"
            f" status, got {observer.finishes!r}"
        )

    def test_a_synthetic_launch_failure_reports_the_sentinel_status(self) -> None:
        """A launched=False result is a launch failure, not a failed fetch."""
        observer = _TokenFetchObserver()
        synthetic = process_mod.LaunchedProcess(
            args=["git", "fetch", "--quiet", "origin", "main"],
            returncode=1,
            stderr="cannot enter the repository",
            launched=False,
        )
        with mock.patch.object(git_mod, "run", return_value=synthetic):
            ok, err = git_mod.fetch_remote_branch(
                REPO, "origin", "main", observer=observer
            )

        assert ok is False
        assert err is not None
        assert err.message == (
            "git fetch origin main failed: cannot enter the repository"
        ), f"expected the captured diagnostic but got {err.message!r}"
        assert observer.finishes == [
            (observer.token, git_mod.FETCH_LAUNCH_FAILURE_STATUS)
        ], (
            "a synthetic result must report the sentinel status, got"
            f" {observer.finishes!r}"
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
        """Check a failed rev-parse yields no upstream ref and its message."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="no upstream")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None, f"expected no upstream ref but got {ref!r}"
        assert err is not None, "expected an error when no upstream is configured"
        assert (err.operation, err.message) == ("get_upstream_ref", "no upstream"), (
            f"expected the exact failure message but got {err!r}"
        )
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            REPO,
        )

    def test_stderr_precedes_stdout(self) -> None:
        """Git's diagnostic is preferred over any standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                128, stderr="fatal: no upstream", stdout="ignored\n"
            )
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None
        assert err is not None
        assert err.message == "fatal: no upstream", (
            f"expected stderr to win but got {err.message!r}"
        )

    def test_stdout_is_the_fallback(self) -> None:
        """A failure with no stderr still reports the captured stdout."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout="output only\n")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None
        assert err is not None
        assert err.message == "output only", (
            f"expected stdout to explain the failure but got {err.message!r}"
        )

    def test_the_default_message_names_the_missing_upstream(self) -> None:
        """A silent failure still explains that no upstream is configured."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128)
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None
        assert err is not None
        assert err.message == "no upstream configured", (
            f"expected the default message but got {err.message!r}"
        )

    def test_empty_stdout(self) -> None:
        """Check empty rev-parse output yields no upstream ref and an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert ref is None, f"expected no upstream ref but got {ref!r}"
        assert err is not None, "expected an error when upstream stdout is empty"
        assert (err.operation, err.message) == (
            "get_upstream_ref",
            "git rev-parse returned empty upstream",
        ), f"expected the exact empty-output message but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            REPO,
        )

    def test_success_output_is_stripped(self) -> None:
        """Surrounding whitespace in the ref is not part of the name."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="origin/main  \n")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert (ref, err) == ("origin/main", None)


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
        assert err is not None
        assert (err.operation, err.message) == (
            "current_branch",
            "git branch --show-current failed: fatal: not a repo",
        )

    def test_a_silent_failure_falls_back_to_stdout(self) -> None:
        """A failure with no stderr still reports the captured stdout."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout="output only\n")
            branch, err = git_mod.current_branch(REPO)
        assert branch is None
        assert err is not None
        assert err.message == "git branch --show-current failed: output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )


# ---------------------------------------------------------------------------
# repo_root
# ---------------------------------------------------------------------------


class TestRepoRoot:
    """Tests for repo_root()."""

    def test_returns_the_stripped_repository_root(self) -> None:
        """The root is the stripped rev-parse output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="/repo/root  \n")
            root, err = git_mod.repo_root(REPO)
        assert (root, err) == (Path("/repo/root"), None)
        mock_run.assert_called_once_with(["git", "rev-parse", "--show-toplevel"], REPO)

    @pytest.mark.parametrize(
        ("result", "message"),
        [
            (
                _completed(128, stderr="fatal: not a repo", stdout="ignored"),
                "fatal: not a repo",
            ),
            (_completed(128, stdout="output only\n"), "output only"),
            (_completed(128), "not a git repository"),
        ],
        ids=["stderr-preferred", "stdout-fallback", "default-message"],
    )
    def test_a_failure_reports_the_available_output(
        self, result: subprocess.CompletedProcess[str], message: str
    ) -> None:
        """Git's stderr, then stdout, then a default explain the failure."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = result
            root, err = git_mod.repo_root(REPO)
        assert root is None
        assert err is not None
        assert (err.operation, err.message) == ("repo_root", message)

    def test_empty_success_output_is_an_error(self) -> None:
        """A successful command with no path cannot name a root."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=" \n\t")
            root, err = git_mod.repo_root(REPO)
        assert root is None
        assert err is not None
        assert (err.operation, err.message) == (
            "repo_root",
            "git rev-parse --show-toplevel returned empty output",
        )


# ---------------------------------------------------------------------------
# remote_names
# ---------------------------------------------------------------------------


class TestRemoteNames:
    """Tests for remote_names()."""

    def test_returns_every_name_sorted(self) -> None:
        """Remote names are sorted and duplicates are retained."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="upstream\norigin\norigin\n")
            names, err = git_mod.remote_names(REPO)
        assert (names, err) == (["origin", "origin", "upstream"], None)
        mock_run.assert_called_once_with(["git", "remote"], REPO)

    @pytest.mark.parametrize(
        ("result", "message"),
        [
            (
                _completed(128, stderr="fatal: no remotes", stdout="ignored"),
                "git remote failed: fatal: no remotes",
            ),
            (_completed(128, stdout="output only\n"), "git remote failed: output only"),
            (_completed(128), "git remote failed: "),
        ],
        ids=["stderr-preferred", "stdout-fallback", "no-output"],
    )
    def test_a_failure_reports_the_available_output(
        self, result: subprocess.CompletedProcess[str], message: str
    ) -> None:
        """Git's stderr, then stdout, then no detail explain the failure."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = result
            names, err = git_mod.remote_names(REPO)
        assert names is None
        assert err is not None
        assert (err.operation, err.message) == ("remote_names", message)


# ---------------------------------------------------------------------------
# is_three_way_merge_configured
# ---------------------------------------------------------------------------


class TestIsThreeWayMergeConfigured:
    """Tests for is_three_way_merge_configured()."""

    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            ("zdiff3\n", True),
            ("diff3-zealous\n", True),
            (" zdiff3 \n", True),
            ("diff3\n", False),
            ("merge\n", False),
            ("ZDIFF3\n", False),
            ("", False),
        ],
        ids=[
            "zdiff3",
            "diff3-zealous",
            "padded",
            "diff3",
            "merge",
            "other-case",
            "empty",
        ],
    )
    def test_only_the_three_way_styles_are_configured(
        self, stdout: str, expected: bool
    ) -> None:
        """Only ``zdiff3`` and ``diff3-zealous`` ask for three-way markers."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=stdout)
            configured = git_mod.is_three_way_merge_configured(REPO)
        assert configured is expected
        mock_run.assert_called_once_with(
            ["git", "config", "--get", "merge.conflictStyle"], REPO
        )

    def test_an_unset_key_is_not_three_way(self) -> None:
        """The exit status decides first, whatever stdout carries."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1, stdout="zdiff3\n")
            configured = git_mod.is_three_way_merge_configured(REPO)
        assert configured is False


# ---------------------------------------------------------------------------
# Real Git behaviour
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _IsolatedRepository:
    """A real repository and the isolated environment that created it."""

    repo: Path
    env: dict[str, str]


def _run_isolated_git(cwd: Path, env: dict[str, str], *args: str) -> str:
    """Run one Git command in an isolated environment and return its stdout."""
    git_program = shutil.which("git")
    assert git_program is not None, "the fixture skips when Git is unavailable"
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
        [git_program, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def isolated_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _IsolatedRepository:
    """Create a repository with a bare origin and an isolated Git environment.

    The fixture isolates the process environment as well, because the adapter
    under test reads it: a developer's global configuration must not decide
    what these behavioural checks observe.
    """
    if shutil.which("git") is None:
        pytest.skip("git is required for repository fixtures")

    home = tmp_path / "home"
    home.mkdir()
    global_config = home / "gitconfig"
    global_config.write_text("", encoding="utf-8")

    for key in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))

    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })

    origin = tmp_path / "origin.git"
    _run_isolated_git(tmp_path, env, "init", "--bare", "--quiet", str(origin))

    repo = tmp_path / "repo"
    repo.mkdir()
    _run_isolated_git(repo, env, "init", "--quiet", "-b", "feature")
    _run_isolated_git(repo, env, "config", "user.name", "Test")
    _run_isolated_git(repo, env, "config", "user.email", "test@example.com")
    _run_isolated_git(repo, env, "config", "commit.gpgsign", "false")
    _run_isolated_git(repo, env, "commit", "--allow-empty", "--quiet", "-m", "initial")
    _run_isolated_git(repo, env, "remote", "add", "origin", str(origin))
    _run_isolated_git(
        repo, env, "push", "--quiet", "--set-upstream", "origin", "feature"
    )
    return _IsolatedRepository(repo=repo, env=env)


class TestThreeWayMergeBehaviour:
    """The real Git configuration answers the conflict-style question."""

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            (None, False),
            ("zdiff3", True),
            ("diff3-zealous", True),
            ("diff3", False),
            ("merge", False),
        ],
        ids=["unset", "zdiff3", "diff3-zealous", "diff3", "merge"],
    )
    def test_a_real_repository_reports_its_effective_style(
        self,
        isolated_repository: _IsolatedRepository,
        configured: str | None,
        expected: bool,
    ) -> None:
        """Local configuration decides the answer without a merge."""
        if configured is not None:
            _run_isolated_git(
                isolated_repository.repo,
                isolated_repository.env,
                "config",
                "merge.conflictStyle",
                configured,
            )

        configured_three_way = git_mod.is_three_way_merge_configured(
            isolated_repository.repo
        )

        assert configured_three_way is expected


class TestUnpushedCommitsBehaviour:
    """The exactly-one-ahead boundary decides on a real history."""

    def test_a_freshly_pushed_branch_is_not_ahead(
        self, isolated_repository: _IsolatedRepository
    ) -> None:
        """The upstream is origin/feature and no local commit is pending."""
        upstream, upstream_err = git_mod.get_upstream_ref(isolated_repository.repo)
        ahead, ahead_err = git_mod.has_unpushed_commits(
            isolated_repository.repo, "origin/feature"
        )

        assert (upstream, upstream_err) == ("origin/feature", None)
        assert (ahead, ahead_err) == (False, None)

    def test_exactly_one_local_commit_is_ahead(
        self, isolated_repository: _IsolatedRepository
    ) -> None:
        """One commit beyond the upstream must not be mistaken for zero."""
        _run_isolated_git(
            isolated_repository.repo,
            isolated_repository.env,
            "commit",
            "--allow-empty",
            "--quiet",
            "-m",
            "local",
        )

        ahead, err = git_mod.has_unpushed_commits(
            isolated_repository.repo, "origin/feature"
        )

        assert (ahead, err) == (True, None), (
            f"one unpushed commit must report ahead, got {ahead!r} and {err!r}"
        )
