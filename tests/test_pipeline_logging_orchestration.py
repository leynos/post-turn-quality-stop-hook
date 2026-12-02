"""The orchestrator records the decision it reached.

These tests drive the real ``run_stop_checks`` boundary with a prepared
observer, so the recorded decision, gates, and command list describe the
orchestrator rather than a particular set of adapters.
"""

from __future__ import annotations

import json
import typing as typ
from unittest import mock

from branch_support import gate_ports
from decision_log_support import _make_log, _settings
from observer_support import no_warnings
from pipeline_logging_support import (
    NO_FACTS_SOURCE,
    REPO,
    finish_record,
    no_upstream_source,
)
from preparation_support import FakePreparation, preparation_factory
from quality_support import FakeRepositoryOperations, repository_factory

from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.recording import InvocationLog

if typ.TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# End-to-end boundary
# ---------------------------------------------------------------------------


class TestRunStopChecksLogging:
    """The composed boundary records a complete run."""

    def test_a_clean_run_records_allow_and_every_reached_gate(
        self, tmp_path: Path
    ) -> None:
        """A run with no changed targets allows and records the gates it saw."""
        log = _make_log(_settings(tmp_path))
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(
                gate_uncommitted_changes=False,
                gate_unpushed_commits=False,
                gate_pr_rebase=False,
            ),
        )
        with (
            mock.patch.object(
                pipeline_mod,
                "prepare_run_stop_checks",
                return_value=state_mod.PreparationReady(state=state, repo=REPO),
            ),
            mock.patch.object(
                pipeline_mod,
                "run_quality_checks_if_needed",
                return_value=None,
            ),
            mock.patch.object(
                pipeline_mod,
                "run_branch_state_gates",
                return_value=None,
            ),
            mock.patch.object(pipeline_mod, "observe_repository_facts"),
        ):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                no_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations()
                ),
                repository_facts_source=NO_FACTS_SOURCE,
                warn=no_warnings,
                invocation=InvocationLog(recorder=log),
            )
        log.finish()

        assert rc == 0
        finish = finish_record(tmp_path / "state")
        assert finish["decision"] == "allow"
        assert finish["exit_code"] == 0
        stages = typ.cast("dict[str, int]", finish["stages"])
        assert {"prepare", "quality_checks", "branch_state_gates"} <= set(stages)

    def test_a_preparation_block_records_its_reason(self, tmp_path: Path) -> None:
        """A preparation failure records the fixed reason, not its message."""
        log = _make_log(_settings(tmp_path))
        error = HookError("ensure_base_ref", "git fetch origin failed: secret path")
        state = state_mod.HookState()
        blocking = state_mod.BlockingDecision(reason=str(error))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        with (
            mock.patch.object(
                pipeline_mod,
                "prepare_run_stop_checks",
                return_value=state_mod.PreparationBlock(
                    state=state, error=error, blocking=blocking
                ),
            ),
            mock.patch.object(
                pipeline_mod.output, "emit_blocking_decision", return_value=0
            ),
            mock.patch.object(pipeline_mod, "observe_repository_facts"),
        ):
            pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                no_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations()
                ),
                repository_facts_source=NO_FACTS_SOURCE,
                warn=no_warnings,
                invocation=InvocationLog(recorder=log),
            )
        log.finish()

        finish = finish_record(tmp_path / "state")
        assert finish["decision"] == "block"
        assert finish["block_reason"] is not None
        assert "secret path" not in json.dumps(finish), (
            "a user-facing message must never reach the durable record"
        )


class TestSingleEmission:
    """Competing stage blocks produce exactly one adapter call."""

    @staticmethod
    def _run(
        preparation: object,
        quality: object,
        branch: object,
    ) -> tuple[int, mock.Mock, mock.Mock, mock.Mock]:
        """Run the orchestrator with prepared stage outcomes."""
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        with (
            mock.patch.object(
                pipeline_mod,
                "prepare_run_stop_checks",
                return_value=preparation,
            ),
            mock.patch.object(
                pipeline_mod, "run_quality_checks_if_needed", return_value=quality
            ) as quality_gate,
            mock.patch.object(
                pipeline_mod, "run_branch_state_gates", return_value=branch
            ) as branch_gate,
            mock.patch.object(
                pipeline_mod.output, "emit_blocking_decision", return_value=0
            ) as emit,
            mock.patch.object(pipeline_mod, "observe_repository_facts"),
        ):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                no_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations()
                ),
                repository_facts_source=NO_FACTS_SOURCE,
                warn=no_warnings,
            )
        return rc, emit, quality_gate, branch_gate

    def test_competing_quality_and_branch_blocks_emit_once(self) -> None:
        """A quality block wins over a branch block and is emitted once."""
        quality = state_mod.BlockingDecision(reason="quality failed")
        branch = state_mod.BlockingDecision(reason="branch failed")
        preparation = state_mod.PreparationReady(state=state_mod.HookState(), repo=REPO)

        rc, emit, quality_gate, branch_gate = self._run(preparation, quality, branch)

        assert rc == 0, f"expected return 0 but got {rc!r}"
        emit.assert_called_once_with(quality)
        quality_gate.assert_called_once()
        branch_gate.assert_not_called()

    def test_preparation_block_precedes_quality_and_branch(self) -> None:
        """A preparation block wins over later stages and is emitted once."""
        blocking = state_mod.BlockingDecision(reason="preparation failed")
        preparation = state_mod.PreparationBlock(
            state=state_mod.HookState(),
            error=HookError("prepare", "failed"),
            blocking=blocking,
        )
        quality = state_mod.BlockingDecision(reason="quality failed")
        branch = state_mod.BlockingDecision(reason="branch failed")

        rc, emit, quality_gate, branch_gate = self._run(preparation, quality, branch)

        assert rc == 0, f"expected return 0 but got {rc!r}"
        emit.assert_called_once_with(blocking)
        quality_gate.assert_not_called()
        branch_gate.assert_not_called()
