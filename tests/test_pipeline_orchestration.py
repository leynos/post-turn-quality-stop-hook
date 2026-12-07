"""The composed stop-check boundary and its single emission point."""

from __future__ import annotations

import contextlib
import dataclasses
from pathlib import Path
from unittest import mock

import pytest
from branch_support import gate_ports
from observer_support import RecordingObserver
from pipeline_test_support import preparation_facts
from preparation_support import (
    FakePreparation,
    ScriptedPreparationFactory,
    preparation_factory,
)
from quality_support import (
    FakeRepositoryOperations,
    ScriptedRepositoryOperationsFactory,
    repository_factory,
)

from post_turn_quality_stop_hook import branch_state_port as branch_state_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.disk_space import FreeSpacePolicy
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.recording import InvocationLog

_ORCH_START = Path("/start/checkout")
_ORCH_BASE_REF = "origin/trunk"
_ORCH_REPO = Path("/resolved/checkout")
_ORCH_FACTS = preparation_facts("upstream")
_ORCH_STATE = state_mod.HookState(
    base_ref=_ORCH_BASE_REF,
    base_commit="abc1234",
    changed_files=("src/app.py",),
    untracked_files=("new.py",),
    git_facts=_ORCH_FACTS,
    fetched=True,
)
_ORCH_OPTIONS = state_mod.StopCheckOptions(
    always_fetch=True,
    max_out=4321,
    config=Config(gate_pr_rebase=False, protected_branches=("trunk",)),
    min_free_mb=77,
    temp_dirs=(Path("/captured/build"),),
    build_temp_dir=Path("/captured/build-temp"),
)

_PREPARATION_BLOCK_FALLBACK_EXIT = 3
_PREPARATION_BLOCK_EXIT = 5
_QUALITY_BLOCK_EXIT = 7
_BRANCH_BLOCK_EXIT = 9


@dataclasses.dataclass(slots=True)
class _OrchestrationRun:
    """Every boundary and captured call from one orchestrated run."""

    rc: int
    observer: RecordingObserver
    observer_for: mock.Mock
    prepare: mock.Mock
    quality_gate: mock.Mock
    branch_gate: mock.Mock
    observe_facts: mock.Mock
    emit: mock.Mock
    upstream_source_for: mock.Mock
    ports_for: mock.Mock
    preparation_port: FakePreparation
    preparation_factory: ScriptedPreparationFactory
    operations_factory: ScriptedRepositoryOperationsFactory
    operations: FakeRepositoryOperations
    ports: branch_state_mod.BranchGatePorts
    upstream_source: mock.Mock
    facts_source: mock.Mock
    invocation: InvocationLog
    warnings: list[str]
    stack: contextlib.ExitStack


def _call_run_stop_checks(run: _OrchestrationRun) -> int:
    """Invoke the composed boundary with the run's prepared collaborators."""
    return pipeline_mod.run_stop_checks(
        _ORCH_START,
        _ORCH_BASE_REF,
        _ORCH_OPTIONS,
        run.upstream_source_for,
        branch_gate_ports_for=run.ports_for,
        preparation_for=run.preparation_factory,
        repository_facts_source=run.facts_source,
        repository_operations_for=run.operations_factory,
        invocation=run.invocation,
        warn=run.warnings.append,
    )


@dataclasses.dataclass(slots=True)
class _PatchSpec:
    """The run values the boundary patchers must return."""

    observer: RecordingObserver
    preparation: object
    quality: object
    branch: object
    emit_return: int


