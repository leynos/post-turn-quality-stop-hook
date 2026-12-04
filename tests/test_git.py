"""Exercise working-tree, upstream-ref, and branch plumbing."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from git_assertions import assert_mocked_failure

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
    """Fetch observer that returns a token and records the finish callback."""

    def __init__(self) -> None:
        """Start with a fresh token and no recorded finishes."""
        self.token = object()
        self.finishes: list[tuple[object, int]] = []

    def fetch_started(self) -> object:
        """Return the token the finish callback must receive."""
        return self.token

    def fetch_finished(self, token: object, exit_code: int) -> None:
        """Record the token and status of one finished fetch."""
        self.finishes.append((token, exit_code))


REPO = Path("/fake/repo")

#: Queries the two quiet diffs make before a supplied untracked snapshot decides.
_EXPECTED_QUERIES_WITHOUT_UNTRACKED = 2

URL_REMOTE = "https://example.invalid/hub.git"


# ---------------------------------------------------------------------------
# has_uncommitted_changes
# ---------------------------------------------------------------------------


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

        assert (dirty, err) == (False, None), (
            "an empty snapshot must report a clean tree"
        )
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

        assert (dirty, err) == (True, None), (
            "a non-empty snapshot must report a dirty tree"
        )
        assert mock_run.call_count == _EXPECTED_QUERIES_WITHOUT_UNTRACKED, (
            "the supplied snapshot must replace the untracked query, got "
            f"{mock_run.call_args_list!r}"
        )

    def test_a_dirty_diff_short_circuits_before_the_supplied_list(self) -> None:
        """An unstaged change is definite, so the snapshot is never consulted."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=())

        assert (dirty, err) == (True, None), "a dirty diff must report a dirty tree"
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)

    def test_a_failing_diff_stays_an_error_with_a_supplied_list(self) -> None:
        """An unreadable diff is unknown even when untracked paths are known."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad index")
            dirty, err = git_mod.has_uncommitted_changes(REPO, untracked=("new.py",))

        assert dirty is None, "an unreadable diff must stay unknown"
        assert err is not None, "an unreadable diff must explain itself"
        mock_run.assert_called_once_with(["git", "diff", "--quiet"], REPO)

    def test_the_diff_failure_message_is_exact(self) -> None:
        """The first failing query is named with its complete message."""
        assert_mocked_failure(
            lambda: git_mod.has_uncommitted_changes(REPO),
            _completed(128, stderr="fatal: bad"),
            "has_uncommitted_changes",
            "git diff --quiet failed: fatal: bad",
        )

    def test_the_staged_diff_failure_falls_back_to_stdout(self) -> None:
        """Each query names its own argv and falls back to stdout."""
        assert_mocked_failure(
            lambda: git_mod.has_uncommitted_changes(REPO),
            [_completed(0), _completed(128, stdout="staged output\n")],
            "has_uncommitted_changes",
            "git diff --cached --quiet failed: staged output",
        )

    def test_the_ls_files_failure_message_is_exact(self) -> None:
        """The untracked query reports its own hard-coded failure message."""
        assert_mocked_failure(
            lambda: git_mod.has_uncommitted_changes(REPO),
            [
                _completed(0),
                _completed(0),
                _completed(128, stdout="ls output\n"),
            ],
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
        assert_mocked_failure(
            lambda: git_mod.has_uncommitted_changes(REPO),
            unlaunched,
            "has_uncommitted_changes",
            "git diff --quiet could not be started: cannot enter the repository",
        )


# ---------------------------------------------------------------------------
# get_upstream_ref
# ---------------------------------------------------------------------------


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
        assert_mocked_failure(
            lambda: git_mod.get_upstream_ref(REPO),
            _completed(128, stderr="no upstream"),
            "get_upstream_ref",
            "no upstream",
        )

    def test_stderr_precedes_stdout(self) -> None:
        """Git's diagnostic is preferred over any standard output."""
        assert_mocked_failure(
            lambda: git_mod.get_upstream_ref(REPO),
            _completed(128, stderr="fatal: no upstream", stdout="ignored\n"),
            "get_upstream_ref",
            "fatal: no upstream",
        )

    def test_stdout_is_the_fallback(self) -> None:
        """A failure with no stderr still reports the captured stdout."""
        assert_mocked_failure(
            lambda: git_mod.get_upstream_ref(REPO),
            _completed(128, stdout="output only\n"),
            "get_upstream_ref",
            "output only",
        )

    def test_the_default_message_names_the_missing_upstream(self) -> None:
        """A silent failure still explains that no upstream is configured."""
        assert_mocked_failure(
            lambda: git_mod.get_upstream_ref(REPO),
            _completed(128),
            "get_upstream_ref",
            "no upstream configured",
        )

    def test_empty_stdout(self) -> None:
        """Check empty rev-parse output yields no upstream ref and an error."""
        assert_mocked_failure(
            lambda: git_mod.get_upstream_ref(REPO),
            _completed(0, stdout=""),
            "get_upstream_ref",
            "git rev-parse returned empty upstream",
        )

    def test_success_output_is_stripped(self) -> None:
        """Surrounding whitespace in the ref is not part of the name."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="origin/main  \n")
            ref, err = git_mod.get_upstream_ref(REPO)
        assert (ref, err) == ("origin/main", None)


# ---------------------------------------------------------------------------
# current_branch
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
        assert_mocked_failure(
            lambda: git_mod.current_branch(REPO),
            _completed(128, stdout="output only\n"),
            "current_branch",
            "git branch --show-current failed: output only",
        )

    def test_reads_branch_show_current_and_strips_the_name(self) -> None:
        """The query uses ``branch --show-current`` and strips padding."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="  feature/x  \n")
            branch, err = git_mod.current_branch(REPO)
        assert (branch, err) == ("feature/x", None), (
            "the stripped branch name must be returned"
        )
        mock_run.assert_called_once_with(["git", "branch", "--show-current"], REPO)

    def test_a_whitespace_only_name_is_a_detached_head(self) -> None:
        """Whitespace around an absent name is still no branch, not an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=" \t\n")
            branch, err = git_mod.current_branch(REPO)
        assert (branch, err) == (None, None), (
            "a whitespace-only name must not become a branch"
        )

    def test_a_failure_prefers_stderr_over_stdout(self) -> None:
        """Git's standard error is reported when both streams carry text."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                128, stdout="stdout noise", stderr=" fatal: not a repo \n"
            )
            branch, err = git_mod.current_branch(REPO)
        assert branch is None, "a failed lookup must report no branch"
        assert err is not None, "a failed lookup must explain itself"
        assert err.operation == "current_branch", "the failure must name the query"
        assert str(err) == "git branch --show-current failed: fatal: not a repo", (
            "the failure must prefer stderr"
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A failure with no standard error reports the standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout=" fatal: not a repo \n")
            branch, err = git_mod.current_branch(REPO)
        assert branch is None, "a failed lookup must report no branch"
        assert err is not None, "a failed lookup must explain itself"
        assert str(err) == "git branch --show-current failed: fatal: not a repo", (
            "the failure must fall back to stdout"
        )

    def test_a_failure_without_output_says_so(self) -> None:
        """A silent failure still names the command and the empty diagnostic."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128)
            branch, err = git_mod.current_branch(REPO)
        assert branch is None, "a silent failure must report no branch"
        assert err is not None, "a silent failure must explain itself"
        assert str(err) == "git branch --show-current failed: ", (
            "the silent failure must name the command and empty diagnostic"
        )


# ---------------------------------------------------------------------------
# fetch_remote_branch
# ---------------------------------------------------------------------------


class TestFetchRemoteBranch:
    """Tests for fetch_remote_branch()'s command and failure reporting."""

    def test_a_successful_fetch_reports_completion(self) -> None:
        """A zero exit reports success and finishes the observation with zero."""
        observer = _RecordingFetchObserver()
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0)
            ok, err = git_mod.fetch_remote_branch(
                REPO, "upstream", "feature/x", observer=observer
            )
        assert (ok, err) == (True, None), "a successful fetch must not error"
        assert observer.starts == 1, "the observer must see one fetch start"
        assert observer.finishes == [(None, 0)], (
            "the finish must report the zero status"
        )
        mock_run.assert_called_once_with(
            ["git", "fetch", "--quiet", "upstream", "feature/x"], REPO
        )

    def test_a_successful_fetch_without_an_observer_is_fine(self) -> None:
        """No observer means no callbacks, not a missing-collaborator crash."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0)
            ok, err = git_mod.fetch_remote_branch(REPO, "upstream", "feature/x")
        assert (ok, err) == (True, None), "an absent observer must not fail the fetch"

    def test_a_successful_fetch_finishes_with_its_started_token(self) -> None:
        """The finish callback receives the exact token the start returned."""
        observer = _TokenFetchObserver()
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0)
            ok, err = git_mod.fetch_remote_branch(
                REPO, "upstream", "feature/x", observer=observer
            )
        assert (ok, err) == (True, None), "a successful fetch must not error"
        assert observer.finishes == [(observer.token, 0)], (
            "the finish must receive the started token"
        )

    def test_a_launch_failure_finishes_with_its_started_token(self) -> None:
        """An OSError still finishes the record against the started token."""
        observer = _TokenFetchObserver()
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError("git lost its execute bit")
        ):
            ok, err = git_mod.fetch_remote_branch(
                REPO, "upstream", "feature/x", observer=observer
            )
        assert ok is False, "a launch failure must report failure"
        assert err is not None, "a launch failure must explain itself"
        assert observer.finishes == [
            (observer.token, git_mod.FETCH_LAUNCH_FAILURE_STATUS)
        ], "the launch failure must keep the token and sentinel"

    def test_a_failure_prefers_stderr_over_stdout(self) -> None:
        """Git's standard error becomes the failure message when present."""
        observer = _RecordingFetchObserver()
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                1, stdout="stdout noise", stderr=" fatal: no such branch \n"
            )
            ok, err = git_mod.fetch_remote_branch(
                REPO, "upstream", "feature/x", observer=observer
            )
        assert ok is False, "a failed fetch must report failure"
        assert err is not None, "a failed fetch must explain itself"
        assert err.operation == "fetch_remote_branch", "the failure must name the fetch"
        assert (
            str(err) == "git fetch upstream feature/x failed: fatal: no such branch"
        ), "the failure must prefer stderr"
        assert observer.finishes == [(None, 1)], (
            "the observer must record the real status"
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A failure with no standard error reports the standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout=" fatal: unreachable \n")
            ok, err = git_mod.fetch_remote_branch(REPO, "upstream", "feature/x")
        assert ok is False, "a failed fetch must report failure"
        assert err is not None, "a failed fetch must explain itself"
        assert str(err) == "git fetch upstream feature/x failed: fatal: unreachable", (
            "the failure must fall back to stdout"
        )

    def test_a_failure_without_output_still_names_the_fetch(self) -> None:
        """A silent failure ends at the command and an empty diagnostic."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(2)
            ok, err = git_mod.fetch_remote_branch(REPO, "upstream", "feature/x")
        assert ok is False, "a silent failure must report failure"
        assert err is not None, "a silent failure must explain itself"
        assert str(err) == "git fetch upstream feature/x failed: ", (
            "the failure must name the command and empty diagnostic"
        )

    def test_a_launch_error_without_an_observer_is_reported(self) -> None:
        """A transport that cannot start is a failed fetch, not an escape."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError("git lost its execute bit")
        ):
            ok, err = git_mod.fetch_remote_branch(REPO, "upstream", "feature/x")
        assert ok is False, "a launch error must report failure"
        assert err is not None, "a launch error must explain itself"
        assert err.operation == "fetch_remote_branch", (
            "the launch error must name the fetch"
        )
        assert (
            str(err) == "git fetch upstream feature/x could not be started: "
            "git lost its execute bit"
        ), "the launch error must include the cause"


