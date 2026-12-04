"""Exercise repository and configuration queries used by the gates."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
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

    def test_empty_success_returns_an_empty_list(self) -> None:
        """A repository with no remotes has an empty list, not an error."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, stdout="\n")
        ) as mock_run:
            names, err = git_mod.remote_names(REPO)
        assert (names, err) == ([], None)
        mock_run.assert_called_once_with(["git", "remote"], REPO)


@pytest.mark.parametrize(
    ("call", "operation", "result", "message"),
    [
        (
            lambda: git_mod.repo_root(REPO),
            "repo_root",
            _completed(128, stderr="fatal: not a repo", stdout="ignored"),
            "fatal: not a repo",
        ),
        (
            lambda: git_mod.repo_root(REPO),
            "repo_root",
            _completed(128, stdout="output only\n"),
            "output only",
        ),
        (
            lambda: git_mod.repo_root(REPO),
            "repo_root",
            _completed(128),
            "not a git repository",
        ),
        (
            lambda: git_mod.remote_names(REPO),
            "remote_names",
            _completed(128, stderr="fatal: no remotes", stdout="ignored"),
            "git remote failed: fatal: no remotes",
        ),
        (
            lambda: git_mod.remote_names(REPO),
            "remote_names",
            _completed(128, stdout="output only\n"),
            "git remote failed: output only",
        ),
        (
            lambda: git_mod.remote_names(REPO),
            "remote_names",
            _completed(128),
            "git remote failed: ",
        ),
    ],
    ids=[
        "repo-root-stderr-preferred",
        "repo-root-stdout-fallback",
        "repo-root-default-message",
        "remote-names-stderr-preferred",
        "remote-names-stdout-fallback",
        "remote-names-no-output",
    ],
)
def test_a_command_failure_reports_the_available_output(
    call: typ.Callable[[], tuple[object, object]],
    operation: str,
    result: subprocess.CompletedProcess[str],
    message: str,
) -> None:
    """Git's stderr, then stdout, then a default explain the failure."""
    assert_mocked_failure(call, result, operation, message)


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