def _enter_orchestration_patchers(
    stack: contextlib.ExitStack, spec: _PatchSpec
) -> tuple[mock.Mock, mock.Mock, mock.Mock, mock.Mock, mock.Mock, mock.Mock]:
    """Enter every boundary patcher and return the recording mocks."""
    observer_for = stack.enter_context(
        mock.patch.object(pipeline_mod, "observer_for", return_value=spec.observer)
    )
    prepare = stack.enter_context(
        mock.patch.object(
            pipeline_mod, "prepare_run_stop_checks", return_value=spec.preparation
        )
    )
    quality_gate = stack.enter_context(
        mock.patch.object(
            pipeline_mod,
            "run_quality_checks_if_needed",
            return_value=spec.quality,
        )
    )
    branch_gate = stack.enter_context(
        mock.patch.object(
            pipeline_mod, "run_branch_state_gates", return_value=spec.branch
        )
    )
    observe_facts = stack.enter_context(
        mock.patch.object(pipeline_mod, "observe_repository_facts")
    )
    emit = stack.enter_context(
        mock.patch.object(
            pipeline_mod.output,
            "emit_blocking_decision",
            return_value=spec.emit_return,
        )
    )
    return observer_for, prepare, quality_gate, branch_gate, observe_facts, emit


def _orchestration_inputs(  # ruff:ignore[too-many-locals]  # one local per captured boundary.
    preparation: object,
    *,
    quality: object = None,
    branch: object = None,
    emit_return: int = 0,
) -> _OrchestrationRun:
    """Build the prepared boundary mocks and enter their patchers."""
    observer = RecordingObserver()
    preparation_port = FakePreparation(root=_ORCH_REPO)
    prepared = preparation_factory(preparation_port)
    operations = FakeRepositoryOperations(
        changed=("src/app.py",), untracked=("new.py",)
    )
    operations_factory = repository_factory(operations)
    ports = gate_ports()
    facts_source = mock.Mock(name="facts_source")
    upstream_source = mock.Mock(name="upstream_source")
    upstream_source_for = mock.Mock(return_value=upstream_source)
    ports_for = mock.Mock(return_value=ports)
    invocation = InvocationLog()
    warnings: list[str] = []
    stack = contextlib.ExitStack()
    (
        observer_for,
        prepare,
        quality_gate,
        branch_gate,
        observe_facts,
        emit,
    ) = _enter_orchestration_patchers(
        stack,
        _PatchSpec(
            observer=observer,
            preparation=preparation,
            quality=quality,
            branch=branch,
            emit_return=emit_return,
        ),
    )
    return _OrchestrationRun(
        rc=0,
        observer=observer,
        observer_for=observer_for,
        prepare=prepare,
        quality_gate=quality_gate,
        branch_gate=branch_gate,
        observe_facts=observe_facts,
        emit=emit,
        upstream_source_for=upstream_source_for,
        ports_for=ports_for,
        preparation_port=preparation_port,
        preparation_factory=prepared,
        operations_factory=operations_factory,
        operations=operations,
        ports=ports,
        upstream_source=upstream_source,
        facts_source=facts_source,
        invocation=invocation,
        warnings=warnings,
        stack=stack,
    )


def _run_orchestration(
    preparation: object,
    *,
    quality: object = None,
    branch: object = None,
    emit_return: int = 0,
) -> _OrchestrationRun:
    """Run ``run_stop_checks`` with every stage boundary substituted."""
    run = _orchestration_inputs(
        preparation,
        quality=quality,
        branch=branch,
        emit_return=emit_return,
    )
    with run.stack:
        run.rc = _call_run_stop_checks(run)
    return run


