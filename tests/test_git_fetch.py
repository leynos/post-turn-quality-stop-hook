"""Exercise fetch plumbing and its observer notifications."""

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