# ---------------------------------------------------------------------------
# ref_exists
# ---------------------------------------------------------------------------


class TestRefExists:
    """Tests for ref_exists()'s three-way exit-code split."""

    def test_an_existing_ref_reports_true(self) -> None:
        """Exit zero means the ref was found."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0)
            exists, err = git_mod.ref_exists(REPO, "refs/heads/feature/x")
        assert (exists, err) == (True, None), (
            "an existing ref must report true without an error"
        )
        mock_run.assert_called_once_with(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/feature/x"],
            REPO,
        )

    def test_a_missing_ref_is_not_an_error(self) -> None:
        """Exit one is Git's quiet "no such ref" answer."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1, stderr="fatal: not found")
            exists, err = git_mod.ref_exists(REPO, "refs/heads/missing")
        assert (exists, err) == (False, None), (
            "a missing ref is a quiet negative answer"
        )

    def test_a_malformed_ref_is_reported_as_missing(self) -> None:
        """``--quiet`` makes an invalid ref indistinguishable from an absent one.

        Git exits one rather than diagnosing the malformed name, so the helper
        must not invent an error the command did not report.
        """
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            exists, err = git_mod.ref_exists(REPO, "refs/heads/bad..name")
        assert (exists, err) == (False, None), (
            "a malformed ref must look like a missing one"
        )

    def test_another_status_prefers_stderr(self) -> None:
        """A non-0/1 status becomes an error carrying Git's standard error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                128, stdout="stdout noise", stderr=" fatal: not a repo \n"
            )
            exists, err = git_mod.ref_exists(REPO, "refs/heads/main")
        assert exists is False, "an error exit must not report an existing ref"
        assert err is not None, "an error exit must explain itself"
        assert err.operation == "ref_exists", "the failure must name ref_exists"
        assert str(err) == "fatal: not a repo", "the failure must prefer stderr"

    def test_another_status_falls_back_to_stdout(self) -> None:
        """A non-0/1 status with no standard error reports standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(2, stdout=" fatal: bad object \n")
            exists, err = git_mod.ref_exists(REPO, "refs/heads/main")
        assert exists is False, "an error exit must not report an existing ref"
        assert err is not None, "an error exit must explain itself"
        assert str(err) == "fatal: bad object", "the failure must use stdout"

    @pytest.mark.parametrize(
        "result",
        [_completed(2), _completed(2, stdout=" \n", stderr="\t")],
        ids=["silent", "whitespace-only"],
    )
    def test_another_status_without_output_uses_the_fallback(
        self, result: subprocess.CompletedProcess[str]
    ) -> None:
        """An error exit with nothing to report still explains itself."""
        with mock.patch.object(git_mod, "run", return_value=result):
            exists, err = git_mod.ref_exists(REPO, "refs/heads/main")
        assert exists is False, "an error exit must not report an existing ref"
        assert err is not None, "an error exit must explain itself"
        assert str(err) == "git show-ref failed", (
            "the fallback must explain the silent failure"
        )


