"""The branch-state gates report their outcomes through the decision log.

Every test drives the real gate functions with prepared ports, so the
assertions describe the log's own behaviour rather than a particular adapter.
"""

from __future__ import annotations

import typing as typ
from unittest import mock

from branch_support import gate_ports
from observer_support import RecordingObserver as _RecordingObserver
from pipeline_logging_support import (
    REPO,
    events_of,
    finish_record,
    gate_outcomes,
    no_upstream_source,
    observer_for_log,
)
from quality_support import FakeRepositoryOperations

from post_turn_quality_stop_hook import decision_log as log_mod
from post_turn_quality_stop_hook import observation as observation_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Gate decisions
# ---------------------------------------------------------------------------


class TestGateRecording:
    """The branch-state gates record one outcome each, through the observer."""

    def test_each_gate_is_recorded_with_its_reason(self, tmp_path: Path) -> None:
        """Every gate's outcome and reason reach the finish record."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_unpushed_commits=False, gate_pr_rebase=False),
        )
        with (
            mock.patch.object(
                pipeline_mod,
                "uncommitted_changes_gate",
                return_value=pipeline_mod.BranchStateGateDecision(
                    gate="uncommitted_changes", outcome="pass", reason="clean"
                ),
            ),
            mock.patch.object(
                pipeline_mod,
                "pr_rebase_gate",
                return_value=None,
            ),
        ):
            blocking = pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=FakeRepositoryOperations(),
            )
        log.finish()

        assert blocking is None, f"expected no block but got {blocking!r}"
        finish = finish_record(tmp_path / "state")
        outcomes = gate_outcomes(finish)
        assert outcomes["uncommitted_changes"] == "pass"
        assert outcomes["unpushed_commits"] == "skip"

    def test_gate_stages_are_recorded(self, tmp_path: Path) -> None:
        """Each gate runs in its own stage so a timeout is locatable."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_unpushed_commits=False, gate_pr_rebase=False),
        )
        with (
            mock.patch.object(
                pipeline_mod,
                "uncommitted_changes_gate",
                return_value=pipeline_mod.BranchStateGateDecision(
                    gate="uncommitted_changes", outcome="pass", reason="clean"
                ),
            ),
            mock.patch.object(pipeline_mod, "pr_rebase_gate", return_value=None),
        ):
            pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=FakeRepositoryOperations(),
            )
        log.finish()

        stages = typ.cast("dict[str, int]", finish_record(tmp_path / "state")["stages"])
        assert {
            "gate_uncommitted_changes",
            "gate_unpushed_commits",
            "gate_pr_rebase",
        } <= set(stages)

    def test_a_blocking_gate_marks_the_run(self, tmp_path: Path) -> None:
        """A blocking gate records its block marker with a fixed reason."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        with mock.patch.object(
            pipeline_mod,
            "uncommitted_changes_gate",
            return_value=pipeline_mod.BranchStateGateDecision(
                gate="uncommitted_changes",
                outcome="block",
                payload=state_mod.BlockPayload(template="uncommitted_required.j2"),
                reason="uncommitted changes present",
            ),
        ):
            pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=FakeRepositoryOperations(),
            )
        log.finish()

        finish = finish_record(tmp_path / "state")
        assert finish["decision"] == "block"
        assert finish["block_reason"] == "uncommitted changes present"
        assert gate_outcomes(finish)["uncommitted_changes"] == "block"

    def test_a_git_error_is_not_recorded_as_a_pass(self, tmp_path: Path) -> None:
        """A failed query carries its error so a pass is never assumed."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        error = HookError("has_uncommitted_changes", "git status failed")
        with mock.patch.object(
            pipeline_mod,
            "uncommitted_changes_gate",
            return_value=pipeline_mod.BranchStateGateDecision(
                gate="uncommitted_changes",
                outcome="pass",
                error=error,
                reason="git error",
            ),
        ):
            pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=FakeRepositoryOperations(),
            )
        log.finish()

        gates = typ.cast(
            "list[dict[str, object]]", finish_record(tmp_path / "state")["gates"]
        )
        entry = next(gate for gate in gates if gate["gate"] == "uncommitted_changes")
        assert entry["outcome"] == "pass"
        assert entry["error"] == log_mod.GATE_ERROR_CATEGORY, (
            "a failed query is recorded as a closed category, never as its text"
        )

    def test_a_dirty_port_answer_records_the_block(self, tmp_path: Path) -> None:
        """A dirty answer through the real gate records the block outcome."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_unpushed_commits=False, gate_pr_rebase=False),
        )
        repository = FakeRepositoryOperations(branch="feature", dirty=True)
        with mock.patch.object(pipeline_mod, "pr_rebase_gate", return_value=None):
            blocking = pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=repository,
            )
        log.finish()

        finish = finish_record(tmp_path / "state")
        assert blocking is not None, "a dirty port answer must return a decision"
        assert "Please commit outstanding changes" in blocking.reason, (
            f"expected the gate template in {blocking.reason!r}"
        )
        assert finish["decision"] == "block"
        assert finish["block_reason"] == "uncommitted changes present"
        assert gate_outcomes(finish)["uncommitted_changes"] == "block"
        assert repository.calls == ["current_branch", "has_uncommitted_work"], (
            "the composed path must ask the injected port for both answers,"
            f" but asked {repository.calls!r}"
        )

    def test_a_dirty_read_error_records_the_error_category(
        self, tmp_path: Path
    ) -> None:
        """An unreadable dirty answer passes without claiming a clean tree."""
        log, observer = observer_for_log(tmp_path)
        state = state_mod.HookState()
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_unpushed_commits=False, gate_pr_rebase=False),
        )
        error = HookError("has_uncommitted_work", "git status failed")
        repository = FakeRepositoryOperations(dirty=None, dirty_error=error)
        with mock.patch.object(pipeline_mod, "pr_rebase_gate", return_value=None):
            pipeline_mod.run_branch_state_gates(
                REPO,
                state,
                options,
                no_upstream_source(REPO, state.git_facts, observer),
                observer=observer,
                ports=gate_ports(),
                repository=repository,
            )
        log.finish()

        gates = typ.cast(
            "list[dict[str, object]]", finish_record(tmp_path / "state")["gates"]
        )
        entry = next(gate for gate in gates if gate["gate"] == "uncommitted_changes")
        assert entry["outcome"] == "pass"
        assert entry["error"] == log_mod.GATE_ERROR_CATEGORY, (
            "a failed dirty query is recorded as a closed category, never as a pass"
        )
        assert "has_uncommitted_work" in repository.calls, (
            "the composed path must drive the dirty question through the port"
        )

    def test_a_failed_query_without_a_warning_emits_a_fixed_warning(self) -> None:
        """A gate that could not answer still tells the operator it failed open.

        With logging disabled the decision's error is discarded, so the
        boundary emits a fixed, gate-specific warning instead of continuing
        silently. The Git diagnostic itself never becomes a warning.
        """
        observer = _RecordingObserver()
        decision = state_mod.BranchStateGateDecision(
            gate="uncommitted_changes",
            outcome="pass",
            error=HookError("has_uncommitted_changes", "git diff failed: secret"),
            reason="git error",
        )

        observation_mod.record_gate_decision(observer, decision)

        assert events_of(observer, "warning") == [
            (
                "uncommitted_changes gate could not verify its repository state;"
                " continuing without blocking"
            )
        ], "a failed query must produce the fixed gate warning"

    def test_an_existing_gate_warning_is_preserved(self) -> None:
        """A warning the gate composed is the only one emitted."""
        observer = _RecordingObserver()
        decision = state_mod.BranchStateGateDecision(
            gate="unpushed_commits",
            outcome="pass",
            error=HookError("unpushed", "git rev-list failed"),
            reason="git error",
            warning="unpushed gate could not verify the upstream",
        )

        observation_mod.record_gate_decision(observer, decision)

        assert events_of(observer, "warning") == [
            "unpushed gate could not verify the upstream"
        ]
