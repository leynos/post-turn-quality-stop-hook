"""Preparation outcomes, asserting complete values for every failure path."""

from __future__ import annotations

import dataclasses
import json
import types
import typing as typ
from pathlib import Path

import pytest
from pipeline_test_support import (
    PREPARATION_BASE_REF,
    PREPARATION_COMMIT,
    PREPARATION_FILES,
    PREPARATION_UNTRACKED,
    preparation_facts,
)
from preparation_support import FakePreparation
from quality_support import (
    REPO,
    FakeRepositoryOperations,
    ScriptedRepositoryOperationsFactory,
    UnusedRepositoryOperationsFactory,
    repository_factory,
)

from post_turn_quality_stop_hook import disk_probe as disk_probe_mod
from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook import output as output_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import repository_port as repository_port_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.disk_space import FreeSpacePolicy
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.state import GitFacts


def _preparation_block(
    state: state_mod.HookState,
    error: HookError,
    *,
    reason: str,
    repo: Path | None = None,
) -> state_mod.PreparationBlock:
    """Build the complete block preparation must return for one failure."""
    return state_mod.PreparationBlock(
        state=state,
        error=error,
        blocking=formatting_mod.preparation_failure_decision(state, error),
        repo=repo,
        reason=reason,
    )


@dataclasses.dataclass(slots=True)
class _PreparationCall:
    """One preparation invocation with its prepared port and policy."""

    start_cwd: Path
    preparation: FakePreparation
    repository_operations_for: repository_port_mod.RepositoryOperationsFactory
    always_fetch: bool = False
    base_ref: str = PREPARATION_BASE_REF
    config: Config = dataclasses.field(default_factory=Config)
    free_space: FreeSpacePolicy | None = None


def _run_preparation(
    call: _PreparationCall,
) -> (
    state_mod.PreparationReady | state_mod.PreparationStop | state_mod.PreparationBlock
):
    """Run preparation with the supplied port and operations factory."""
    return pipeline_mod.prepare_run_stop_checks(
        call.start_cwd,
        call.base_ref,
        always_fetch=call.always_fetch,
        config=call.config,
        preparation=call.preparation,
        repository_operations_for=call.repository_operations_for,
        free_space=call.free_space,
    )


@dataclasses.dataclass(slots=True)
class _BaseRefCase:
    """One cross-product row for the failed base-ref check."""

    primary_remote: str | None
    expected_remote: str
    fetched: bool
    base_error: HookError | None
    expected_error: HookError


_BASE_REF_CASES = [
    _BaseRefCase(
        primary_remote=remote,
        expected_remote=expected_remote,
        fetched=fetched,
        base_error=base_error,
        expected_error=base_error
        or HookError("ensure_base_ref", "base ref unavailable"),
    )
    for remote, expected_remote in ((None, "origin"), ("upstream", "upstream"))
    for fetched, base_error in (
        (False, None),
        (True, HookError("ensure_base_ref", "fetch failed")),
    )
]


def _base_ref_id(case: _BaseRefCase) -> str:
    """Name one base-ref row by its remote, fetch and error answer."""
    kind = "reported" if case.base_error else "fallback"
    return f"{case.expected_remote}-{case.fetched}-{kind}"


_BASE_REF_IDS = [_base_ref_id(case) for case in _BASE_REF_CASES]


@dataclasses.dataclass(slots=True)
class _SuccessCase:
    """One cross-product row for a successful preparation."""

    primary_remote: str | None
    expected_remote: str
    always_fetch: bool
    fetched: bool
    changed: tuple[str, ...]
    untracked: tuple[str, ...]


_SUCCESS_CASES = [
    _SuccessCase(
        primary_remote=remote,
        expected_remote=expected_remote,
        always_fetch=always_fetch,
        fetched=always_fetch,
        changed=changed,
        untracked=untracked,
    )
    for remote, expected_remote in ((None, "origin"), ("upstream", "upstream"))
    for always_fetch in (True, False)
    for changed, untracked in (
        (PREPARATION_FILES, PREPARATION_UNTRACKED),
        ((), ()),
    )
]


def _success_id(case: _SuccessCase) -> str:
    """Name one success row by its remote, fetch policy and change set."""
    changes = "changed" if case.changed else "empty"
    return f"{case.expected_remote}-{case.always_fetch}-{changes}"


_SUCCESS_IDS = [_success_id(case) for case in _SUCCESS_CASES]


