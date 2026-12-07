"""Branch-gate precedence, argument threading and result propagation."""

from __future__ import annotations

import dataclasses
import typing as typ
from unittest import mock

from branch_support import gate_ports
from observer_support import RecordingObserver
from pipeline_test_support import preparation_facts
from quality_support import REPO, FakeRepositoryOperations

from post_turn_quality_stop_hook import branch_state_port as branch_state_mod
from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream_port as upstream_port_mod


def _gate_decision(
    gate: str,
    outcome: typ.Literal["pass", "skip", "block"],
    *,
    payload: state_mod.BlockPayload | None = None,
    reason: str | None = None,
) -> state_mod.BranchStateGateDecision:
    """Build one branch-gate decision for the orchestration tests."""
    return state_mod.BranchStateGateDecision(
        gate=gate, outcome=outcome, payload=payload, reason=reason
    )


_BRANCH_STATE = state_mod.HookState(
    base_ref="origin/main",
    base_commit="abc1234",
    changed_files=("src/app.py",),
    untracked_files=("new.py",),
    git_facts=preparation_facts(),
    fetched=True,
)

_BRANCH_OPTIONS = state_mod.StopCheckOptions(always_fetch=True, max_out=4321)


@dataclasses.dataclass(slots=True)
class _GateContext:
    """The prepared collaborators one branch-gate run received."""

    repository: FakeRepositoryOperations
    ports: branch_state_mod.BranchGatePorts
    upstream_source: mock.Mock


@dataclasses.dataclass(slots=True)
class _GateRun:
    """The prepared decisions one branch-gate invocation should consume."""

    uncommitted: state_mod.BranchStateGateDecision
    refresh: state_mod.BranchStateGateDecision | upstream_port_mod.UpstreamComparison
    unpushed: state_mod.BranchStateGateDecision
    rebase: state_mod.BlockingDecision | None = None
    untracked: tuple[str, ...] | None = ("new.py",)


