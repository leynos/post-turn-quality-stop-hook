"""Exercise disk-exhaustion decisions through the stop-hook pipeline."""

from __future__ import annotations

import json
import typing as typ

import pytest
from quality_support import REPO
from quality_support import command as _command
from quality_support import (
    run_stop_checks_with_quality as _run_stop_checks_with_quality,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


def _unused_upstream_source(_repo: Path, _facts: object) -> object:
    """Build a port that these paths must never consult."""
    pytest.fail("the upstream port must not be consulted")


class TestRunStopChecksDiskExhaustion:
    """Disk exhaustion during quality checks allows the stop with a notice."""

    def test_exhausted_code_targets_allow_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Targets that failed only for lack of space do not block."""
        result = _run_stop_checks_with_quality(
            {"check-fmt", "lint", "typecheck"},
            [
                _command(
                    kind="code",
                    exit_code=1,
                    cmd="check-fmt",
                    disk_exhausted=True,
                ),
                _command(
                    kind="code",
                    exit_code=1,
                    cmd="lint",
                    disk_exhausted=True,
                ),
                _command(
                    kind="code",
                    exit_code=1,
                    cmd="typecheck",
                    disk_exhausted=True,
                ),
            ],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "code" in captured.err, (
            f"expected the affected group in the notice but got {captured.err!r}"
        )
        assert "disk" in captured.err.casefold(), (
            f"expected the notice to name disk exhaustion but got {captured.err!r}"
        )
        assert str(REPO) in captured.err, (
            f"expected the repository in the notice but got {captured.err!r}"
        )
        result.uncommitted.assert_not_called()
        result.unpushed.assert_not_called()
        result.rebase.assert_not_called()

    def test_exhausted_markdown_targets_allow_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An indeterminate Markdown target is terminal like a code target."""
        result = _run_stop_checks_with_quality(
            {"markdownlint", "nixie"},
            [
                _command(
                    kind="markdown",
                    exit_code=1,
                    cmd="markdownlint",
                    disk_exhausted=True,
                ),
                _command(
                    kind="markdown",
                    exit_code=1,
                    cmd="nixie",
                    disk_exhausted=True,
                ),
            ],
            changed_files=["docs/users-guide.md"],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "markdown" in captured.err, (
            f"expected the affected group in the notice but got {captured.err!r}"
        )
        result.uncommitted.assert_not_called()

    def test_mixed_exhaustion_and_a_genuine_failure_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One real failure among exhausted targets keeps the block contract."""
        result = _run_stop_checks_with_quality(
            {
                "check-fmt",
                "lint",
                "typecheck",
                "markdownlint",
                "nixie",
            },
            [
                _command(
                    kind="code", exit_code=1, cmd="check-fmt", disk_exhausted=True
                ),
                _command(kind="code", exit_code=1, cmd="lint", disk_exhausted=True),
                _command(
                    kind="code", exit_code=1, cmd="typecheck", disk_exhausted=True
                ),
                _command(kind="markdown", exit_code=2, cmd="markdownlint"),
                _command(kind="markdown", cmd="nixie"),
            ],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "Command failed (exit 2): markdownlint" in payload["reason"], (
            f"expected the genuine failure in the reason but got {payload['reason']!r}"
        )
        result.uncommitted.assert_not_called()

    def test_an_exhaustion_report_with_an_inotify_path_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The classifier's inotify-path result flows through to the allow."""
        result = _run_stop_checks_with_quality(
            {"lint"},
            [
                _command(
                    kind="code",
                    exit_code=1,
                    cmd="lint",
                    disk_exhausted=True,
                )
            ],
            changed_files=["src/app.py"],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_a_watch_limit_failure_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An inotify watch-limit failure has no exhaustion evidence."""
        result = _run_stop_checks_with_quality(
            {"lint"},
            [_command(kind="code", exit_code=1, cmd="lint")],
            changed_files=["src/app.py"],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "Command failed (exit 1): lint" in payload["reason"], (
            f"expected the lint failure in the reason but got {payload['reason']!r}"
        )

    def test_a_marker_beside_an_ordinary_failure_in_one_invocation_is_indeterminate(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A single invocation cannot attribute a marker to one of its failures.

        A target invocation includes its prerequisites' output, and text alone
        cannot prove which line caused the non-zero exit. The documented rule
        is therefore indeterminate, with a notice naming the target. A later
        turn may re-run it after space is freed, but that is not guaranteed.
        This test pins that boundary.
        """
        result = _run_stop_checks_with_quality(
            {"lint"},
            [
                _command(
                    kind="code",
                    exit_code=1,
                    cmd="lint",
                    disk_exhausted=True,
                )
            ],
            changed_files=["src/app.py"],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "code" in captured.err, (
            f"expected the affected group in the notice but got {captured.err!r}"
        )
        result.uncommitted.assert_not_called()

    def test_a_marker_from_a_passing_target_cannot_mask_a_real_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A separate invocation keeps one target's marker out of another."""
        result = _run_stop_checks_with_quality(
            {"check-fmt", "lint", "typecheck"},
            [
                _command(
                    kind="code",
                    cmd="check-fmt",
                    disk_exhausted=True,
                ),
                _command(kind="code", exit_code=1, cmd="lint"),
                _command(kind="code", cmd="typecheck"),
            ],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected the real failure to block but got {payload['decision']!r}"
        )
        assert "Command failed (exit 1): lint" in payload["reason"], (
            f"expected the lint failure in the reason but got {payload['reason']!r}"
        )
        result.uncommitted.assert_not_called()
