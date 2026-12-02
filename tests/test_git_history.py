"""Exercise commit-history queries used by the stop-hook gates."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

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
URL_REMOTE = "https://example.invalid/hub.git"


class _NoopFetchObserver:
    """Fetch observer that records nothing but satisfies the fetch port."""

    def fetch_started(self) -> None:
        """Return no token."""

    def fetch_finished(self, token: None, exit_code: int) -> None:
        """Accept a finish notification."""


class TestHasUnpushedCommits:
    """Tests for has_unpushed_commits()."""

    def test_ahead_of_upstream(self) -> None:
        """Check a positive commit count reports unpushed commits."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="2\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is True, f"expected ahead to be True but was {ahead!r}"
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "rev-list", "--count", "origin/main..HEAD"], REPO
        )

    def test_not_ahead_of_upstream(self) -> None:
        """Check a zero commit count reports no unpushed commits."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="0\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is False, f"expected ahead to be False but was {ahead!r}"
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "rev-list", "--count", "origin/main..HEAD"], REPO
        )

    def test_exactly_one_ahead(self) -> None:
        """One unpushed commit is still ahead (guards ``> 0`` against ``> 1``).

        Kills the exactly-one-ahead boundary survivor tracked in #30.
        """
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="1\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is True, (
            f"expected ahead to be True for one commit but was {ahead!r}"
        )
        assert err is None, f"expected no error but got {err!r}"

    def test_rev_list_error(self) -> None:
        """Check a failed rev-list yields ``None`` and carries the Git error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad revision")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None, f"expected ahead to be None on error but was {ahead!r}"
        assert err is not None, "expected an error message from rev-list failure"
        assert "fatal: bad revision" in str(err), (
            f"expected bad revision error in message but got {err!r}"
        )
        mock_run.assert_called_once_with(
            ["git", "rev-list", "--count", "origin/main..HEAD"], REPO
        )

    def test_empty_output(self) -> None:
        """Check empty rev-list output yields ``None`` and an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None, (
            f"expected ahead to be None for empty output but was {ahead!r}"
        )
        assert "empty output" in str(err or ""), (
            f"expected empty output error but got {err!r}"
        )
        mock_run.assert_called_once_with(
            ["git", "rev-list", "--count", "origin/main..HEAD"], REPO
        )

    def test_non_integer_output(self) -> None:
        """Check non-integer rev-list output yields ``None`` and an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="two\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None, (
            f"expected ahead to be None for non-integer output but was {ahead!r}"
        )
        assert err is not None
        assert (err.operation, err.message) == (
            "has_unpushed_commits",
            "git rev-list --count returned non-integer output: two",
        ), f"expected the exact non-integer error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "rev-list", "--count", "origin/main..HEAD"], REPO
        )

    def test_the_failure_message_is_exact(self) -> None:
        """A failed count names the command and carries Git's stderr."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                128, stderr="fatal: bad revision", stdout="ignored\n"
            )
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_unpushed_commits",
            "git rev-list --count origin/main..HEAD failed: fatal: bad revision",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout="output only\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None
        assert err is not None
        assert err.message == (
            "git rev-list --count origin/main..HEAD failed: output only"
        ), f"expected the stdout fallback but got {err.message!r}"

    def test_whitespace_only_output_is_an_empty_output_error(self) -> None:
        """A blank count is missing output, not a zero count."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout=" \n\t\n")
            ahead, err = git_mod.has_unpushed_commits(REPO, "origin/main")
        assert ahead is None
        assert err is not None
        assert (err.operation, err.message) == (
            "has_unpushed_commits",
            "git rev-list --count returned empty output",
        )


# ---------------------------------------------------------------------------
# compush_check
# ---------------------------------------------------------------------------