class TestRunBranchStateGates:
    """Gate precedence, argument threading and result propagation are exact."""

    @staticmethod
    def _run(
        case: _GateRun,
    ) -> tuple[
        state_mod.BlockingDecision | None,
        RecordingObserver,
        mock.Mock,
        mock.Mock,
        mock.Mock,
        mock.Mock,
        _GateContext,
    ]:
        """Run the gates with the prepared decisions and record the calls."""
        observer = RecordingObserver()
        repository = FakeRepositoryOperations()
        ports = gate_ports()
        upstream_source = mock.Mock(name="upstream_source")
        with (
            mock.patch.object(
                pipeline_mod,
                "uncommitted_changes_gate",
                return_value=case.uncommitted,
            ) as uncommitted_gate,
            mock.patch.object(
                pipeline_mod,
                "refresh_upstream_head",
                return_value=case.refresh,
            ) as refresh_gate,
            mock.patch.object(
                pipeline_mod,
                "unpushed_commits_gate",
                return_value=case.unpushed,
            ) as unpushed_gate,
            mock.patch.object(
                pipeline_mod,
                "pr_rebase_gate",
                return_value=case.rebase,
            ) as rebase_gate,
        ):
            result = pipeline_mod.run_branch_state_gates(
                REPO,
                _BRANCH_STATE,
                _BRANCH_OPTIONS,
                upstream_source,
                observer=observer,
                ports=ports,
                repository=repository,
                untracked=case.untracked,
            )
        return (
            result,
            observer,
            uncommitted_gate,
            refresh_gate,
            unpushed_gate,
            rebase_gate,
            _GateContext(
                repository=repository,
                ports=ports,
                upstream_source=upstream_source,
            ),
        )

    def test_the_first_block_wins_and_later_gates_do_not_run(self) -> None:
        """A dirty worktree stops evaluation before ref refresh or rebase."""
        block = _gate_decision(
            "uncommitted_changes",
            "block",
            payload=state_mod.BlockPayload(template="uncommitted_required.j2"),
            reason="uncommitted changes present",
        )
        passed = _gate_decision("unpushed_commits", "pass")

        result, observer, uncommitted, refresh, unpushed, rebase, context = self._run(
            _GateRun(
                uncommitted=block,
                refresh=_gate_decision("unpushed_commits", "pass"),
                unpushed=passed,
            )
        )

        assert result == formatting_mod.decision_blocking(block)
        uncommitted.assert_called_once_with(
            context.repository,
            _BRANCH_OPTIONS,
            untracked=("new.py",),
        )
        refresh.assert_not_called()
        unpushed.assert_not_called()
        rebase.assert_not_called()
        assert observer.decisions == [
            (
                "uncommitted_changes",
                "block",
                "uncommitted changes present",
                None,
            )
        ], f"expected the first block only, got {observer.decisions!r}"
        assert observer.blocks == ["uncommitted changes present"], (
            f"expected one block marker, got {observer.blocks!r}"
        )

    def test_an_unpushed_decision_blocks_before_the_rebase_gate(self) -> None:
        """A terminal refreshed decision is rendered by the generic path."""
        passed = _gate_decision("uncommitted_changes", "pass")
        refresh_decision = _gate_decision(
            "unpushed_commits", "skip", reason="no upstream"
        )
        block = _gate_decision(
            "unpushed_commits",
            "block",
            payload=state_mod.BlockPayload(template="uncommitted_required.j2"),
            reason="unpushed commits present",
        )

        result, observer, uncommitted, refresh, unpushed, rebase, context = self._run(
            _GateRun(
                uncommitted=passed,
                refresh=refresh_decision,
                unpushed=block,
            )
        )

        assert result == formatting_mod.decision_blocking(block)
        uncommitted.assert_called_once_with(
            context.repository,
            _BRANCH_OPTIONS,
            untracked=("new.py",),
        )
        refresh.assert_called_once_with(
            _BRANCH_STATE.git_facts,
            _BRANCH_OPTIONS,
            context.upstream_source,
            branch_state=context.ports.branch_state,
        )
        unpushed.assert_called_once_with(refresh_decision)
        rebase.assert_not_called()
        assert observer.decisions == [
            ("uncommitted_changes", "pass", None, None),
            ("unpushed_commits", "block", "unpushed commits present", None),
        ], f"expected both reached decisions, got {observer.decisions!r}"

    def test_an_upstream_comparison_uses_the_unpushed_renderer(self) -> None:
        """A collected comparison is rendered with its upstream label."""
        comparison = upstream_port_mod.UpstreamComparison(
            remote="origin",
            branch="trunk",
            remote_names=("origin",),
            ahead=True,
        )
        block = _gate_decision(
            "unpushed_commits",
            "block",
            payload=state_mod.BlockPayload(template="uncommitted_required.j2"),
            reason="unpushed commits present",
        )

        result, observer, _uncommitted, _refresh, _unpushed, rebase, _context = (
            self._run(
                _GateRun(
                    uncommitted=_gate_decision("uncommitted_changes", "pass"),
                    refresh=comparison,
                    unpushed=block,
                )
            )
        )

        assert result == formatting_mod.unpushed_blocking_decision(comparison)
        rebase.assert_not_called()
        assert observer.decisions[1] == (
            "unpushed_commits",
            "block",
            "unpushed commits present",
            None,
        ), f"expected the unpushed decision, got {observer.decisions!r}"

    def test_the_rebase_gate_receives_the_run_and_its_result_is_returned(
        self,
    ) -> None:
        """A passing pair reaches the rebase gate with the same run values."""
        comparison = upstream_port_mod.UpstreamComparison(
            remote="origin",
            branch="trunk",
            remote_names=("origin",),
            ahead=False,
        )
        rebase_result = state_mod.BlockingDecision(reason="rebase blocked")

        result, observer, uncommitted, refresh, unpushed, rebase, context = self._run(
            _GateRun(
                uncommitted=_gate_decision("uncommitted_changes", "pass"),
                refresh=comparison,
                unpushed=_gate_decision("unpushed_commits", "pass"),
                rebase=rebase_result,
            )
        )

        assert result is rebase_result, (
            f"expected the rebase result to propagate, got {result!r}"
        )
        uncommitted.assert_called_once_with(
            context.repository,
            _BRANCH_OPTIONS,
            untracked=("new.py",),
        )
        refresh.assert_called_once_with(
            _BRANCH_STATE.git_facts,
            _BRANCH_OPTIONS,
            context.upstream_source,
            branch_state=context.ports.branch_state,
        )
        unpushed.assert_called_once_with(comparison)
        rebase.assert_called_once_with(
            REPO,
            _BRANCH_STATE,
            _BRANCH_OPTIONS,
            observer=observer,
            ports=context.ports,
        )
        assert observer.stages == [
            "gate_uncommitted_changes",
            "gate_unpushed_commits",
            "gate_pr_rebase",
        ], f"expected the gate order, got {observer.stages!r}"

    def test_a_clean_run_passes_an_explicit_none_untracked_argument(self) -> None:
        """The caller may ask the uncommitted gate for a live worktree read."""
        comparison = upstream_port_mod.UpstreamComparison(
            remote="origin", branch="trunk", ahead=False
        )

        result, _observer, uncommitted, _refresh, _unpushed, rebase, context = (
            self._run(
                _GateRun(
                    uncommitted=_gate_decision("uncommitted_changes", "pass"),
                    refresh=comparison,
                    unpushed=_gate_decision("unpushed_commits", "pass"),
                    untracked=None,
                )
            )
        )

        assert result is None, f"expected a clean run, got {result!r}"
        uncommitted.assert_called_once_with(
            context.repository,
            _BRANCH_OPTIONS,
            untracked=None,
        )
        rebase.assert_called_once()