@dataclasses.dataclass(slots=True)
class _SuccessRun:
    """The values one successful preparation produced and observed."""

    case: _SuccessCase
    result: object
    preparation: FakePreparation
    factory: ScriptedRepositoryOperationsFactory
    operations: FakeRepositoryOperations
    repo: Path
    start_cwd: Path
    facts: GitFacts
    state: state_mod.HookState


def _run_success(case: _SuccessCase, tmp_path: Path) -> _SuccessRun:
    """Run one successful preparation and assemble its expected state."""
    repo = tmp_path / "resolved"
    start_cwd = tmp_path / "start"
    facts = preparation_facts(case.primary_remote)
    operations = FakeRepositoryOperations(
        changed=case.changed, untracked=case.untracked
    )
    factory = repository_factory(operations)
    preparation = FakePreparation(
        root=repo,
        facts=facts,
        fetched=case.fetched,
        base_commit=PREPARATION_COMMIT,
    )
    result = _run_preparation(
        _PreparationCall(
            start_cwd=start_cwd,
            preparation=preparation,
            repository_operations_for=factory,
            always_fetch=case.always_fetch,
        )
    )
    state = state_mod.HookState(
        base_ref=PREPARATION_BASE_REF,
        base_commit=PREPARATION_COMMIT,
        changed_files=case.changed,
        untracked_files=case.untracked,
        git_facts=facts,
        fetched=case.fetched,
    )
    return _SuccessRun(
        case=case,
        result=result,
        preparation=preparation,
        factory=factory,
        operations=operations,
        repo=repo,
        start_cwd=start_cwd,
        facts=facts,
        state=state,
    )