class TestChangedFiles:
    """Tests for changed_files()."""

    def test_returns_sorted_union(self) -> None:
        """Three non-overlapping file lists -> sorted union."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="z.py\nb.py\n"),  # git diff
                _completed(0, stdout="c.py\n"),  # git diff --cached
                _completed(0, stdout="a.py\n"),  # git ls-files
            ]
            files, err = git_mod.changed_files(REPO, "abc123")
        assert err is None, f"expected no error but got {err!r}"
        assert files == ["a.py", "b.py", "c.py", "z.py"], (
            f"expected sorted union but got {files!r}"
        )

    def test_deduplicates_across_sources(self) -> None:
        """Same file from two sources -> appears once."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="x.py\n"),
                _completed(0, stdout="x.py\n"),
                _completed(0, stdout=""),
            ]
            files, err = git_mod.changed_files(REPO, "abc123")
        assert err is None, f"expected no error but got {err!r}"
        assert files == ["x.py"], f"expected deduplicated list but got {files!r}"

    def test_returns_empty_on_no_changes(self) -> None:
        """All three sources empty -> empty list."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout=""),
                _completed(0, stdout=""),
                _completed(0, stdout=""),
            ]
            files, err = git_mod.changed_files(REPO, "abc123")
        assert err is None, f"expected no error but got {err!r}"
        assert files == [], f"expected empty list but got {files!r}"

    def test_asserts_git_diff_command(self) -> None:
        """First run() call uses git diff --name-only <base>."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout=""),
                _completed(0, stdout=""),
                _completed(0, stdout=""),
            ]
            git_mod.changed_files(REPO, "abc123")
        assert mock_run.call_args_list[0] == mock.call(
            ["git", "diff", "--name-only", "abc123"], REPO
        )

    def test_asserts_all_three_commands_in_order(self) -> None:
        """Tracked, staged and untracked queries run exactly as documented."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout=""),
                _completed(0, stdout=""),
                _completed(0, stdout=""),
            ]
            git_mod.changed_files(REPO, "abc123")
        assert mock_run.call_args_list == [
            mock.call(["git", "diff", "--name-only", "abc123"], REPO),
            mock.call(["git", "diff", "--cached", "--name-only", "abc123"], REPO),
            mock.call(["git", "ls-files", "--others", "--exclude-standard"], REPO),
        ]

    @pytest.mark.parametrize(
        ("results", "message"),
        [
            (
                [_completed(128, stderr="diff fatal")],
                "git diff --name-only abc123 failed: diff fatal",
            ),
            (
                [_completed(0), _completed(128, stdout="cached output\n")],
                "git diff --cached --name-only abc123 failed: cached output",
            ),
            (
                [_completed(0), _completed(0), _completed(128, stderr="ls fatal")],
                "git ls-files failed: ls fatal",
            ),
        ],
        ids=["diff", "cached-diff", "ls-files"],
    )
    def test_a_failure_names_the_failing_command(
        self, results: list[subprocess.CompletedProcess[str]], message: str
    ) -> None:
        """Each query reports its own argv, and stderr wins over stdout."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = results
            files, err = git_mod.changed_files(REPO, "abc123")
        assert files is None
        assert err is not None
        assert (err.operation, err.message) == ("changed_files", message)

    def test_lines_are_stripped_and_blank_lines_skipped(self) -> None:
        """Whitespace around names is removed and blank lines add nothing."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="  z.py  \n\n b.py\t\n"),
                _completed(0, stdout="\n"),
                _completed(0, stdout=" a.py \n my file.py \n"),
            ]
            files, err = git_mod.changed_files(REPO, "abc123")
        assert err is None
        assert files == ["a.py", "b.py", "my file.py", "z.py"], (
            f"expected stripped, non-blank names but got {files!r}"
        )


class TestDiscoverChangedFiles:
    """Tests for discover_changed_files()."""

    def test_returns_the_union_and_untracked_subset(self) -> None:
        """The untracked query feeds the union and is retained separately."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="z.py\nb.py\n"),
                _completed(0, stdout="c.py\n"),
                _completed(0, stdout="new/z.py\nnew/a.py\n"),
            ]
            discovered, err = git_mod.discover_changed_files(REPO, "abc123")

        assert err is None, f"expected no error but got {err!r}"
        assert discovered is not None
        assert discovered.changed == (
            "b.py",
            "c.py",
            "new/a.py",
            "new/z.py",
            "z.py",
        ), f"expected the sorted union but got {discovered.changed!r}"
        assert discovered.untracked == ("new/a.py", "new/z.py"), (
            f"expected the sorted untracked subset but got {discovered.untracked!r}"
        )

    def test_an_untracked_path_that_also_appears_in_a_diff_is_deduplicated(
        self,
    ) -> None:
        """The union keeps one entry; the untracked subset still names it."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="x.py\n"),
                _completed(0, stdout=""),
                _completed(0, stdout="x.py\n"),
            ]
            discovered, err = git_mod.discover_changed_files(REPO, "abc123")

        assert err is None
        assert discovered is not None
        assert discovered.changed == ("x.py",), (
            f"expected one union entry but got {discovered.changed!r}"
        )
        assert discovered.untracked == ("x.py",), (
            f"expected the untracked subset but got {discovered.untracked!r}"
        )

    def test_a_tracked_diff_failure_returns_no_discovery(self) -> None:
        """A failed tracked diff aborts before the untracked query runs."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad revision")
            discovered, err = git_mod.discover_changed_files(REPO, "missing")

        assert discovered is None
        assert err is not None
        assert "fatal: bad revision" in str(err)
        mock_run.assert_called_once_with(
            ["git", "diff", "--name-only", "missing"], REPO
        )

    def test_an_untracked_query_failure_returns_no_discovery(self) -> None:
        """A failed ls-files query is reported with its own diagnostic."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout=""),
                _completed(0, stdout=""),
                _completed(128, stderr="fatal: index unreadable"),
            ]
            discovered, err = git_mod.discover_changed_files(REPO, "abc123")

        assert discovered is None
        assert err is not None
        assert "git ls-files failed" in str(err)
        assert "fatal: index unreadable" in str(err)

    def test_changed_files_is_a_compatible_union_wrapper(self) -> None:
        """The wrapper returns the same union the discovery observed."""
        discovered = git_mod.ChangedFiles(changed=("a.py", "b.py"), untracked=("b.py",))
        with mock.patch.object(
            git_mod, "discover_changed_files", return_value=(discovered, None)
        ) as discover:
            files, err = git_mod.changed_files(REPO, "abc123")

        discover.assert_called_once_with(REPO, "abc123")
        assert err is None
        assert files == ["a.py", "b.py"], f"expected the union but got {files!r}"


# ---------------------------------------------------------------------------
# merge_base
# ---------------------------------------------------------------------------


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
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                1, stderr="fatal: not a thing", stdout="ignored\n"
            )
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit is None
        assert err is not None
        assert (err.operation, err.message) == (
            "merge_base",
            "git merge-base origin/main HEAD failed: fatal: not a thing",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1, stdout="output only\n")
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit is None
        assert err is not None
        assert err.message == "git merge-base origin/main HEAD failed: output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )

    def test_a_launch_failure_is_reported_exactly(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            commit, err = git_mod.merge_base(REPO, "origin/main")
        assert commit is None
        assert err is not None
        assert (err.operation, err.message) == (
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

    def test_another_status_is_reported_as_the_git_failure(self) -> None:
        """Any other status keeps Git's diagnostic as the failure."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                128, stderr="fatal: bad revision", stdout="ignored\n"
            )
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None
        assert err is not None, "another status must explain itself"
        assert (err.operation, err.message) == (
            "is_ancestor",
            "git merge-base --is-ancestor failed: fatal: bad revision",
        ), f"expected the exact failure message but got {err!r}"

    def test_a_launch_failure_message_is_exact(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            ancestor, err = git_mod.is_ancestor(REPO, "base", "HEAD")
        assert ancestor is None
        assert err is not None
        assert (err.operation, err.message) == (
            "is_ancestor",
            "git merge-base --is-ancestor could not be started: Permission denied",
        ), f"expected the exact launch failure but got {err!r}"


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


class TestEnsureRemoteBranchRef:
    """Tests for ensure_remote_branch_ref().

    The third result reports a fetch that completed, never one that was merely
    requested. ``always_fetch`` asks for a fetch; a request that fails or
    cannot start must not be reported as a refresh of the tracking ref.
    """

    def _with_refs(
        self,
        *,
        present: list[bool],
        fetch_ok: bool,
    ) -> typ.Any:  # noqa: ANN401 - a patched context manager
        """Patch the ref check and the fetch, returning the four answers."""
        answers = iter(present)
        return mock.patch.multiple(
            git_mod,
            ref_exists=mock.Mock(side_effect=lambda *_: (next(answers), None)),
            fetch_remote_branch=mock.Mock(
                return_value=(fetch_ok, None if fetch_ok else _error())
            ),
        )

    def test_a_forced_fetch_that_succeeds_reports_true(self) -> None:
        """A completed fetch sets the third value."""
        with self._with_refs(present=[True], fetch_ok=True):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True)

    def test_a_forced_fetch_that_fails_reports_false(self) -> None:
        """A requested fetch that failed is not reported as completed."""
        with self._with_refs(present=[], fetch_ok=False):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert ok is False
        assert err is not None
        assert fetched is False, (
            "the request was not a completed fetch, so it must not be reported"
        )

    def test_an_already_present_ref_without_a_fetch_reports_false(self) -> None:
        """An on-demand check that finds the ref fetches nothing."""
        with self._with_refs(present=[True], fetch_ok=True):
            ok, _err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )
        assert (ok, fetched) == (True, False)