# ---------------------------------------------------------------------------
# verify_ref
# ---------------------------------------------------------------------------


class TestVerifyRef:
    """Tests for verify_ref()'s command and message."""

    def test_a_resolvable_ref_reports_true(self) -> None:
        """Exit zero means the ref resolves."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="abc123\n")
            ok, err = git_mod.verify_ref(REPO, "refs/heads/feature/x")
        assert (ok, err) == (True, None), "a resolvable ref must report true"
        mock_run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--quiet", "refs/heads/feature/x"],
            REPO,
        )

    @pytest.mark.parametrize(
        "result",
        [
            _completed(1),
            _completed(128, stdout="ignored output", stderr="fatal: bad revision"),
        ],
        ids=["missing", "fatal"],
    )
    def test_an_unresolvable_ref_names_the_ref(
        self, result: subprocess.CompletedProcess[str]
    ) -> None:
        """Every failure reports only the ref, discarding Git's own output."""
        with mock.patch.object(git_mod, "run", return_value=result):
            ok, err = git_mod.verify_ref(REPO, "refs/heads/feature/x")
        assert ok is False, "an unresolvable ref must report false"
        assert err is not None, "an unresolvable ref must explain itself"
        assert err.operation == "verify_ref", "the failure must name verify_ref"
        assert str(err) == "Cannot resolve refs/heads/feature/x", (
            "the failure must name the ref only"
        )