class TestPrepareRunStopChecks:
    """Preparation returns a complete outcome for every failure and success."""

    def test_missing_git_returns_the_complete_block(self) -> None:
        """A missing executable keeps the base ref and the fixed reason."""
        preparation = FakePreparation(git_present=False)

        result = _run_preparation(
            _PreparationCall(
                start_cwd=REPO,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
            )
        )

        state = state_mod.HookState(base_ref=PREPARATION_BASE_REF)
        error = HookError("prepare_run_stop_checks", "git not found on PATH")
        assert result == _preparation_block(
            state, error, reason="git not found on PATH"
        ), f"expected the complete missing-git block, got {result!r}"
        assert preparation.calls == ["git_available"], (
            "preparation must stop before asking any other question, got "
            f"{preparation.calls!r}"
        )
        assert isinstance(result, state_mod.PreparationBlock)
        payload = json.loads(output_mod.serialize_blocking_decision(result.blocking))
        assert payload == {
            "decision": "block",
            "reason": result.blocking.reason,
        }, f"expected the block payload, got {payload!r}"
        assert "Error: git not found on PATH" in payload["reason"], (
            f"expected the failure in the payload, got {payload['reason']!r}"
        )

    def test_a_missing_start_directory_is_a_quiet_stop(self, tmp_path: Path) -> None:
        """A directory that does not exist exits without a notice."""
        start_cwd = tmp_path / "missing"
        preparation = FakePreparation(
            root=None,
            root_error=HookError("repo_root", "No such file or directory"),
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=start_cwd,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
            )
        )

        assert result == state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=PREPARATION_BASE_REF),
            notice=None,
            reason=None,
        ), f"expected a quiet stop, got {result!r}"
        assert preparation.calls == ["git_available", "repository_root"], (
            f"expected the root question only, got {preparation.calls!r}"
        )
        assert preparation.start_dirs == [start_cwd], (
            f"expected the start directory, got {preparation.start_dirs!r}"
        )

    def test_a_non_repository_directory_is_a_quiet_stop(self, tmp_path: Path) -> None:
        """Git's not-a-repository diagnostic is not reported as a block."""
        preparation = FakePreparation(
            root=None,
            root_error=HookError(
                "repo_root", "fatal: not a git repository (or any parent)"
            ),
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=tmp_path,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
            )
        )

        assert result == state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=PREPARATION_BASE_REF),
            notice=None,
            reason=None,
        ), f"expected a quiet stop, got {result!r}"

    def test_an_unexpected_root_error_blocks_on_an_existing_path(
        self, tmp_path: Path
    ) -> None:
        """A root failure that is not Git's missing-repository answer blocks."""
        preparation = FakePreparation(
            root=None, root_error=HookError("repo_root", "permission denied")
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=tmp_path,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
            )
        )

        state = state_mod.HookState(base_ref=PREPARATION_BASE_REF)
        error = HookError("repo_root", "permission denied")
        assert result == _preparation_block(
            state, error, reason="could not resolve repository root"
        ), f"expected the complete root-error block, got {result!r}"

    def test_low_free_space_stops_with_the_resolved_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A low volume stops after root discovery and retains the snapshot."""
        repo = tmp_path / "resolved"
        repo.mkdir()
        start_cwd = tmp_path / "start"

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report the repository and temporary volumes as full."""
            free = 0 if path in {repo, tmp_path} else 1024**4
            return types.SimpleNamespace(total=free, used=0, free=free)

        monkeypatch.setattr(disk_probe_mod.shutil, "disk_usage", disk_usage)
        preparation = FakePreparation(root=repo, facts=preparation_facts())

        result = _run_preparation(
            _PreparationCall(
                start_cwd=start_cwd,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
                free_space=FreeSpacePolicy(
                    100,
                    (tmp_path, Path("relative-cache")),
                    Path("relative-build-temp"),
                ),
            )
        )

        assert isinstance(result, state_mod.PreparationStop), (
            f"expected a free-space stop, got {result!r}"
        )
        assert result.state == state_mod.HookState(base_ref=PREPARATION_BASE_REF), (
            f"expected the prepared snapshot, got {result.state!r}"
        )
        assert result.reason == "free space below the configured floor", (
            f"expected the fixed reason, got {result.reason!r}"
        )
        assert result.notice is not None, "expected an operator notice"
        assert "quality gates skipped" in result.notice
        assert str(repo) in result.notice, (
            f"expected the repository volume in the notice, got {result.notice!r}"
        )
        assert str(tmp_path) in result.notice, (
            f"expected the temporary volume in the notice, got {result.notice!r}"
        )
        assert "0 B free" in result.notice, (
            f"expected the measured free space, got {result.notice!r}"
        )
        assert preparation.calls == ["git_available", "repository_root"], (
            f"a free-space stop must not collect facts, got {preparation.calls!r}"
        )

    @pytest.mark.parametrize("case", _BASE_REF_CASES, ids=_BASE_REF_IDS)
    def test_base_ref_failure_blocks_with_the_facts_and_fetch_fact(
        self, tmp_path: Path, case: _BaseRefCase
    ) -> None:
        """A failed base-ref check retains the facts and the fetch outcome."""
        repo = tmp_path / "resolved"
        start_cwd = tmp_path / "start"
        facts = preparation_facts(case.primary_remote)
        config = Config(gate_pr_rebase=False)
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            base_ok=False,
            base_error=case.base_error,
            fetched=case.fetched,
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=start_cwd,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
                always_fetch=True,
                config=config,
            )
        )

        state = state_mod.HookState(
            base_ref=PREPARATION_BASE_REF,
            git_facts=facts,
            fetched=case.fetched,
        )
        assert result == _preparation_block(
            state,
            case.expected_error,
            reason="could not ensure base ref",
            repo=repo,
        ), f"expected the complete base-ref block, got {result!r}"
        assert preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
        ], f"expected the ordered questions, got {preparation.calls!r}"
        assert preparation.start_dirs == [start_cwd], (
            f"expected the start directory, got {preparation.start_dirs!r}"
        )
        assert preparation.fact_repos == [repo], (
            f"expected the resolved root, got {preparation.fact_repos!r}"
        )
        assert preparation.fact_configs == [config], (
            f"expected the merged config, got {preparation.fact_configs!r}"
        )
        assert preparation.remote_names == [case.expected_remote], (
            f"expected the remote fallback {case.expected_remote!r}, got "
            f"{preparation.remote_names!r}"
        )
        assert preparation.always_fetch_values == [True], (
            f"expected the fetch policy, got {preparation.always_fetch_values!r}"
        )
        assert preparation.base_refs == [PREPARATION_BASE_REF], (
            f"expected the base ref, got {preparation.base_refs!r}"
        )
        assert preparation.roots_asked == [repo], (
            f"expected the resolved root, got {preparation.roots_asked!r}"
        )

    @pytest.mark.parametrize(
        ("merge_error", "expected_error"),
        [
            (None, HookError("merge_base", "merge base unavailable")),
            (
                HookError("merge_base", "no merge base"),
                HookError("merge_base", "no merge base"),
            ),
        ],
        ids=["fallback-error", "reported-error"],
    )
    def test_merge_base_failure_retains_the_fetch_fact(
        self,
        tmp_path: Path,
        merge_error: HookError | None,
        expected_error: HookError,
    ) -> None:
        """A failed merge base blocks before changed paths are read."""
        repo = tmp_path / "resolved"
        facts = preparation_facts()
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            fetched=True,
            base_commit=None,
            merge_error=merge_error,
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=REPO,
                preparation=preparation,
                repository_operations_for=UnusedRepositoryOperationsFactory(),
            )
        )

        state = state_mod.HookState(
            base_ref=PREPARATION_BASE_REF,
            git_facts=facts,
            fetched=True,
        )
        assert result == _preparation_block(
            state,
            expected_error,
            reason="could not find merge base",
            repo=repo,
        ), f"expected the complete merge-base block, got {result!r}"
        assert preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
            "merge_base",
        ], f"expected the ordered questions, got {preparation.calls!r}"
        assert preparation.merge_refs == [PREPARATION_BASE_REF], (
            f"expected the base ref, got {preparation.merge_refs!r}"
        )
        assert preparation.roots_asked == [repo, repo], (
            f"expected both questions to name the root, got {preparation.roots_asked!r}"
        )

    @pytest.mark.parametrize(
        ("changed_error", "expected_error"),
        [
            (None, HookError("changed_files", "changed files unavailable")),
            (
                HookError("changed_files", "git diff failed"),
                HookError("changed_files", "git diff failed"),
            ),
        ],
        ids=["fallback-error", "reported-error"],
    )
    def test_changed_files_failure_retains_the_merge_base(
        self,
        tmp_path: Path,
        changed_error: HookError | None,
        expected_error: HookError,
    ) -> None:
        """A failed path read blocks with the resolved merge base retained."""
        repo = tmp_path / "resolved"
        facts = preparation_facts()
        operations = FakeRepositoryOperations(changed=None, changed_error=changed_error)
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            fetched=True,
            base_commit=PREPARATION_COMMIT,
        )

        result = _run_preparation(
            _PreparationCall(
                start_cwd=REPO,
                preparation=preparation,
                repository_operations_for=repository_factory(operations),
            )
        )

        state = state_mod.HookState(
            base_ref=PREPARATION_BASE_REF,
            base_commit=PREPARATION_COMMIT,
            git_facts=facts,
            fetched=True,
        )
        assert result == _preparation_block(
            state,
            expected_error,
            reason="could not list changed files",
            repo=repo,
        ), f"expected the complete changed-files block, got {result!r}"
        assert operations.calls == ["changed_paths_since"], (
            f"expected one path question, got {operations.calls!r}"
        )
        assert operations.bases == [PREPARATION_COMMIT], (
            f"expected the merge base, got {operations.bases!r}"
        )

    @pytest.mark.parametrize("case", _SUCCESS_CASES, ids=_SUCCESS_IDS)
    def test_success_returns_the_complete_ready_state(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, case: _SuccessCase
    ) -> None:
        """Success returns the complete state and reports nothing."""
        run = _run_success(case, tmp_path)

        assert run.result == state_mod.PreparationReady(
            state=run.state, repo=run.repo
        ), f"expected the complete ready state, got {run.result!r}"
        captured = capsys.readouterr()
        assert captured.out == "", "preparation must not write standard output"
        assert captured.err == "", "a successful preparation is quiet"

    @pytest.mark.parametrize("case", _SUCCESS_CASES, ids=_SUCCESS_IDS)
    def test_success_threads_the_fetch_policy_and_remote(
        self, tmp_path: Path, case: _SuccessCase
    ) -> None:
        """Success threads every prepared answer and binds the resolved root."""
        run = _run_success(case, tmp_path)

        assert run.preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
            "merge_base",
        ], f"expected the ordered questions, got {run.preparation.calls!r}"
        assert run.preparation.start_dirs == [run.start_cwd], (
            f"expected the start directory, got {run.preparation.start_dirs!r}"
        )
        assert run.preparation.fact_repos == [run.repo], (
            f"expected the resolved root, got {run.preparation.fact_repos!r}"
        )
        assert run.preparation.remote_names == [case.expected_remote], (
            f"expected the remote fallback {case.expected_remote!r}, got "
            f"{run.preparation.remote_names!r}"
        )
        assert run.preparation.always_fetch_values == [case.always_fetch], (
            f"expected the fetch policy, got {run.preparation.always_fetch_values!r}"
        )
        assert run.preparation.roots_asked == [run.repo, run.repo], (
            f"expected the resolved root for both questions, got "
            f"{run.preparation.roots_asked!r}"
        )
        assert run.operations.calls == ["changed_paths_since"], (
            f"expected one path question, got {run.operations.calls!r}"
        )
        assert run.operations.bases == [PREPARATION_COMMIT], (
            f"expected the merge base, got {run.operations.bases!r}"
        )
        assert run.factory.roots == [run.repo], (
            f"expected the resolved root, got {run.factory.roots!r}"
        )