def _error() -> object:
    """Return the failure a rejected fetch would report."""
    return git_mod.hook_error("fetch_remote_branch", "the fetch failed")


class TestEnsureRemoteBranchRefPlumbing:
    """The ref checks and fetch receive the exact ref and arguments."""

    _REF = "refs/remotes/origin/main"

    def test_an_existing_ref_is_checked_with_the_qualified_name(self) -> None:
        """An on-demand check reads the fully qualified remote-tracking ref."""
        with (
            mock.patch.object(
                git_mod, "ref_exists", return_value=(True, None)
            ) as ref_exists,
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch_branch,
        ):
            result = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )

        assert result == (True, None, False)
        ref_exists.assert_called_once_with(REPO, self._REF)
        fetch_branch.assert_not_called()

    def test_a_missing_ref_fetches_then_checks_the_same_ref(self) -> None:
        """A fetch completes before the tracking ref is checked again."""
        observer = _NoopFetchObserver()
        with (
            mock.patch.object(
                git_mod,
                "ref_exists",
                side_effect=[(False, None), (True, None)],
            ) as ref_exists,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch_branch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False, observer=observer
            )

        assert (ok, err, fetched) == (True, None, True)
        assert ref_exists.call_args_list == [
            mock.call(REPO, self._REF),
            mock.call(REPO, self._REF),
        ], f"both checks must name the same ref, got {ref_exists.call_args_list!r}"
        fetch_branch.assert_called_once_with(REPO, "origin", "main", observer=observer)

    def test_a_fetch_that_fails_does_not_claim_a_refresh(self) -> None:
        """A requested fetch that failed is reported as not completed."""
        failure = _error()
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, None)),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(False, failure)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False
        assert err is failure, "the fetch's own failure must be returned"
        assert fetched is False, "a failed fetch is not a completed refresh"

    def test_a_ref_still_missing_after_fetch_is_an_error(self) -> None:
        """A successful fetch that leaves the ref missing is reported exactly."""
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, None)),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False
        assert fetched is True
        assert err is not None
        assert (err.operation, err.message) == (
            "ensure_remote_branch_ref",
            "origin/main still missing after fetch",
        )

    def test_a_pre_fetch_ref_error_stops_before_fetching(self) -> None:
        """A failed ref check is returned unchanged and starts no fetch."""
        failure = git_mod.hook_error("ref_exists", "fatal: bad ref")
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, failure)),
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch_branch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )

        assert (ok, err, fetched) == (False, failure, False)
        fetch_branch.assert_not_called()

    def test_a_post_fetch_ref_error_keeps_the_fetched_flag(self) -> None:
        """A ref check that failed after a fetch still reports the refresh."""
        failure = git_mod.hook_error("ref_exists", "fatal: bad ref")
        with (
            mock.patch.object(
                git_mod,
                "ref_exists",
                return_value=(False, failure),
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False
        assert err is failure
        assert fetched is True, "the completed fetch must still be reported"


class TestRefExists:
    """Tests for ref_exists()."""

    def test_an_existing_ref_uses_the_exact_command(self) -> None:
        """A resolvable ref is reported with no error."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0)) as run:
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert (ok, err) == (True, None)
        run.assert_called_once_with(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], REPO
        )

    def test_a_missing_ref_is_not_an_error(self) -> None:
        """Status 1 is Git's own negative answer, not a failure."""
        with mock.patch.object(git_mod, "run", return_value=_completed(1)) as run:
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert (ok, err) == (False, None)
        run.assert_called_once_with(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], REPO
        )

    @pytest.mark.parametrize(
        ("result", "message"),
        [
            (
                _completed(128, stderr="fatal: bad ref", stdout="ignored"),
                "fatal: bad ref",
            ),
            (_completed(128, stdout="output only\n"), "output only"),
            (_completed(128), "git show-ref failed"),
        ],
        ids=["stderr-preferred", "stdout-fallback", "default-message"],
    )
    def test_an_error_reports_the_available_output(
        self, result: subprocess.CompletedProcess[str], message: str
    ) -> None:
        """Any status other than 0 or 1 is an undetermined answer."""
        with mock.patch.object(git_mod, "run", return_value=result):
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert ok is False
        assert err is not None
        assert (err.operation, err.message) == ("ref_exists", message)


class TestEnsureBaseRef:
    """Tests for ensure_base_ref() and its two resolution paths."""

    def test_a_remote_base_ref_ensures_the_branch_then_verifies_it(self) -> None:
        """A remote-tracking base ref is fetched-or-found, then verified."""
        observer = _NoopFetchObserver()
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, True),
            ) as ensure_branch,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=True,
                primary_remote="origin",
                observer=observer,
            )

        assert (ok, err, fetched) == (True, None, True)
        ensure_branch.assert_called_once_with(
            REPO, "origin", "main", always_fetch=True, observer=observer
        )
        verify.assert_called_once_with(REPO, "origin/main")

    def test_a_custom_primary_remote_names_the_remote_branch(self) -> None:
        """The configured primary remote supplies both the prefix and fetch."""
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, False),
            ) as ensure_branch,
            mock.patch.object(git_mod, "verify_ref", return_value=(True, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "upstream/main", always_fetch=False, primary_remote="upstream"
            )

        assert (ok, err, fetched) == (True, None, False)
        ensure_branch.assert_called_once_with(
            REPO, "upstream", "main", always_fetch=False, observer=None
        )

    def test_a_remote_fetch_failure_is_returned_unchanged(self) -> None:
        """A failed ensure stops before the ref is verified."""
        failure = git_mod.hook_error("ensure_remote_branch_ref", "fetch failed")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(False, failure, False),
            ),
            mock.patch.object(git_mod, "verify_ref") as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )

        assert (ok, err, fetched) == (False, failure, False)
        verify.assert_not_called()

    def test_a_remote_verify_failure_keeps_the_fetched_flag(self) -> None:
        """A successful ensure still reports a later verification failure."""
        failure = git_mod.hook_error("verify_ref", "Cannot resolve origin/main")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, True),
            ),
            mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )

        assert (ok, err, fetched) == (False, failure, True)

    def test_a_local_ref_is_verified_without_fetching(self) -> None:
        """A ref that is not a remote-tracking ref is only verified."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure_branch,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "main", always_fetch=True, primary_remote="origin"
            )

        assert (ok, err, fetched) == (True, None, False)
        ensure_branch.assert_not_called()
        verify.assert_called_once_with(REPO, "main")

    def test_a_local_ref_failure_uses_the_verify_error(self) -> None:
        """A failed local verification reports its own error."""
        failure = git_mod.hook_error("verify_ref", "Cannot resolve main")
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)

        assert (ok, err, fetched) == (False, failure, False)

    def test_a_local_ref_failure_without_an_error_uses_the_default(self) -> None:
        """A bare negative answer is explained by the operation itself."""
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, None)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)

        assert ok is False
        assert fetched is False
        assert err is not None
        assert (err.operation, err.message) == (
            "ensure_base_ref",
            "Cannot resolve base ref 'main'",
        )


class TestVerifyRef:
    """Tests for verify_ref()."""

    def test_a_resolvable_ref_uses_the_exact_command(self) -> None:
        """A ref that resolves is reported with no error."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0)) as run:
            ok, err = git_mod.verify_ref(REPO, "origin/main")

        assert (ok, err) == (True, None)
        run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--quiet", "origin/main"], REPO
        )

    @pytest.mark.parametrize("returncode", [1, 128], ids=["missing", "error"])
    def test_an_unresolvable_ref_is_reported_exactly(self, returncode: int) -> None:
        """Every non-zero status is the same undetermined answer."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(returncode)
        ) as run:
            ok, err = git_mod.verify_ref(REPO, "origin/main")

        assert ok is False, f"status {returncode} must not resolve the ref"
        assert err is not None
        assert (err.operation, err.message) == (
            "verify_ref",
            "Cannot resolve origin/main",
        )
        run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--quiet", "origin/main"], REPO
        )
