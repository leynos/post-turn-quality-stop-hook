"""Exercise cleanup of the temporary ref used to hold a fetched head."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
from pathlib import Path
from unittest import mock

from post_turn_quality_stop_hook import upstream as upstream_mod


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


REPO = Path("/fake/repo")


class TestTempRefCleanup:
    """The private fetch ref is deleted best effort, and failures are logged."""

    def test_delete_temp_ref_failure_is_reported_with_the_ref_name(self) -> None:
        """A rejected deletion is reported for cleanup and keeps the result."""
        warnings: list[str] = []
        temp_ref = f"{upstream_mod._TEMP_FETCH_REF_PREFIX}/deadbeef"

        def runner(
            cmd: list[str], _repo: Path, *, timeout: float | None = None
        ) -> subprocess.CompletedProcess[str]:
            """Answer the fetch and rev-parse, and reject the deletion."""
            del timeout
            if cmd[1:2] == ["fetch"]:
                return _completed(0)
            if cmd[1:2] == ["rev-parse"]:
                return _completed(0, stdout="abc123\n")
            return _completed(1, stderr="fatal: reference transaction rejected")

        head, err = upstream_mod.fetch_upstream_head(
            REPO,
            "origin",
            "feature",
            options=upstream_mod.FetchOptions(
                runner=runner,
                temp_ref_factory=lambda: temp_ref,
                on_warning=warnings.append,
            ),
        )

        assert (head, err) == ("abc123", None), (
            "a failed cleanup must not invalidate a successful comparison"
        )
        assert any(
            temp_ref in message and "status 1" in message for message in warnings
        ), "a failed deletion must name the leftover ref and its fixed reason"
        assert not any("reference transaction rejected" in m for m in warnings), (
            "Git's own diagnostics must stay out of the operator warning"
        )

    def test_delete_temp_ref_keeps_git_stderr_out_of_the_warning(self) -> None:
        """Git's own cleanup diagnostics never reach the operator channel.

        The deletion runs the repository's ``reference-transaction`` hook,
        which can print anything. The warning therefore names the leftover ref
        and a fixed reason, and redaction is never relied on to make arbitrary
        hook output safe.
        """
        warnings: list[str] = []
        temp_ref = f"{upstream_mod._TEMP_FETCH_REF_PREFIX}/deadbeef"
        malformed = "https://user:pa/ss@example.invalid/repo.git"
        with mock.patch.object(
            upstream_mod,
            "run",
            return_value=_completed(1, stderr=f"fatal: hook saw {malformed}"),
        ):
            upstream_mod._delete_temp_ref(REPO, temp_ref, on_warning=warnings.append)

        messages = warnings
        assert any(temp_ref in message for message in messages), (
            f"a failed deletion must name the leftover ref, got {messages!r}"
        )
        assert any("status 1" in message for message in messages), (
            f"the fixed reason must name the exit status, got {messages!r}"
        )
        assert not any("pa/ss" in message for message in messages), (
            "a credential fragment must not reach the warning"
        )
        assert not any(malformed in message for message in messages), (
            "the unsafe URL must not reach the warning"
        )
        assert not any("hook saw" in message for message in messages), (
            "Git's stderr text must not reach the warning at all"
        )

    def test_a_cleanup_that_cannot_start_names_the_ref_only(self) -> None:
        """A launch failure reports the ref and a fixed reason, not the error.

        ``OSError`` text can carry the repository path or the executable's
        own path, and this warning is operator-facing.
        """
        messages: list[str] = []
        temp_ref = f"{upstream_mod._TEMP_FETCH_REF_PREFIX}/deadbeef"
        failure = PermissionError(13, "denied", "/home/someone/private/repo")

        with mock.patch.object(upstream_mod, "run", side_effect=failure):
            upstream_mod._delete_temp_ref(REPO, temp_ref, on_warning=messages.append)

        assert len(messages) == 1, f"expected one warning but got {messages!r}"
        assert temp_ref in messages[0], "the leftover ref must be named"
        assert "/home/someone/private/repo" not in messages[0], (
            f"the exception's path must not reach the warning, got {messages[0]!r}"
        )
        assert "could not start" in messages[0], "the warning must give a fixed reason"

    def test_delete_temp_ref_bounds_the_cleanup_command(self) -> None:
        """The ref deletion is bounded so a stalled hook cannot hang the gate."""
        temp_ref = f"{upstream_mod._TEMP_FETCH_REF_PREFIX}/deadbeef"
        with mock.patch.object(
            upstream_mod, "run", return_value=_completed(124, stderr="timed out")
        ) as mock_run:
            upstream_mod._delete_temp_ref(
                REPO, temp_ref, on_warning=lambda _message: None
            )
        mock_run.assert_called_once_with(
            ["git", "update-ref", "-d", temp_ref],
            REPO,
            timeout=upstream_mod._REF_CLEANUP_TIMEOUT_SECONDS,
        )