# ---------------------------------------------------------------------------
# remote_url
# ---------------------------------------------------------------------------


class TestRemoteUrl:
    """Tests for remote_url()'s command and failure reporting."""

    def test_a_configured_remote_returns_its_url(self) -> None:
        """The URL is read from ``remote get-url`` and stripped."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=f"  {URL_REMOTE} \n")
            url, err = git_mod.remote_url(REPO, "upstream")
        assert (url, err) == (URL_REMOTE, None), "the configured URL must be returned"
        mock_run.assert_called_once_with(["git", "remote", "get-url", "upstream"], REPO)

    def test_a_missing_remote_prefers_stderr(self) -> None:
        """Git's "No such remote" diagnostic becomes the failure message."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                2,
                stdout="stdout noise",
                stderr=" error: No such remote 'upstream' \n",
            )
            url, err = git_mod.remote_url(REPO, "upstream")
        assert url is None, "a missing remote must report no URL"
        assert err is not None, "a missing remote must explain itself"
        assert err.operation == "remote_url", "the failure must name remote_url"
        assert (
            str(err)
            == "git remote get-url upstream failed: error: No such remote 'upstream'"
        ), "the failure must prefer stderr"

    def test_a_missing_remote_falls_back_to_stdout(self) -> None:
        """A failure with no standard error reports standard output."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                2, stdout=" error: No such remote 'upstream' \n"
            )
            url, err = git_mod.remote_url(REPO, "upstream")
        assert url is None, "a missing remote must report no URL"
        assert err is not None, "a missing remote must explain itself"
        assert (
            str(err)
            == "git remote get-url upstream failed: error: No such remote 'upstream'"
        ), "the failure must fall back to stdout"

    def test_a_failure_without_output_still_names_the_remote(self) -> None:
        """A silent failure ends at the command and an empty diagnostic."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(2)
            url, err = git_mod.remote_url(REPO, "upstream")
        assert url is None, "a silent failure must report no URL"
        assert err is not None, "a silent failure must explain itself"
        assert str(err) == "git remote get-url upstream failed: ", (
            "the failure must name the command and empty diagnostic"
        )

    @pytest.mark.parametrize("stdout", ["", " \t\n"], ids=["empty", "whitespace"])
    def test_an_empty_url_is_an_error(self, stdout: str) -> None:
        """A zero exit with no URL cannot answer the question."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=stdout)
            url, err = git_mod.remote_url(REPO, "upstream")
        assert url is None, "an empty URL must report none"
        assert err is not None, "an empty URL must explain itself"
        assert err.operation == "remote_url", "the failure must name remote_url"
        assert str(err) == "git remote get-url upstream returned empty output", (
            "the failure must describe the empty output"
        )