class TestRunStopChecksOrchestration:
    """The composed boundary threads every input and propagates each return."""

    def test_a_successful_run_threads_every_stage_and_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every stage receives the prepared state and the run's observer."""
        ready = state_mod.PreparationReady(state=_ORCH_STATE, repo=_ORCH_REPO)

        run = _run_orchestration(ready)

        assert run.rc == 0, f"expected a clean exit, got {run.rc!r}"
        run.observer_for.assert_called_once_with(
            run.invocation, warn=run.warnings.append
        )
        assert run.preparation_factory.observers == [run.observer], (
            "the run's observer must build preparation, got "
            f"{run.preparation_factory.observers!r}"
        )
        run.prepare.assert_called_once_with(
            _ORCH_START,
            _ORCH_BASE_REF,
            always_fetch=_ORCH_OPTIONS.always_fetch,
            config=_ORCH_OPTIONS.config,
            preparation=run.preparation_port,
            repository_operations_for=run.operations_factory,
            free_space=FreeSpacePolicy(
                _ORCH_OPTIONS.min_free_mb,
                _ORCH_OPTIONS.temp_dirs,
                _ORCH_OPTIONS.build_temp_dir,
            ),
        )
        run.observe_facts.assert_called_once_with(
            run.observer,
            run.facts_source,
            _ORCH_REPO,
            _ORCH_BASE_REF,
            _ORCH_FACTS,
        )
        run.quality_gate.assert_called_once_with(
            _ORCH_STATE,
            _ORCH_REPO,
            _ORCH_OPTIONS,
            observer=run.observer,
        )
        assert run.operations_factory.roots == [_ORCH_REPO], (
            f"expected the gate phase to bind the root, got "
            f"{run.operations_factory.roots!r}"
        )
        run.upstream_source_for.assert_called_once_with(
            _ORCH_REPO, _ORCH_FACTS, run.observer
        )
        run.ports_for.assert_called_once_with(_ORCH_REPO)
        run.branch_gate.assert_called_once_with(
            _ORCH_REPO,
            _ORCH_STATE,
            _ORCH_OPTIONS,
            run.upstream_source,
            observer=run.observer,
            ports=run.ports,
            repository=run.operations,
            untracked=("new.py",),
        )
        run.emit.assert_not_called()
        assert run.observer.stages == [
            "prepare",
            "quality_checks",
            "branch_state_gates",
        ], f"expected the stage order, got {run.observer.stages!r}"
        captured = capsys.readouterr()
        assert captured.out == "", "a clean run writes no stdout"
        assert captured.err == "", "a clean run writes no stderr"

    def test_a_quiet_preparation_stop_skips_the_later_stages(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-repository stop returns quietly without recording a reason."""
        stop = state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=_ORCH_BASE_REF)
        )

        run = _run_orchestration(stop)

        assert run.rc == 0, f"expected a quiet exit, got {run.rc!r}"
        run.quality_gate.assert_not_called()
        run.branch_gate.assert_not_called()
        run.observe_facts.assert_not_called()
        run.emit.assert_not_called()
        assert run.observer.decisions == [], (
            f"a quiet stop records no decision, got {run.observer.decisions!r}"
        )
        captured = capsys.readouterr()
        assert captured.out == "", "a stop writes no stdout"
        assert captured.err == "", "a quiet stop writes no stderr"

    def test_a_preparation_stop_writes_its_notice_and_records_its_reason(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A free-space stop reports the notice and the fixed reason."""
        stop = state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=_ORCH_BASE_REF),
            notice="quality gates skipped: low space",
            reason="free space below the configured floor",
        )

        run = _run_orchestration(stop)

        assert run.rc == 0, f"expected an allowed stop, got {run.rc!r}"
        run.quality_gate.assert_not_called()
        run.branch_gate.assert_not_called()
        run.emit.assert_not_called()
        assert run.observer.decisions == [
            (
                "quality_checks",
                "skip",
                "free space below the configured floor",
                None,
            )
        ], f"expected the stop reason, got {run.observer.decisions!r}"
        captured = capsys.readouterr()
        assert captured.out == "", "a stop writes no stdout"
        assert captured.err == "quality gates skipped: low space\n", (
            f"expected the notice on stderr, got {captured.err!r}"
        )

    def test_a_preparation_block_emits_once_and_skips_later_stages(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The block's exit code propagates and no later stage runs."""
        blocking = state_mod.BlockingDecision(reason="preparation failed")
        block = state_mod.PreparationBlock(
            state=_ORCH_STATE,
            error=HookError("ensure_base_ref", "fetch failed"),
            blocking=blocking,
            repo=_ORCH_REPO,
            reason="could not ensure base ref",
        )

        run = _run_orchestration(block, emit_return=_PREPARATION_BLOCK_EXIT)

        assert run.rc == _PREPARATION_BLOCK_EXIT, (
            f"expected the emitted exit code, got {run.rc!r}"
        )
        run.emit.assert_called_once_with(blocking)
        run.quality_gate.assert_not_called()
        run.branch_gate.assert_not_called()
        run.observe_facts.assert_not_called()
        assert run.observer.blocks == ["could not ensure base ref"], (
            f"expected the fixed reason, got {run.observer.blocks!r}"
        )
        assert capsys.readouterr().out == "", "emission is the mock's job"

    def test_a_preparation_block_without_a_reason_records_the_fallback(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A block with no fixed reason still marks why the run blocked."""
        blocking = state_mod.BlockingDecision(reason="preparation failed")
        block = state_mod.PreparationBlock(
            state=_ORCH_STATE,
            error=HookError("repo_root", "permission denied"),
            blocking=blocking,
        )

        run = _run_orchestration(block, emit_return=_PREPARATION_BLOCK_FALLBACK_EXIT)

        assert run.rc == _PREPARATION_BLOCK_FALLBACK_EXIT, (
            f"expected the emitted exit code, got {run.rc!r}"
        )
        run.emit.assert_called_once_with(blocking)
        assert run.observer.blocks == ["preparation failed"], (
            f"expected the fixed fallback reason, got {run.observer.blocks!r}"
        )
        assert capsys.readouterr().out == ""

    def test_a_quality_stop_writes_the_notice_and_skips_the_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Disk exhaustion allows the stop without reaching branch gates."""
        ready = state_mod.PreparationReady(state=_ORCH_STATE, repo=_ORCH_REPO)
        stop = state_mod.QualityStop(notice="quality gates skipped: disk full")

        run = _run_orchestration(ready, quality=stop)

        assert run.rc == 0, f"expected an allowed stop, got {run.rc!r}"
        run.branch_gate.assert_not_called()
        run.emit.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == "", "a stop writes no stdout"
        assert captured.err == "quality gates skipped: disk full\n", (
            f"expected the quality notice, got {captured.err!r}"
        )

    def test_a_quality_block_emits_once_and_skips_the_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The quality decision's exit code propagates unchanged."""
        ready = state_mod.PreparationReady(state=_ORCH_STATE, repo=_ORCH_REPO)
        block = state_mod.BlockingDecision(reason="quality failed")

        run = _run_orchestration(ready, quality=block, emit_return=_QUALITY_BLOCK_EXIT)

        assert run.rc == _QUALITY_BLOCK_EXIT, (
            f"expected the emitted exit code, got {run.rc!r}"
        )
        run.emit.assert_called_once_with(block)
        run.branch_gate.assert_not_called()
        assert capsys.readouterr().out == ""

    def test_a_branch_block_emits_once_after_all_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A branch block is emitted by the single orchestration boundary."""
        ready = state_mod.PreparationReady(state=_ORCH_STATE, repo=_ORCH_REPO)
        block = state_mod.BlockingDecision(reason="branch blocked")

        run = _run_orchestration(ready, branch=block, emit_return=_BRANCH_BLOCK_EXIT)

        assert run.rc == _BRANCH_BLOCK_EXIT, (
            f"expected the emitted exit code, got {run.rc!r}"
        )
        run.emit.assert_called_once_with(block)
        assert run.observer.stages == [
            "prepare",
            "quality_checks",
            "branch_state_gates",
        ], f"expected every stage to run, got {run.observer.stages!r}"
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("updated", "expected_untracked"),
        [
            (
                dataclasses.replace(_ORCH_STATE, worktree_may_have_changed=True),
                None,
            ),
            (
                dataclasses.replace(_ORCH_STATE, worktree_may_have_changed=False),
                ("new.py",),
            ),
        ],
        ids=["changed-worktree", "unchanged-worktree"],
    )
    def test_a_passing_quality_result_updates_state_and_snapshot(
        self,
        updated: state_mod.HookState,
        expected_untracked: tuple[str, ...] | None,
    ) -> None:
        """A returned state replaces the snapshot and gates the reuse."""
        ready = state_mod.PreparationReady(state=_ORCH_STATE, repo=_ORCH_REPO)

        run = _run_orchestration(ready, quality=updated)

        run.branch_gate.assert_called_once_with(
            _ORCH_REPO,
            updated,
            _ORCH_OPTIONS,
            run.upstream_source,
            observer=run.observer,
            ports=run.ports,
            repository=run.operations,
            untracked=expected_untracked,
        )
