"""Exercise commit-history and changed-file queries."""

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


# ---------------------------------------------------------------------------
# has_unpushed_commits
# ---------------------------------------------------------------------------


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
        assert_mocked_failure(
            lambda: git_mod.has_unpushed_commits(REPO, "origin/main"),
            _completed(128, stderr="fatal: bad revision", stdout="ignored\n"),
            "has_unpushed_commits",
            "git rev-list --count origin/main..HEAD failed: fatal: bad revision",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        assert_mocked_failure(
            lambda: git_mod.has_unpushed_commits(REPO, "origin/main"),
            _completed(128, stdout="output only\n"),
            "has_unpushed_commits",
            "git rev-list --count origin/main..HEAD failed: output only",
        )

    def test_whitespace_only_output_is_an_empty_output_error(self) -> None:
        """A blank count is missing output, not a zero count."""
        assert_mocked_failure(
            lambda: git_mod.has_unpushed_commits(REPO, "origin/main"),
            _completed(0, stdout=" \n\t\n"),
            "has_unpushed_commits",
            "git rev-list --count returned empty output",
        )


# ---------------------------------------------------------------------------
# changed_files
# ---------------------------------------------------------------------------


class TestChangedFiles:
    """Tests for changed_files()."""

    def test_returns_sorted_union(self) -> None:
        """Overlapping sources with repeats -> each name once, sorted."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.side_effect = [
                _completed(0, stdout="z.py\nb.py\nb.py\n"),  # git diff
                _completed(0, stdout="c.py\nb.py\n"),  # git diff --cached
                _completed(0, stdout="a.py\nc.py\n"),  # git ls-files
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
        assert_mocked_failure(
            lambda: git_mod.changed_files(REPO, "abc123"),
            results,
            "changed_files",
            message,
        )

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
        assert discovered is not None, "the discovery must return a result"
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

        assert err is None, "deduplication must not report an error"
        assert discovered is not None, "the discovery must return a result"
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

        assert discovered is None, "a failed diff must return no discovery"
        assert err is not None, "a failed diff must explain itself"
        assert "fatal: bad revision" in str(err), (
            "the failure must carry Git's diagnostic"
        )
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

        assert discovered is None, "a failed ls-files must return no discovery"
        assert err is not None, "a failed ls-files must explain itself"
        assert "git ls-files failed" in str(err), (
            "the failure must name the ls-files query"
        )
        assert "fatal: index unreadable" in str(err), (
            "the failure must carry Git's diagnostic"
        )

    def test_changed_files_is_a_compatible_union_wrapper(self) -> None:
        """The wrapper returns the same union the discovery observed."""
        discovered = git_mod.ChangedFiles(changed=("a.py", "b.py"), untracked=("b.py",))
        with mock.patch.object(
            git_mod, "discover_changed_files", return_value=(discovered, None)
        ) as discover:
            files, err = git_mod.changed_files(REPO, "abc123")

        discover.assert_called_once_with(REPO, "abc123")
        assert err is None, "the wrapper must not invent an error"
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


# ---------------------------------------------------------------------------
# is_ancestor
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# launch failures
# ---------------------------------------------------------------------------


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
        assert (ok, err, fetched) == (True, None, True), (
            "a completed forced fetch must report success"
        )

    def test_a_forced_fetch_that_fails_reports_false(self) -> None:
        """A requested fetch that failed is not reported as completed."""
        with self._with_refs(present=[], fetch_ok=False):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert ok is False, "a failed forced fetch must report failure"
        assert err is not None, "a failed forced fetch must explain itself"
        assert fetched is False, (
            "the request was not a completed fetch, so it must not be reported"
        )

    def test_an_already_present_ref_without_a_fetch_reports_false(self) -> None:
        """An on-demand check that finds the ref fetches nothing."""
        with self._with_refs(present=[True], fetch_ok=True):
            ok, _err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )
        assert (ok, fetched) == (True, False), (
            "an existing ref must not report a completed fetch"
        )

    def test_a_missing_ref_is_fetched_on_demand(self) -> None:
        """Without ``always_fetch`` a missing ref triggers exactly one fetch."""
        ref = "refs/remotes/upstream/feature/x"
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (True, None)]
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, True), (
            "an on-demand fetch must report completion"
        )
        assert ref_check.call_args_list == [
            mock.call(REPO, ref),
            mock.call(REPO, ref),
        ], "the ref must be checked before and after the fetch"
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_always_fetch_skips_the_pre_fetch_check(self) -> None:
        """A forced fetch runs even though the tracking ref already exists."""
        ref = "refs/remotes/upstream/feature/x"
        with (
            mock.patch.object(
                git_mod, "ref_exists", return_value=(True, None)
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True), (
            "a forced fetch must report completion"
        )
        ref_check.assert_called_once_with(REPO, ref)
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_a_ref_check_error_stops_before_fetching(self) -> None:
        """A failed pre-fetch check is returned without attempting a fetch."""
        failure = HookError("ref_exists", "git show-ref failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, failure)]
            ) as ref_check,
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, False), (
            "a failed ref check must stop before fetching"
        )
        assert err is failure, "the original check failure must be returned"
        ref_check.assert_called_once_with(REPO, "refs/remotes/upstream/feature/x")
        fetch.assert_not_called()

    def test_a_failed_on_demand_fetch_reports_no_completed_fetch(self) -> None:
        """A fetch that fails after the check must not claim a refresh."""
        failure = HookError("fetch_remote_branch", "the fetch failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None)]
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(False, failure)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, False), (
            "a failed on-demand fetch must not claim completion"
        )
        assert err is failure, "the original fetch failure must be returned"
        ref_check.assert_called_once_with(REPO, "refs/remotes/upstream/feature/x")
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_a_ref_still_missing_after_a_fetch_is_reported(self) -> None:
        """A successful fetch that did not create the ref is a failure."""
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (False, None)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert ok is False, "a still-missing ref must report failure"
        assert err is not None, "a still-missing ref must explain itself"
        assert err.operation == "ensure_remote_branch_ref", (
            "the failure must name the ensure helper"
        )
        assert str(err) == "upstream/feature/x still missing after fetch", (
            "the failure must say the ref is still missing"
        )
        assert fetched is True, "the completed fetch must still be reported"

    def test_a_post_fetch_check_error_keeps_the_fetched_flag(self) -> None:
        """A failed check after a successful fetch reports the fetch."""
        failure = HookError("ref_exists", "git show-ref failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (False, failure)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "a post-fetch check failure must keep the completed-fetch flag"
        )
        assert err is failure, "the original check failure must be returned"

    def test_the_observer_is_forwarded_to_the_fetch(self) -> None:
        """The observer reaches the fetch instead of being dropped."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (True, None)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False, observer=observer
            )
        assert (ok, err, fetched) == (True, None, True), (
            "an observed fetch must report completion"
        )
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=observer)

    def test_the_check_fetch_check_order_is_pinned(self) -> None:
        """An on-demand ensure checks, fetches, then checks again."""
        events: list[str] = []
        answers = iter([(False, None), (True, None)])

        def check(*_args: object) -> tuple[bool, HookError | None]:
            """Record one ref check and return the next scripted answer."""
            events.append("check")
            return next(answers)

        def fetch(*_args: object, **_kwargs: object) -> tuple[bool, HookError | None]:
            """Record the fetch and report success."""
            events.append("fetch")
            return True, None

        with (
            mock.patch.object(git_mod, "ref_exists", side_effect=check),
            mock.patch.object(git_mod, "fetch_remote_branch", side_effect=fetch),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, True), (
            "the ordered on-demand fetch must report completion"
        )
        assert events == ["check", "fetch", "check"], (
            "the helper must check, fetch, then check again"
        )


