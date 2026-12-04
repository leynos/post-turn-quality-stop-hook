"""Exercise commit-history and changed-file queries."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
from pathlib import Path
from unittest import mock

import pytest
from git_assertions import assert_mocked_failure

from post_turn_quality_stop_hook import git as git_mod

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
