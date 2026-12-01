"""Exercise disk-exhaustion decisions through the stop-hook pipeline."""

from __future__ import annotations

import json
import typing as typ
from unittest import mock

import pytest
from branch_support import gate_ports
from decision_log_support import _make_log, _settings
from observer_support import no_warnings
from pipeline_logging_support import decision_records
from preparation_support import FakePreparation, preparation_factory
from quality_support import (
    REPO,
    FakeRepositoryOperations,
    UnusedRepositoryFacts,
    enumerated,
    repository_factory,
)
from quality_support import (
    _unused_upstream_source as quality_unused_upstream_source,
)
from quality_support import command as _command
from quality_support import (
    run_stop_checks_with_quality as _run_stop_checks_with_quality,
)

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.recording import InvocationLog

if typ.TYPE_CHECKING:
    from pathlib import Path


# The shared stub returns a real adapter, because the port is only consulted
# when a gate reaches it; these paths must stop before that.
_unused_upstream_source = quality_unused_upstream_source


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
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )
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

    def test_the_disk_exhaustion_skip_is_recorded_once(self, tmp_path: Path) -> None:
        """The whole pipeline writes one ``quality_gate_skip`` for one stop.

        The quality stage records the skip, and the stop translation must not
        record it again: two events for one decision would double every count
        an operator filters on.
        """
        log = _make_log(_settings(tmp_path))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        exhausted = _command(
            kind="code", exit_code=1, cmd="make lint", disk_exhausted=True
        )
        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=driver_mod.BuildDriver("make", "make", "Makefile"),
            ),
            mock.patch.object(
                pipeline_mod, "get_build_targets", return_value=enumerated({"lint"})
            ),
            mock.patch.object(
                pipeline_mod, "run_build_targets", return_value=exhausted
            ),
            mock.patch.object(pipeline_mod, "observe_repository_facts"),
        ):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=("src/app.py",))
                ),
                warn=no_warnings,
                invocation=InvocationLog(recorder=log),
            )
        log.finish()

        events = [
            record["event"]
            for record in decision_records(tmp_path / "state")
            if record["record_type"] == "progress" and "event" in record
        ]
        skips = [event for event in events if event == "quality_gate_skip"]
        assert rc == 0
        assert len(skips) == 1, f"expected one quality skip, got {events!r}"

    def test_a_marker_beside_an_ordinary_failure_in_one_invocation_is_indeterminate(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A single invocation cannot attribute a marker to one of its failures.

        A target invocation includes its prerequisites' output, and text alone
        cannot prove which line caused the non-zero exit. The documented rule
        is therefore indeterminate, with a notice naming the affected group.
        A later turn may re-run it after space is freed, but that is not
        guaranteed.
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
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )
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