class TestEnsureBaseRef:
    """Tests for ensure_base_ref()'s prefix split and delegation."""

    def test_the_default_primary_remote_ensures_then_verifies(self) -> None:
        """``origin/main`` is ensured through origin and then verified."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True), (
            "the primary-remote path must report the fetched state"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "main", always_fetch=True, observer=None
        )
        verify.assert_called_once_with(REPO, "origin/main")

    def test_a_custom_remote_and_slashed_branch_are_split_once(self) -> None:
        """``upstream/feature/x`` removes exactly the custom remote prefix."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "upstream/feature/x",
                always_fetch=False,
                primary_remote="upstream",
                observer=observer,
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the custom remote and slashed branch must resolve"
        )
        ensure.assert_called_once_with(
            REPO,
            "upstream",
            "feature/x",
            always_fetch=False,
            observer=observer,
        )
        verify.assert_called_once_with(REPO, "upstream/feature/x")

    def test_a_repeated_prefix_is_removed_only_once(self) -> None:
        """``origin/origin/main`` delegates the branch ``origin/main``."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/origin/main", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the repeated prefix must be removed only once"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "origin/main", always_fetch=False, observer=None
        )
        verify.assert_called_once_with(REPO, "origin/origin/main")

    def test_a_failed_ensure_is_returned_before_verification(self) -> None:
        """An ensure failure ends the helper without a second check."""
        failure = HookError("fetch_remote_branch", "the fetch failed")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(False, failure, True),
            ),
            mock.patch.object(git_mod, "verify_ref") as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "an ensure failure must return before verification"
        )
        assert err is failure, "the original ensure failure must be returned"
        verify.assert_not_called()

    def test_a_failed_verification_keeps_the_fetched_flag(self) -> None:
        """A fetch can complete even when the base still cannot resolve."""
        failure = HookError("verify_ref", "Cannot resolve origin/main")
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ),
            mock.patch.object(
                git_mod, "verify_ref", return_value=(False, failure)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "a failed verification must keep the fetched flag"
        )
        assert err is failure, "the original verification failure must be returned"
        verify.assert_called_once_with(REPO, "origin/main")

    @pytest.mark.parametrize(
        "base_ref",
        ["origin", "originx/main", "refs/remotes/origin/main", "main"],
        ids=["remote-name-only", "near-prefix", "fully-qualified", "local"],
    )
    def test_a_base_that_is_not_the_remote_prefix_is_verified_directly(
        self, base_ref: str
    ) -> None:
        """Only ``<primary-remote>/`` selects the fetch path, even when forced."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, base_ref, always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, False), (
            "a near-prefix base must verify without fetching"
        )
        verify.assert_called_once_with(REPO, base_ref)
        ensure.assert_not_called()

    def test_a_base_for_another_remote_is_verified_directly(self) -> None:
        """A base naming a different remote bypasses the primary-remote path."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=True,
                primary_remote="upstream",
            )
        assert (ok, err, fetched) == (True, None, False), (
            "a base for another remote must verify without fetching"
        )
        verify.assert_called_once_with(REPO, "origin/main")
        ensure.assert_not_called()

    def test_a_direct_verification_failure_is_returned(self) -> None:
        """A local base reports the verification error unchanged."""
        failure = HookError("verify_ref", "Cannot resolve main")
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)
        assert (ok, err, fetched) == (False, failure, False), (
            "a direct verification failure must not fetch"
        )
        assert err is failure, "the original verification failure must be returned"

    def test_a_silent_direct_verification_failure_gets_the_base_fallback(
        self,
    ) -> None:
        """A checker that reports no error still names the unresolved base."""
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, None)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)
        assert ok is False, "an unresolved base must report failure"
        assert err is not None, "an unresolved base must explain itself"
        assert err.operation == "ensure_base_ref", (
            "the fallback must name ensure_base_ref"
        )
        assert str(err) == "Cannot resolve base ref 'main'", (
            "the fallback must name the unresolved base"
        )
        assert fetched is False, "the direct path must not report a fetch"

    def test_a_silent_primary_verification_failure_adds_no_fallback(self) -> None:
        """The remote-prefix path returns verify_ref's silent failure as-is."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ),
            mock.patch.object(git_mod, "verify_ref", return_value=(False, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, None, True), (
            "a silent primary verification failure must add no fallback"
        )

    def test_the_ensure_verify_order_is_pinned(self) -> None:
        """The remote-prefix path ensures the branch before verifying it."""
        events: list[str] = []

        def ensure(
            *_args: object, **_kwargs: object
        ) -> tuple[bool, HookError | None, bool]:
            """Record the ensure call and report success."""
            events.append("ensure")
            return True, None, False

        def verify(*_args: object) -> tuple[bool, HookError | None]:
            """Record the verification call and report success."""
            events.append("verify")
            return True, None

        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref", side_effect=ensure),
            mock.patch.object(git_mod, "verify_ref", side_effect=verify),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the ordered ensure path must succeed"
        )
        assert events == ["ensure", "verify"], (
            "the helper must ensure before it verifies"
        )

    def test_the_observer_is_forwarded_to_the_ensure(self) -> None:
        """The observer reaches the remote-branch helper unchanged."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(git_mod, "verify_ref", return_value=(True, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=False,
                observer=observer,
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the forwarded observer must not change the result"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "main", always_fetch=False, observer=observer
        )


class _Observer:
    """Fetch observer that reports no progress token."""

    def fetch_started(self) -> None:
        """Report a fetch start without a token."""
        return

    def fetch_finished(self, token: None, exit_code: int) -> None:
        """Accept a fetch finish callback without recording it."""
        del token, exit_code


def _error() -> object:
    """Return the failure a rejected fetch would report."""
    return git_mod.hook_error("fetch_remote_branch", "the fetch failed")
