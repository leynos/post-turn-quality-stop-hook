"""Cover stop-check orchestration, branch-state and PR-rebase gates.

The tests also cover error handling and block-output formatting. The legacy
``compush_check`` helper is tested separately as a downstream-compatibility
API, not as an active gate.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from branch_support import (
    FakeBranchState,
    FakePullRequestLookup,
    FakeTargetEnumerator,
    gate_ports,
    pull_request,
)
from decision_log_support import _make_log, _read_records, _settings
from hypothesis import given
from hypothesis import strategies as st
from observer_support import RecordingObserver as _RecordingObserver
from observer_support import no_warnings as _no_warnings
from preparation_support import (
    FakePreparation,
    ScriptedPreparationFactory,
    preparation_factory,
)
from quality_support import (
    FakeRepositoryOperations,
    ScriptedRepositoryOperationsFactory,
    UnusedRepositoryFacts,
    UnusedRepositoryOperationsFactory,
    enumerated,
    repository_factory,
)
from quality_support import command as _command

from post_turn_quality_stop_hook import branch_gates as branch_gates_mod
from post_turn_quality_stop_hook import branch_state_port as branch_state_mod
from post_turn_quality_stop_hook import compush as compush_mod
from post_turn_quality_stop_hook import disk_probe as disk_probe_mod
from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as execution_mod
from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook import hook as hook_mod

# Reporting telemetry moved out of `pipeline` into `observation`; its log
# records carry that module's name.
from post_turn_quality_stop_hook import observation as observation_mod
from post_turn_quality_stop_hook import output as output_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import quality_execution as quality_execution_mod
from post_turn_quality_stop_hook import repository_port as repository_port_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream as upstream_mod
from post_turn_quality_stop_hook import upstream_port as upstream_port_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.disk_space import FreeSpacePolicy
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.observer import NullObserver
from post_turn_quality_stop_hook.recording import InvocationLog
from post_turn_quality_stop_hook.state import GitFacts

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.repository_facts import RepositoryFactsSource

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _emit_gate(decision: state_mod.BranchStateGateDecision) -> None:
    """Emit the decision a blocking gate must carry."""
    blocking = formatting_mod.decision_blocking(decision)
    assert blocking is not None, "a blocking gate must carry a payload"
    output_mod.emit_blocking_decision(blocking)


def _emit_unpushed(comparison: upstream_port_mod.UpstreamComparison) -> None:
    """Emit the unpushed decision rendered from a prepared comparison."""
    output_mod.emit_blocking_decision(
        formatting_mod.unpushed_blocking_decision(comparison)
    )


class _FixedRepositoryFacts:
    """Repository-fact source for a run whose observer keeps the facts."""

    def current_branch(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return a prepared branch name."""
        del repo
        return "feature", None

    def head_commit(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return a prepared commit."""
        del repo
        return "abc123", None

    def has_uncommitted_changes(
        self, repo: Path
    ) -> tuple[bool | None, HookError | None]:
        """Return a prepared dirtiness answer."""
        del repo
        return False, None

    def is_ahead_of_upstream(
        self, repo: Path, upstream_ref: str
    ) -> tuple[bool | None, HookError | None]:
        """Return a prepared unpushed answer."""
        del repo, upstream_ref
        return False, None


@pytest.fixture(autouse=True)
def _stable_checkout_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the Git adapter a readable checkout for the fake repository.

    The adapter reads the current branch and HEAD around its fetch so it can
    refuse a comparison whose two sides belong to different branches. These
    tests drive the adapter against a non-existent repository path, so those
    probes are answered here; tests that assert the guard itself override
    them.
    """
    monkeypatch.setattr(upstream_mod, "current_branch", lambda _repo: ("feature", None))
    monkeypatch.setattr(
        upstream_mod, "run", lambda *_args, **_kwargs: _completed(0, stdout="head\n")
    )


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


REPO = Path("/fake/repo")


def _evaluation(
    *, blocked: bool = False, worktree_may_have_changed: bool | None = None
) -> state_mod.QualityEvaluation:
    """Build a passing or blocked quality evaluation for orchestration tests.

    Unless a caller overrides it, the flag follows the command results so the
    helper describes a run whose launched build invalidates the preparation
    snapshot.
    """
    commands = (_command(exit_code=1),) if blocked else (_command(),)
    if worktree_may_have_changed is None:
        worktree_may_have_changed = any(command.launched for command in commands)
    return state_mod.QualityEvaluation(
        categories=frozenset({"code"}),
        build_driver="make",
        targets_requested=("check-fmt", "lint", "typecheck"),
        targets_present=("check-fmt", "lint", "typecheck"),
        commands=commands,
        worktree_may_have_changed=worktree_may_have_changed,
    )


REPO = Path("/fake/repo")


URL_UPSTREAM = "https://example.invalid/hub.git"


def _split_upstream_ref(upstream_ref: str) -> tuple[str, str]:
    """Split a rendered upstream ref into its remote and branch names."""
    remote, _separator, branch = upstream_ref.rpartition("/")
    return remote, branch


def _git_source(
    repo: Path, facts: GitFacts | None, config: Config
) -> upstream_port_mod.UpstreamHeadSource:
    """Build the Git adapter with the configuration's upstream settings."""
    return upstream_mod.GitUpstreamHeadSource(
        repo,
        facts,
        refresh_upstream=config.unpushed_commits_refresh_upstream,
        fetch_timeout_seconds=config.unpushed_commits_fetch_timeout_seconds,
        on_warning=_no_warnings,
    )


def _source_factory(
    repo: Path, facts: GitFacts | None, _observer: object
) -> upstream_port_mod.UpstreamHeadSource:
    """Build the default Git adapter for ``run_stop_checks`` tests."""
    return _git_source(repo, facts, Config())


def _refresh_unpushed(
    state: state_mod.HookState,
    options: state_mod.StopCheckOptions,
    source: upstream_port_mod.UpstreamHeadSource | None = None,
    branch_state: FakeBranchState | None = None,
) -> pipeline_mod.BranchStateGateDecision | upstream_port_mod.UpstreamComparison:
    """Collect the refreshed upstream through the given or Git-backed port."""
    origin = source or _git_source(REPO, state.git_facts, options.config)
    # The default branch state mirrors the collected facts: the checkout is
    # assumed unchanged unless a test says otherwise. A test that models a
    # re-pointed upstream passes its own branch state.
    snapshot_ref = state.git_facts.upstream_ref if state.git_facts else None
    return pipeline_mod.refresh_upstream_head(
        state.git_facts,
        options,
        origin,
        branch_state=branch_state or FakeBranchState(live_upstream_ref=snapshot_ref),
    )


def _decide_unpushed(
    state: state_mod.HookState,
    options: state_mod.StopCheckOptions,
    source: upstream_port_mod.UpstreamHeadSource | None = None,
    branch_state: FakeBranchState | None = None,
) -> pipeline_mod.BranchStateGateDecision:
    """Refresh the upstream, then decide the unpushed gate."""
    refresh = _refresh_unpushed(state, options, source, branch_state)
    return pipeline_mod.unpushed_commits_gate(refresh)


class TestCompushCheckCompatibility:
    """Compatibility behavior for downstream imports of ``compush_check``."""

    def test_compatibility_helper_remains_importable(self) -> None:
        """Downstream imports retain the historic public helper path."""
        from post_turn_quality_stop_hook.pipeline import compush_check

        assert callable(compush_check), (
            "The downstream compush_check compatibility helper must remain importable."
        )

    def test_the_helper_is_exported_for_a_star_import(self) -> None:
        """A star-import still receives the helper it received before the split."""
        namespace: dict[str, object] = {}

        exec(  # noqa: S102 - the import surface is the subject of the test
            "from post_turn_quality_stop_hook.pipeline import *", namespace
        )

        assert "compush_check" in namespace, (
            "listing the helper in __all__ keeps the historical star-import surface"
        )
        assert callable(namespace["compush_check"])

    def test_dirty_tree_emits_commit_and_push_block(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A dirty tree retains the legacy commit-and-push reminder payload."""
        with (
            mock.patch.object(
                compush_mod, "get_upstream_ref", return_value=("origin/feature", None)
            ),
            mock.patch.object(
                compush_mod, "has_uncommitted_changes", return_value=(True, None)
            ),
        ):
            result = pipeline_mod.compush_check(REPO)

        assert result == 0, (
            "Legacy compush_check must always return the hook pass code."
        )
        assert json.loads(capsys.readouterr().out) == {
            "decision": "block",
            "reason": "Please commit and push to origin/feature",
        }, "Dirty-tree compatibility payload must preserve its legacy wording."

    def test_dirty_tree_without_upstream_emits_legacy_fallback(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Dirty work still receives the old fallback reminder without an upstream."""
        with (
            mock.patch.object(
                compush_mod, "get_upstream_ref", return_value=(None, "no upstream")
            ),
            mock.patch.object(
                compush_mod, "has_uncommitted_changes", return_value=(True, None)
            ),
        ):
            result = pipeline_mod.compush_check(REPO)

        assert result == 0, "Legacy compush_check must pass on dirty-tree reminders."
        assert json.loads(capsys.readouterr().out) == {
            "decision": "block",
            "reason": "Please commit and push to origin (upstream not configured)",
        }, "Dirty-tree fallback payload must preserve its legacy wording."

    def test_ahead_branch_emits_push_only_block(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A clean but ahead branch retains the legacy push-only payload."""
        with (
            mock.patch.object(
                compush_mod, "get_upstream_ref", return_value=("origin/feature", None)
            ),
            mock.patch.object(
                compush_mod, "has_uncommitted_changes", return_value=(False, None)
            ),
            mock.patch.object(
                compush_mod, "has_unpushed_commits", return_value=(True, None)
            ),
        ):
            result = pipeline_mod.compush_check(REPO)

        assert result == 0, "Legacy compush_check must pass on ahead-branch reminders."
        assert json.loads(capsys.readouterr().out) == {
            "decision": "block",
            "reason": "Please push committed changes to origin/feature",
        }, "Ahead-branch compatibility payload must preserve its legacy wording."

    def test_missing_upstream_on_clean_tree_is_silent(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Without a clean-tree upstream there is no push status to report."""
        with (
            mock.patch.object(
                compush_mod, "get_upstream_ref", return_value=(None, "no upstream")
            ),
            mock.patch.object(
                compush_mod, "has_uncommitted_changes", return_value=(False, None)
            ),
            mock.patch.object(compush_mod, "has_unpushed_commits") as mock_ahead,
        ):
            result = pipeline_mod.compush_check(REPO)

        assert result == 0, "Missing upstream must not fail the compatibility helper."
        mock_ahead.assert_not_called()
        assert capsys.readouterr().out == "", (
            "A clean tree without an upstream must not emit a compatibility block."
        )

    @pytest.mark.parametrize(
        ("dirty_result", "ahead_result"),
        [
            ((None, "git status failed"), (True, None)),
            ((False, None), (None, "git rev-list failed")),
        ],
        ids=("working-tree-query-error", "ahead-query-error"),
    )
    def test_git_query_errors_are_silent(
        self,
        capsys: pytest.CaptureFixture[str],
        dirty_result: tuple[bool | None, str | None],
        ahead_result: tuple[bool | None, str | None],
    ) -> None:
        """Uncertain Git state preserves the legacy silent-pass behavior."""
        with (
            mock.patch.object(
                compush_mod, "get_upstream_ref", return_value=("origin/feature", None)
            ),
            mock.patch.object(
                compush_mod, "has_uncommitted_changes", return_value=dirty_result
            ),
            mock.patch.object(
                compush_mod, "has_unpushed_commits", return_value=ahead_result
            ),
        ):
            result = pipeline_mod.compush_check(REPO)

        assert result == 0, "Git query errors must not fail the compatibility helper."
        assert capsys.readouterr().out == "", (
            "Git query errors must not emit an unverified compatibility block."
        )


BRANCH_NAME_STRATEGY = st.sampled_from((
    "main",
    "master",
    "release",
    "trunk",
    "stable",
    "develop",
    "feature",
))
REMOTE_NAME_STRATEGY = st.sampled_from(("origin", "upstream", "team/fork"))


def _protected_branch_case(
    value: tuple[str, set[str]],
) -> tuple[str, tuple[str, ...]]:
    """Add the selected branch to its generated protected branch set."""
    protected_branch, extra_branches = value
    configured = tuple(sorted({protected_branch, *extra_branches}))
    return protected_branch, configured


PROTECTED_BRANCH_SET_STRATEGY = st.tuples(
    BRANCH_NAME_STRATEGY, st.sets(BRANCH_NAME_STRATEGY, max_size=4)
).map(_protected_branch_case)


class TestRunStopChecksBranchStateGates:
    """Integration-level tests for branch-state gates in run_stop_checks()."""

    driver = driver_mod.BuildDriver("make", "make", "Makefile")
    _pass = pipeline_mod.BranchStateGateDecision(gate="test", outcome="pass")

    def _run(  # ruff:ignore[too-many-arguments]  # each prepared boundary is an independent input.
        self,
        operations: FakeRepositoryOperations,
        *,
        driver: driver_mod.BuildDriver | None = None,
        no_driver: bool = False,
        evaluation: state_mod.QualityEvaluation | None = None,
        facts_source: RepositoryFactsSource | None = None,
        invocation: InvocationLog | None = None,
        preparation: FakePreparation | None = None,
        ports: branch_state_mod.BranchGatePorts | None = None,
    ) -> tuple[int, ScriptedRepositoryOperationsFactory, dict[str, mock.Mock]]:
        """Run the pipeline with the repository and preparation ports injected.

        The repository and preparation questions arrive through their ports, so
        no Git import is patched. The remaining patches are the other
        boundaries the pipeline composes: the build driver and the three gates
        whose own decisions are covered elsewhere.
        """
        factory = repository_factory(operations)
        mocks: dict[str, mock.Mock] = {}
        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=None
                if no_driver
                else (self.driver if driver is None else driver),
            ),
            mock.patch.object(
                pipeline_mod,
                "evaluate_changes",
                return_value=_evaluation() if evaluation is None else evaluation,
            ) as evaluate,
            mock.patch.object(
                pipeline_mod, "uncommitted_changes_gate", return_value=self._pass
            ) as uncommitted,
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=self._pass
            ) as unpushed,
            mock.patch.object(
                pipeline_mod, "pr_rebase_gate", return_value=None
            ) as rebase,
        ):
            mocks.update(
                evaluate=evaluate,
                uncommitted=uncommitted,
                unpushed=unpushed,
                rebase=rebase,
            )
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _source_factory,
                branch_gate_ports_for=lambda _repo: ports or gate_ports(),
                preparation_for=preparation_factory(
                    FakePreparation(root=REPO) if preparation is None else preparation
                ),
                repository_facts_source=(
                    UnusedRepositoryFacts() if facts_source is None else facts_source
                ),
                repository_operations_for=factory,
                warn=_no_warnings,
                invocation=invocation,
            )
        return rc, factory, mocks

    def test_preparation_asks_the_port_for_changed_paths(self) -> None:
        """Preparation asks which paths changed since the merge base."""
        operations = FakeRepositoryOperations(changed=("src/foo.py",))

        rc, factory, _mocks = self._run(operations)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert operations.bases == ["abc123"], (
            "expected the merge base to be the base asked about, got "
            f"{operations.bases!r}"
        )
        assert factory.roots == [REPO, REPO], (
            "expected preparation and the gate phase to bind the resolved root,"
            f" got {factory.roots!r}"
        )

    def test_a_changed_path_read_failure_blocks_preparation(self) -> None:
        """An unreadable path list blocks before any gate runs."""
        error = HookError("changed_paths_since", "git diff failed")
        operations = FakeRepositoryOperations(changed=None, changed_error=error)
        with mock.patch.object(pipeline_mod, "run_branch_state_gates") as gates:
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _source_factory,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(operations),
                warn=_no_warnings,
            )

        assert rc == 0, f"expected a blocking run to exit 0 but got {rc!r}"
        gates.assert_not_called()
        assert operations.calls == ["changed_paths_since"], (
            f"expected only the failing read, got {operations.calls!r}"
        )

    def test_preparation_asks_the_injected_port_and_observes_the_run(
        self,
    ) -> None:
        """Preparation's questions reach the port, bound to the run's observer."""
        operations = FakeRepositoryOperations(changed=("src/foo.py",))
        preparation = FakePreparation(root=REPO, fetched=True)
        factory = preparation_factory(preparation)
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=None),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=_evaluation()
            ),
            mock.patch.object(
                pipeline_mod, "uncommitted_changes_gate", return_value=self._pass
            ),
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=self._pass
            ),
            mock.patch.object(pipeline_mod, "pr_rebase_gate", return_value=None),
        ):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _source_factory,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=factory,
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(operations),
                warn=_no_warnings,
            )

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
            "merge_base",
        ], f"preparation must ask its questions in order, got {preparation.calls!r}"
        assert len(factory.observers) == 1, (
            "the run must build preparation once, with its own observer, so a"
            f" fetch is reported to the record it writes; got {factory.observers!r}"
        )
        assert preparation.remote_names == ["origin"], (
            "the facts' primary remote must decide the ref that is ensured, got"
            f" {preparation.remote_names!r}"
        )

    def test_the_uncommitted_gate_reuses_the_preparation_snapshot_on_a_skip(
        self,
    ) -> None:
        """No build recipe ran, so the discovered untracked paths stay current.

        Preparation already asked Git for the changed and untracked paths.
        When the quality gate skips before running any command, the
        uncommitted gate can answer its untracked question from that snapshot
        instead of spawning ``ls-files`` again.
        """
        operations = FakeRepositoryOperations(
            changed=("src/foo.py",), untracked=("new.py",)
        )

        rc, _factory, mocks = self._run(operations, no_driver=True)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert mocks["uncommitted"].call_args.kwargs == {"untracked": ("new.py",)}, (
            "the gate must receive the preparation snapshot, got "
            f"{mocks['uncommitted'].call_args!r}"
        )

    def test_the_uncommitted_gate_asks_live_after_a_build_recipe(self) -> None:
        """A launched build command may have changed the worktree.

        The discovery snapshot is therefore withheld, and the gate receives
        ``None`` so it asks the live worktree instead of trusting stale paths.
        """
        operations = FakeRepositoryOperations(
            changed=("src/foo.py",), untracked=("new.py",)
        )

        rc, _factory, mocks = self._run(operations)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert mocks["uncommitted"].call_args.kwargs == {"untracked": None}, (
            "a launched build must force a live query, got "
            f"{mocks['uncommitted'].call_args!r}"
        )

    def test_the_uncommitted_gate_asks_live_after_a_mutating_enumeration(
        self,
    ) -> None:
        """A Netsuke enumeration can create files even with no build recipe.

        ``netsuke generate`` is a command, so the evaluation's mutation flag
        withholds the preparation snapshot even when the command tuple is
        empty.
        """
        operations = FakeRepositoryOperations(
            changed=("src/foo.py",), untracked=("new.py",)
        )
        evaluation = dataclasses.replace(
            _evaluation(worktree_may_have_changed=True), commands=()
        )

        rc, _factory, mocks = self._run(operations, evaluation=evaluation)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        assert mocks["uncommitted"].call_args.kwargs == {"untracked": None}, (
            "a launched enumeration must force a live query, got "
            f"{mocks['uncommitted'].call_args!r}"
        )

    def test_the_uncommitted_gate_receives_the_injected_port(self) -> None:
        """The gate is handed the port, not a repository path or exclusion list."""
        operations = FakeRepositoryOperations(branch="feature", dirty=True)

        rc, _factory, mocks = self._run(operations)

        assert rc == 0
        gate_args, gate_kwargs = mocks["uncommitted"].call_args
        assert gate_args[0] is operations, (
            f"the gate must receive the injected port, got {gate_args!r}"
        )
        assert gate_kwargs == {"untracked": ()}, (
            "the gate must receive the preparation snapshot and no other "
            f"keyword, got {gate_kwargs!r}"
        )

    def test_unpushed_gate_runs_after_clean_worktree(self) -> None:
        """Clean working tree -> unpushed gate is evaluated."""
        operations = FakeRepositoryOperations(changed=("src/foo.py",), dirty=False)

        rc, _factory, mocks = self._run(operations)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        mocks["uncommitted"].assert_called_once()
        mocks["unpushed"].assert_called_once()
        mocks["rebase"].assert_called_once()

    def test_branch_state_gates_skipped_on_quality_failure(self) -> None:
        """Quality check failure -> branch-state gates are not evaluated."""
        operations = FakeRepositoryOperations(changed=("src/foo.py",))

        rc, _factory, mocks = self._run(
            operations, evaluation=_evaluation(blocked=True)
        )

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        mocks["uncommitted"].assert_not_called()
        mocks["unpushed"].assert_not_called()
        mocks["rebase"].assert_not_called()
        assert operations.calls == ["changed_paths_since"], (
            f"only preparation should ask the port, got {operations.calls!r}"
        )

    def test_branch_state_gates_run_without_build_driver(self, tmp_path: Path) -> None:
        """No Makefile or Netsukefile skips quality gates in auto mode."""
        # The skip is asserted on the durable record rather than on a logger:
        # the observer is the pipeline's only telemetry channel.
        log = _make_log(_settings(tmp_path))
        operations = FakeRepositoryOperations(changed=("src/foo.py",))

        rc, _factory, mocks = self._run(
            operations,
            no_driver=True,
            facts_source=_FixedRepositoryFacts(),
            invocation=InvocationLog(recorder=log),
        )
        log.finish()

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        mocks["evaluate"].assert_not_called()
        mocks["uncommitted"].assert_called_once()
        mocks["unpushed"].assert_called_once()
        mocks["rebase"].assert_called_once()
        skips = [
            record
            for record in _read_records(tmp_path / "state")
            if record.get("event") == "quality_gate_skip"
        ]
        assert len(skips) == 1, f"expected one quality skip record, got {skips!r}"
        assert skips[0]["gate"] == "quality_checks"
        assert skips[0]["outcome"] == "skip"

    def test_branch_state_gates_run_when_no_files_changed(self) -> None:
        """Branch-state gates still run when there are no changed files to lint."""
        operations = FakeRepositoryOperations(changed=())

        rc, _factory, mocks = self._run(operations)

        assert rc == 0, f"expected run_stop_checks rc 0 but got {rc!r}"
        mocks["evaluate"].assert_not_called()
        mocks["uncommitted"].assert_called_once()
        mocks["unpushed"].assert_called_once()
        mocks["rebase"].assert_called_once()


_PREPARATION_BASE_REF = "upstream/develop"
_PREPARATION_COMMIT = "abc1234"
_PREPARATION_FILES = ("b.py", "a.md")
_PREPARATION_UNTRACKED = ("new.py",)


def _preparation_facts(primary_remote: str | None = "upstream") -> GitFacts:
    """Return distinctive facts whose primary remote exercises the fallback."""
    return GitFacts(
        primary_remote=primary_remote,
        upstream_ref="upstream/develop",
        pr_base_local_ref="upstream/main",
        local_base_commit="def5678",
        three_way_merge_is_configured=True,
        upstream_remote="upstream",
        upstream_branch="develop",
        upstream_merge_ref="refs/heads/develop",
        branch="feature",
    )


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


def _run_preparation(  # ruff:ignore[too-many-arguments]  # each prepared input is distinct.
    start_cwd: Path,
    preparation: FakePreparation,
    repository_operations_for: repository_port_mod.RepositoryOperationsFactory,
    *,
    always_fetch: bool = False,
    base_ref: str = _PREPARATION_BASE_REF,
    config: Config | None = None,
    free_space: FreeSpacePolicy | None = None,
) -> (
    state_mod.PreparationReady | state_mod.PreparationStop | state_mod.PreparationBlock
):
    """Run preparation with the supplied port and operations factory."""
    return pipeline_mod.prepare_run_stop_checks(
        start_cwd,
        base_ref,
        always_fetch=always_fetch,
        config=Config() if config is None else config,
        preparation=preparation,
        repository_operations_for=repository_operations_for,
        free_space=free_space,
    )


class TestPrepareRunStopChecks:
    """Preparation returns a complete outcome for every failure and success."""

    def test_missing_git_returns_the_complete_block(self) -> None:
        """A missing executable keeps the base ref and the fixed reason."""
        preparation = FakePreparation(git_present=False)

        result = _run_preparation(
            REPO, preparation, UnusedRepositoryOperationsFactory()
        )

        state = state_mod.HookState(base_ref=_PREPARATION_BASE_REF)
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
            start_cwd, preparation, UnusedRepositoryOperationsFactory()
        )

        assert result == state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=_PREPARATION_BASE_REF),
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
            tmp_path, preparation, UnusedRepositoryOperationsFactory()
        )

        assert result == state_mod.PreparationStop(
            state=state_mod.HookState(base_ref=_PREPARATION_BASE_REF),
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
            tmp_path, preparation, UnusedRepositoryOperationsFactory()
        )

        state = state_mod.HookState(base_ref=_PREPARATION_BASE_REF)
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
        relative_cache = Path("relative-cache")
        relative_build = Path("relative-build-temp")

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report the repository and temporary volumes as full."""
            free = 0 if path in {repo, tmp_path} else 1024**4
            return types.SimpleNamespace(total=free, used=0, free=free)

        monkeypatch.setattr(disk_probe_mod.shutil, "disk_usage", disk_usage)
        preparation = FakePreparation(root=repo, facts=_preparation_facts())

        result = _run_preparation(
            start_cwd,
            preparation,
            UnusedRepositoryOperationsFactory(),
            free_space=FreeSpacePolicy(100, (tmp_path, relative_cache), relative_build),
        )

        assert isinstance(result, state_mod.PreparationStop), (
            f"expected a free-space stop, got {result!r}"
        )
        assert result.state == state_mod.HookState(base_ref=_PREPARATION_BASE_REF), (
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

    @pytest.mark.parametrize(
        ("primary_remote", "expected_remote"),
        [(None, "origin"), ("upstream", "upstream")],
        ids=["fallback", "named"],
    )
    @pytest.mark.parametrize(
        ("fetched", "base_error"),
        [
            (False, None),
            (True, HookError("ensure_base_ref", "fetch failed")),
        ],
        ids=["fallback-error", "reported-error"],
    )
    def test_base_ref_failure_blocks_with_the_facts_and_fetch_fact(  # ruff:ignore[too-many-arguments,too-many-positional-arguments]  # one input per preparation answer.
        self,
        tmp_path: Path,
        primary_remote: str | None,
        expected_remote: str,
        fetched: bool,
        base_error: HookError | None,
    ) -> None:
        """A failed base-ref check retains the facts and the fetch outcome."""
        repo = tmp_path / "resolved"
        start_cwd = tmp_path / "start"
        facts = _preparation_facts(primary_remote)
        config = Config(gate_pr_rebase=False)
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            base_ok=False,
            base_error=base_error,
            fetched=fetched,
        )

        result = _run_preparation(
            start_cwd,
            preparation,
            UnusedRepositoryOperationsFactory(),
            always_fetch=True,
            config=config,
        )

        error = base_error or HookError("ensure_base_ref", "base ref unavailable")
        state = state_mod.HookState(
            base_ref=_PREPARATION_BASE_REF,
            git_facts=facts,
            fetched=fetched,
        )
        assert result == _preparation_block(
            state,
            error,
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
        assert preparation.remote_names == [expected_remote], (
            f"expected the remote fallback {expected_remote!r}, got "
            f"{preparation.remote_names!r}"
        )
        assert preparation.always_fetch_values == [True], (
            f"expected the fetch policy, got {preparation.always_fetch_values!r}"
        )
        assert preparation.base_refs == [_PREPARATION_BASE_REF], (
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
        facts = _preparation_facts()
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            fetched=True,
            base_commit=None,
            merge_error=merge_error,
        )

        result = _run_preparation(
            REPO, preparation, UnusedRepositoryOperationsFactory()
        )

        state = state_mod.HookState(
            base_ref=_PREPARATION_BASE_REF,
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
        assert preparation.merge_refs == [_PREPARATION_BASE_REF], (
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
        facts = _preparation_facts()
        operations = FakeRepositoryOperations(changed=None, changed_error=changed_error)
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            fetched=True,
            base_commit=_PREPARATION_COMMIT,
        )

        result = _run_preparation(REPO, preparation, repository_factory(operations))

        state = state_mod.HookState(
            base_ref=_PREPARATION_BASE_REF,
            base_commit=_PREPARATION_COMMIT,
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
        assert operations.bases == [_PREPARATION_COMMIT], (
            f"expected the merge base, got {operations.bases!r}"
        )

    @pytest.mark.parametrize(
        ("primary_remote", "expected_remote"),
        [(None, "origin"), ("upstream", "upstream")],
        ids=["fallback", "named"],
    )
    @pytest.mark.parametrize(
        ("always_fetch", "fetched"), [(True, True), (False, False)]
    )
    @pytest.mark.parametrize(
        ("changed", "untracked"),
        [
            (_PREPARATION_FILES, _PREPARATION_UNTRACKED),
            ((), ()),
        ],
        ids=["changed", "empty"],
    )
    def test_success_returns_the_complete_ready_state(  # ruff:ignore[too-many-arguments,too-many-positional-arguments]  # each prepared answer is an independent input.
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        primary_remote: str | None,
        expected_remote: str,
        always_fetch: bool,
        fetched: bool,
        changed: tuple[str, ...],
        untracked: tuple[str, ...],
    ) -> None:
        """Success threads the fetch policy and remote and retains every fact."""
        repo = tmp_path / "resolved"
        start_cwd = tmp_path / "start"
        facts = _preparation_facts(primary_remote)
        operations = FakeRepositoryOperations(changed=changed, untracked=untracked)
        factory = repository_factory(operations)
        preparation = FakePreparation(
            root=repo,
            facts=facts,
            fetched=fetched,
            base_commit=_PREPARATION_COMMIT,
        )

        result = _run_preparation(
            start_cwd,
            preparation,
            factory,
            always_fetch=always_fetch,
        )

        state = state_mod.HookState(
            base_ref=_PREPARATION_BASE_REF,
            base_commit=_PREPARATION_COMMIT,
            changed_files=changed,
            untracked_files=untracked,
            git_facts=facts,
            fetched=fetched,
        )
        assert result == state_mod.PreparationReady(state=state, repo=repo), (
            f"expected the complete ready state, got {result!r}"
        )
        assert preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
            "merge_base",
        ], f"expected the ordered questions, got {preparation.calls!r}"
        assert preparation.start_dirs == [start_cwd], (
            f"expected the start directory, got {preparation.start_dirs!r}"
        )
        assert preparation.fact_repos == [repo], (
            f"expected the resolved root, got {preparation.fact_repos!r}"
        )
        assert preparation.remote_names == [expected_remote], (
            f"expected the remote fallback {expected_remote!r}, got "
            f"{preparation.remote_names!r}"
        )
        assert preparation.always_fetch_values == [always_fetch], (
            f"expected the fetch policy, got {preparation.always_fetch_values!r}"
        )
        assert preparation.roots_asked == [repo, repo], (
            f"expected the resolved root for both questions, got "
            f"{preparation.roots_asked!r}"
        )
        assert operations.calls == ["changed_paths_since"], (
            f"expected one path question, got {operations.calls!r}"
        )
        assert operations.bases == [_PREPARATION_COMMIT], (
            f"expected the merge base, got {operations.bases!r}"
        )
        assert factory.roots == [repo], (
            f"expected the resolved root, got {factory.roots!r}"
        )
        captured = capsys.readouterr()
        assert captured.out == "", "preparation must not write standard output"
        assert captured.err == "", "a successful preparation is quiet"


_QUALITY_DRIVER = driver_mod.BuildDriver(
    "make",
    "/opt/tools/make",
    "Makefile",
    selection_reason="selected by the test",
)

_QUALITY_OPTIONS = state_mod.StopCheckOptions(
    always_fetch=True,
    max_out=4321,
    build_driver="make",
    config=Config(gate_pr_rebase=False),
    min_free_mb=77,
    temp_dirs=(Path("/captured/build"),),
    build_temp_dir=Path("/captured/build-temp"),
    environ={"PATH": "/captured/bin"},
    environment_home=Path("/captured/home"),
)

_QUALITY_STATE = state_mod.HookState(
    base_ref="origin/main",
    base_commit="abc1234",
    changed_files=("src/app.py",),
    untracked_files=("new.py",),
    fetched=True,
)


def _code_selection() -> state_mod.CategorySelection:
    """Return the categories and targets one Python change requests."""
    return quality_mod.select_categories(("src/app.py",))


class TestRunQualityChecksIfNeeded:
    """The quality wrapper threads its inputs and maps every result exactly."""

    def test_a_passing_evaluation_returns_the_updated_state(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The selected driver, limits and environment reach the stage."""
        selection = _code_selection()
        evaluation = state_mod.QualityEvaluation(
            categories=selection.categories,
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=selection.targets_requested,
            targets_present=selection.targets_requested,
            commands=(_command(),),
            worktree_may_have_changed=True,
        )
        observer = _RecordingObserver()
        request = execution_mod.BuildTargetRequest(_QUALITY_DRIVER, "code", ["lint"])

        with (
            mock.patch.object(
                pipeline_mod, "select_categories", return_value=selection
            ) as select_categories,
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ) as select_driver,
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ) as evaluate,
            mock.patch.object(
                pipeline_mod,
                "get_build_targets",
                return_value=enumerated({"check-fmt"}),
            ) as get_targets,
            mock.patch.object(
                pipeline_mod,
                "run_build_targets",
                return_value=_command(),
            ) as run_targets,
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )
            stage = evaluate.call_args.args[0]
            stage.enumerate_targets(REPO, _QUALITY_DRIVER)
            stage.run_commands(REPO, request, _QUALITY_OPTIONS.max_out)

        assert result == dataclasses.replace(
            _QUALITY_STATE, worktree_may_have_changed=True
        ), f"expected the updated state, got {result!r}"
        select_categories.assert_called_once_with(_QUALITY_STATE.changed_files)
        select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        evaluate.assert_called_once()
        assert evaluate.call_args.args[0] is stage
        assert evaluate.call_args.args[1] is selection
        assert isinstance(stage, quality_mod.QualityStage)
        assert stage.repo == REPO
        assert stage.driver == _QUALITY_DRIVER
        assert stage.max_out == _QUALITY_OPTIONS.max_out
        assert stage.observer is observer
        get_targets.assert_called_once_with(
            REPO,
            _QUALITY_DRIVER,
            environ=_QUALITY_OPTIONS.environ,
            home=_QUALITY_OPTIONS.environment_home,
        )
        run_targets.assert_called_once_with(
            REPO,
            request,
            _QUALITY_OPTIONS.max_out,
            environ=_QUALITY_OPTIONS.environ,
            home=_QUALITY_OPTIONS.environment_home,
        )
        assert observer.decisions == [
            ("quality_checks", "pass", "quality checks passed", None)
        ], f"expected one pass decision, got {observer.decisions!r}"
        assert observer.telemetry == [], (
            f"a pass emits no telemetry, got {observer.telemetry!r}"
        )
        captured = capsys.readouterr()
        assert captured.out == "", "the gate must not write standard output"
        assert captured.err == "", "a passing gate is quiet"

    def test_no_requested_targets_skips_before_driver_selection(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A file list without quality categories returns quietly."""
        state = state_mod.HookState(changed_files=("README.txt",))
        observer = _RecordingObserver()

        with mock.patch.object(pipeline_mod, "select_build_driver") as select_driver:
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result is None, f"expected no result, got {result!r}"
        select_driver.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no quality targets for changed files",
                None,
            )
        ], f"expected one skip decision, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected one skip telemetry record, got {observer.telemetry!r}"
        assert capsys.readouterr().out == ""

    def test_no_supported_driver_publishes_the_request_and_skips(self) -> None:
        """Automatic selection that finds nothing does not run a stage."""
        observer = _RecordingObserver()
        selection = _code_selection()

        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=None
            ) as select_driver,
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result is None, f"expected no result, got {result!r}"
        select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        evaluate.assert_not_called()
        assert observer.selections == [
            {
                "build_driver": "",
                "build_driver_reason": "",
                "targets_requested": list(selection.targets_requested),
                "targets_available": [],
                "targets_available_count": 0,
                "targets_skipped": [],
                "targets_run": [],
            }
        ], f"expected the requested-target publication, got {observer.selections!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no supported build driver available",
                None,
            )
        ], f"expected the driver skip, got {observer.decisions!r}"

    def test_a_driver_selection_error_becomes_a_blocking_report(self) -> None:
        """The selection failure keeps the requested targets and its detail."""
        observer = _RecordingObserver()
        selection = _code_selection()
        error = HookError("select_build_driver", "unsupported build driver: foo")

        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=error
            ) as select_driver,
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        expected = formatting_mod.quality_failure_decision(
            _QUALITY_STATE,
            state_mod.QualityReport(
                categories=selection.categories,
                targets_requested=selection.targets_requested,
                error=str(error),
            ),
        )
        assert result == expected, f"expected the complete block, got {result!r}"
        select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        evaluate.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "block",
                "could not select build driver",
                None,
            )
        ], f"expected the selection block, got {observer.decisions!r}"
        assert observer.blocks == ["could not select build driver"], (
            f"expected one block marker, got {observer.blocks!r}"
        )

    def test_the_real_selection_names_an_unsupported_driver(self) -> None:
        """The configured driver reaches the real selection policy unchanged."""
        options = dataclasses.replace(_QUALITY_OPTIONS, build_driver="foo")
        observer = _RecordingObserver()

        with mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate:
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.BlockingDecision), (
            f"expected a blocking decision, got {result!r}"
        )
        assert "Unsupported build driver 'foo'. Use auto, make, netsuke." in (
            result.reason
        ), f"expected the configured driver in the reason, got {result.reason!r}"
        evaluate.assert_not_called()

    def test_an_indeterminate_evaluation_allows_the_stop(self) -> None:
        """Disk exhaustion maps to the notice rather than a block."""
        observer = _RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            targets_present=("check-fmt",),
            commands=(
                _command(
                    exit_code=1,
                    cmd="/opt/tools/make check-fmt",
                    kind="code",
                    disk_exhausted=True,
                ),
            ),
            worktree_may_have_changed=True,
        )

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == state_mod.QualityStop(
            notice=formatting_mod.disk_exhaustion_notice(REPO, ("code",))
        ), f"expected the disk-exhaustion stop, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "disk exhausted during the quality checks",
                None,
            )
        ], f"expected the indeterminate skip, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected one skip telemetry record, got {observer.telemetry!r}"

    def test_a_failed_command_maps_to_the_blocking_decision(self) -> None:
        """A real target failure produces the rendered quality block."""
        observer = _RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("lint",),
            targets_present=("lint",),
            commands=(
                _command(
                    exit_code=2,
                    cmd="/opt/tools/make lint",
                    kind="code",
                ),
            ),
        )
        report = quality_mod.quality_report(evaluation)
        assert report is not None, "a failed command must produce a report"

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == formatting_mod.quality_failure_decision(
            _QUALITY_STATE, report
        ), f"expected the rendered quality block, got {result!r}"
        assert observer.decisions == [
            ("quality_checks", "block", "quality checks failed", None)
        ], f"expected one block decision, got {observer.decisions!r}"
        assert observer.blocks == ["quality checks failed"], (
            f"expected one block marker, got {observer.blocks!r}"
        )

    def test_an_enumeration_failure_maps_to_the_blocking_decision(self) -> None:
        """A target read failure is reported as an enumeration block."""
        observer = _RecordingObserver()
        error = HookError("get_make_targets", "permission denied")
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            error=error,
        )
        report = quality_mod.quality_report(evaluation)
        assert report is not None, "an enumeration failure must produce a report"

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == formatting_mod.quality_failure_decision(
            _QUALITY_STATE, report
        ), f"expected the rendered enumeration block, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "block",
                "could not enumerate build targets",
                None,
            )
        ], f"expected the enumeration block, got {observer.decisions!r}"

    def test_an_empty_run_returns_the_state_and_records_a_skip(self) -> None:
        """A driver that declares none of the requested targets ran nothing."""
        observer = _RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            targets_skipped=("check-fmt",),
            commands=(),
        )

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == dataclasses.replace(
            _QUALITY_STATE, worktree_may_have_changed=False
        ), f"expected the unchanged state, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no requested target is declared by the build driver",
                None,
            )
        ], f"expected the empty-run skip, got {observer.decisions!r}"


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
    git_facts=_preparation_facts(),
    fetched=True,
)

_BRANCH_OPTIONS = state_mod.StopCheckOptions(always_fetch=True, max_out=4321)


@dataclasses.dataclass(slots=True)
class _GateContext:
    """The prepared collaborators one branch-gate run received."""

    repository: FakeRepositoryOperations
    ports: branch_state_mod.BranchGatePorts
    upstream_source: mock.Mock


class TestRunBranchStateGates:
    """Gate precedence, argument threading and result propagation are exact."""

    @staticmethod
    def _run(  # ruff:ignore[too-many-arguments]  # one prepared value per gate.
        *,
        uncommitted: state_mod.BranchStateGateDecision,
        refresh: state_mod.BranchStateGateDecision
        | upstream_port_mod.UpstreamComparison,
        unpushed: state_mod.BranchStateGateDecision,
        rebase: state_mod.BlockingDecision | None = None,
        untracked: tuple[str, ...] | None = ("new.py",),
    ) -> tuple[
        state_mod.BlockingDecision | None,
        _RecordingObserver,
        mock.Mock,
        mock.Mock,
        mock.Mock,
        mock.Mock,
        _GateContext,
    ]:
        """Run the gates with the prepared decisions and record the calls."""
        observer = _RecordingObserver()
        repository = FakeRepositoryOperations()
        ports = gate_ports()
        upstream_source = mock.Mock(name="upstream_source")
        with (
            mock.patch.object(
                pipeline_mod,
                "uncommitted_changes_gate",
                return_value=uncommitted,
            ) as uncommitted_gate,
            mock.patch.object(
                pipeline_mod, "refresh_upstream_head", return_value=refresh
            ) as refresh_gate,
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=unpushed
            ) as unpushed_gate,
            mock.patch.object(
                pipeline_mod, "pr_rebase_gate", return_value=rebase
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
                untracked=untracked,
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
            uncommitted=block,
            refresh=_gate_decision("unpushed_commits", "pass"),
            unpushed=passed,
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
            uncommitted=passed,
            refresh=refresh_decision,
            unpushed=block,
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
                uncommitted=_gate_decision("uncommitted_changes", "pass"),
                refresh=comparison,
                unpushed=block,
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
            uncommitted=_gate_decision("uncommitted_changes", "pass"),
            refresh=comparison,
            unpushed=_gate_decision("unpushed_commits", "pass"),
            rebase=rebase_result,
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

    def test_a_clean_run_defaults_the_untracked_argument_to_none(self) -> None:
        """The caller may ask the uncommitted gate for a live worktree read."""
        comparison = upstream_port_mod.UpstreamComparison(
            remote="origin", branch="trunk", ahead=False
        )

        result, _observer, uncommitted, _refresh, _unpushed, rebase, context = (
            self._run(
                uncommitted=_gate_decision("uncommitted_changes", "pass"),
                refresh=comparison,
                unpushed=_gate_decision("unpushed_commits", "pass"),
                untracked=None,
            )
        )

        assert result is None, f"expected a clean run, got {result!r}"
        uncommitted.assert_called_once_with(
            context.repository,
            _BRANCH_OPTIONS,
            untracked=None,
        )
        rebase.assert_called_once()


_ORCH_START = Path("/start/checkout")
_ORCH_BASE_REF = "origin/trunk"
_ORCH_REPO = Path("/resolved/checkout")
_ORCH_FACTS = _preparation_facts("upstream")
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
    observer: _RecordingObserver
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


def _run_orchestration(  # ruff:ignore[too-many-locals]  # one local per captured boundary.
    preparation: object,
    *,
    quality: object = None,
    branch: object = None,
    emit_return: int = 0,
) -> _OrchestrationRun:
    """Run ``run_stop_checks`` with every stage boundary substituted."""
    observer = _RecordingObserver()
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
    with (
        mock.patch.object(
            pipeline_mod, "observer_for", return_value=observer
        ) as observer_for,
        mock.patch.object(
            pipeline_mod, "prepare_run_stop_checks", return_value=preparation
        ) as prepare,
        mock.patch.object(
            pipeline_mod,
            "run_quality_checks_if_needed",
            return_value=quality,
        ) as quality_gate,
        mock.patch.object(
            pipeline_mod, "run_branch_state_gates", return_value=branch
        ) as branch_gate,
        mock.patch.object(pipeline_mod, "observe_repository_facts") as observe_facts,
        mock.patch.object(
            pipeline_mod.output,
            "emit_blocking_decision",
            return_value=emit_return,
        ) as emit,
    ):
        rc = pipeline_mod.run_stop_checks(
            _ORCH_START,
            _ORCH_BASE_REF,
            _ORCH_OPTIONS,
            upstream_source_for,
            branch_gate_ports_for=ports_for,
            preparation_for=prepared,
            repository_facts_source=facts_source,
            repository_operations_for=operations_factory,
            invocation=invocation,
            warn=warnings.append,
        )
    return _OrchestrationRun(
        rc=rc,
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
    )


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


class TestProtectionFromAnswer:
    """The shared branch-protection rule both branch readers apply."""

    @pytest.mark.parametrize(
        ("branch", "error", "expected_protected", "expected_branch"),
        [
            ("main", None, True, "main"),
            ("feature", None, False, "feature"),
            (None, None, False, None),
            (None, HookError("current_branch", "git branch failed"), False, None),
        ],
        ids=("protected", "unprotected", "detached", "unreadable"),
    )
    def test_maps_one_branch_answer_to_a_protection_check(
        self,
        branch: str | None,
        error: HookError | None,
        expected_protected: bool,
        expected_branch: str | None,
    ) -> None:
        """Every answer shape becomes the check both gates decide from."""
        check = branch_gates_mod._protection_from_answer(branch, error, ("main",))

        assert check.is_protected is expected_protected, (
            f"expected is_protected={expected_protected} for {branch!r}"
        )
        assert check.branch == expected_branch, (
            f"expected branch {expected_branch!r} but got {check.branch!r}"
        )
        assert check.error is error, (
            "the branch read's error must pass through unchanged"
        )


class TestBranchStateGates:  # ruff:ignore[too-many-public-methods]  # one test per gate path is the point of the class.
    """Tests for uncommitted and unpushed gate decisions.

    The gates decide from the injected branch-state port, so these tests never
    patch a gate-module attribute and never reach Git. The unpushed cases drive
    the real upstream adapter with its transport functions patched, which is
    the one command step the gate deliberately delegates.
    """

    def _state_with_upstream(
        self,
        upstream_ref: str | None,
        *,
        upstream: tuple[str | None, str | None] | None = None,
        upstream_error: HookError | None = None,
        branch: str | None = "feature",
    ) -> state_mod.HookState:
        """Return hook state with the requested upstream facts.

        ``branch`` is the branch the facts were collected on. It matches the
        branch-state port's answer unless a test says otherwise, so the
        snapshot describes the checked-out branch by default.
        """
        if upstream is None:
            upstream = (
                _split_upstream_ref(upstream_ref) if upstream_ref else (None, None)
            )
        upstream_remote, upstream_branch = upstream
        return state_mod.HookState(
            git_facts=GitFacts(
                primary_remote="origin",
                upstream_ref=upstream_ref,
                pr_base_local_ref=None,
                local_base_commit=None,
                three_way_merge_is_configured=False,
                upstream_remote=upstream_remote,
                upstream_branch=upstream_branch,
                upstream_merge_ref=(
                    f"refs/heads/{upstream_branch}"
                    if upstream_branch is not None
                    else None
                ),
                upstream_error=upstream_error,
                branch=branch,
            )
        )

    def test_uncommitted_changes_gate_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Dirty working tree emits the uncommitted template."""
        repository = FakeRepositoryOperations(dirty=True)

        decision = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )
        _emit_gate(decision)

        payload = json.loads(capsys.readouterr().out)
        assert decision.should_block is True
        assert payload["decision"] == "block"
        assert "Please commit outstanding changes" in payload["reason"]
        assert repository.calls == ["current_branch", "has_uncommitted_work"], (
            "the gate must ask the port for the branch, then for dirtiness,"
            f" but asked {repository.calls!r}"
        )

    def test_uncommitted_changes_gate_forwards_the_untracked_snapshot(self) -> None:
        """A supplied discovery snapshot reaches the repository port verbatim."""
        repository = FakeRepositoryOperations(dirty=False)

        decision = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            untracked=("new.py",),
        )

        assert decision.outcome == "pass"
        assert repository.untracked_arguments == [("new.py",)], (
            "the gate must pass the snapshot through, got "
            f"{repository.untracked_arguments!r}"
        )

    def test_uncommitted_changes_gate_passes_a_clean_tree(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A clean tree passes and says so without emitting a payload."""
        repository = FakeRepositoryOperations(dirty=False)

        decision = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )

        assert decision.outcome == "pass"
        assert decision.reason == "working tree clean"
        assert decision.error is None
        assert capsys.readouterr().out == ""

    def test_uncommitted_changes_gate_blocks_on_detached_head(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A detached HEAD is unprotected, so dirty work still blocks."""
        decision = branch_gates_mod.uncommitted_changes_gate(
            FakeRepositoryOperations(branch=None, dirty=True),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )
        _emit_gate(decision)

        payload = json.loads(capsys.readouterr().out)
        assert decision.should_block is True
        assert payload["decision"] == "block"

    def test_uncommitted_changes_gate_skips_protected_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Protected local branches are not prompted for direct commits."""
        repository = FakeRepositoryOperations(branch="main")

        blocked = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )

        assert blocked.should_block is False
        assert blocked.outcome == "skip"
        assert blocked.matched_branch == "main"
        assert "has_uncommitted_work" not in repository.calls, (
            "a protected branch must not be asked about dirtiness"
        )
        assert capsys.readouterr().out == ""

    def test_uncommitted_changes_gate_asks_nothing_when_disabled(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A disabled gate returns before it asks the repository anything."""
        repository = FakeRepositoryOperations(dirty=True)
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_uncommitted_changes=False),
        )

        decision = branch_gates_mod.uncommitted_changes_gate(repository, options)

        assert decision.outcome == "skip"
        assert decision.reason == "gate disabled by configuration"
        assert repository.calls == [], (
            f"a disabled gate must ask no question, but asked {repository.calls!r}"
        )
        assert capsys.readouterr().out == ""

    def test_uncommitted_changes_gate_reports_a_branch_read_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unreadable branch passes with the error rather than blocking."""
        error = HookError("current_branch", "git branch failed")
        repository = FakeRepositoryOperations(branch_error=error)

        decision = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )

        assert decision.outcome == "pass"
        assert decision.error is error
        assert decision.reason == "git error"
        assert "has_uncommitted_work" not in repository.calls, (
            "an unreadable branch must settle the gate before the dirty query"
        )
        assert capsys.readouterr().out == ""

    def test_uncommitted_changes_gate_reports_a_dirty_read_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unreadable tree passes with the error and never guesses clean."""
        error = HookError("has_uncommitted_work", "git status failed")
        repository = FakeRepositoryOperations(dirty=None, dirty_error=error)

        decision = branch_gates_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )

        assert decision.outcome == "pass"
        assert decision.error is error
        assert decision.reason == "git error"
        assert capsys.readouterr().out == ""

    def test_unpushed_commits_gate_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Ahead branch emits the unpushed template."""
        state = self._state_with_upstream("origin/feature")
        with (
            mock.patch.object(
                upstream_mod, "remote_names", return_value=(["origin"], None)
            ),
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=("upstream-head", None),
            ),
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ),
        ):
            refresh = _refresh_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
            decision = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the gate must decide from a refreshed comparison"
            )
            _emit_unpushed(refresh)
        payload = json.loads(capsys.readouterr().out)
        assert decision.should_block is True
        assert payload["decision"] == "block"
        assert "origin/feature" in payload["reason"]

    def test_unpushed_commits_gate_skips_protected_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Protected local branches are not prompted for direct pushes."""
        state = self._state_with_upstream("origin/main")
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            blocked = _decide_unpushed(
                state,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                branch_state=FakeBranchState(branch="main"),
            )

        assert blocked.should_block is False
        assert blocked.outcome == "skip"
        assert blocked.matched_branch == "main"
        assert blocked.match_kind == "local"
        unpushed.assert_not_called()
        assert capsys.readouterr().out == ""

    def test_unpushed_commits_gate_skips_protected_local_with_unprotected_upstream(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Protected local branches skip even when the upstream is unprotected."""
        state = self._state_with_upstream("origin/feature")
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            decision = _decide_unpushed(
                state,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                branch_state=FakeBranchState(branch="main"),
            )

        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.matched_branch == "main"
        assert decision.match_kind == "local"
        unpushed.assert_not_called()
        assert capsys.readouterr().out == ""

    def test_unpushed_commits_gate_skips_protected_tracked_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Protected upstream branch names are not prompted for direct pushes."""
        state = self._state_with_upstream("origin/main", upstream=("origin", "main"))
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            blocked = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        assert blocked.should_block is False
        assert blocked.outcome == "skip"
        assert blocked.matched_branch == "main"
        assert blocked.match_kind == "upstream"
        unpushed.assert_not_called()
        assert capsys.readouterr().out == ""

    def test_unpushed_commits_gate_skips_protected_slash_remote_upstream(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A slash-containing remote still resolves a protected upstream."""
        state = self._state_with_upstream(
            "team/fork/main", upstream=("team/fork", "main")
        )
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.matched_branch == "main"
        assert decision.match_kind == "upstream"
        unpushed.assert_not_called()
        assert capsys.readouterr().out == ""

    def test_a_repointed_upstream_is_not_skipped_as_protected(self) -> None:
        """A branch that now tracks something unprotected is checked.

        The snapshot recorded a protected upstream, but the checkout was
        re-pointed at another branch after collection. Skipping on the
        snapshot would leave the new upstream's pending commits unchecked.
        """
        state = self._state_with_upstream("origin/main", upstream=("origin", "main"))
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(protected_branches=("main",)),
        )
        moved = FakeBranchState(
            branch="feature",
            live_upstream_ref="origin/topic",
            ancestor=False,
        )
        with mock.patch.object(
            upstream_mod, "has_unpushed_commits", return_value=(False, None)
        ) as ahead:
            decision = _decide_unpushed(state, options, branch_state=moved)

        ahead.assert_called_once()
        assert decision.outcome == "pass", (
            f"the gate must decide normally, got {decision.outcome!r}"
        )

    def test_unpushed_commits_gate_blocks_unprotected_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Unprotected local branches keep the existing unpushed prompt."""
        state = self._state_with_upstream("origin/feature")
        with (
            mock.patch.object(
                upstream_mod, "remote_names", return_value=(["origin"], None)
            ),
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=("upstream-head", None),
            ),
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ),
        ):
            refresh = _refresh_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
            blocked = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the gate must decide from a refreshed comparison"
            )
            _emit_unpushed(refresh)

        payload = json.loads(capsys.readouterr().out)
        assert blocked.should_block is True
        assert payload["decision"] == "block"
        assert "origin/feature" in payload["reason"]

    def test_unpushed_commits_gate_blocks_with_url_upstream(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A URL-valued upstream is resolved and still blocks when ahead."""
        state = self._state_with_upstream(
            None,
            upstream=(URL_UPSTREAM, "feature"),
        )
        with (
            mock.patch.object(
                upstream_mod, "remote_names", return_value=(["origin"], None)
            ),
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=("remote-head", None),
            ) as fetch,
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ),
        ):
            refresh = _refresh_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
            decision = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the gate must decide from a refreshed comparison"
            )
            _emit_unpushed(refresh)

        fetch.assert_called_once_with(
            REPO,
            URL_UPSTREAM,
            "refs/heads/feature",
            options=upstream_mod.FetchOptions(on_warning=_no_warnings, timeout=10.0),
        )
        payload = json.loads(capsys.readouterr().out)
        assert decision.should_block is True
        assert f"feature on {URL_UPSTREAM}" in payload["reason"]

    def test_unpushed_commits_gate_redacts_url_credentials(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A tokenised upstream URL never reaches the block payload."""
        remote = "https://user:secret@example.invalid/hub.git"
        state = self._state_with_upstream(None, upstream=(remote, "feature"))
        with (
            mock.patch.object(
                upstream_mod, "remote_names", return_value=(["origin"], None)
            ),
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=("remote-head", None),
            ),
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ),
        ):
            refresh = _refresh_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
            decision = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the gate must decide from a refreshed comparison"
            )
            _emit_unpushed(refresh)

        payload = json.loads(capsys.readouterr().out)
        assert decision.should_block is True
        assert "secret" not in payload["reason"]
        assert "feature on https://example.invalid/hub.git" in payload["reason"]

    def test_unpushed_commits_gate_passes_when_remote_matches_head(self) -> None:
        """A refreshed remote head that matches HEAD is not a false block."""
        state = self._state_with_upstream("origin/feature")
        with (
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=("remote-head", None),
            ),
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(False, None)
            ) as ahead,
        ):
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        ahead.assert_called_once_with(REPO, "remote-head")
        assert decision.should_block is False
        assert decision.outcome == "pass"

    def test_unpushed_commits_gate_fails_open_when_remote_unverifiable(
        self,
    ) -> None:
        """An unreachable remote passes with a warning, not a block."""
        observer = _RecordingObserver()
        state = self._state_with_upstream("origin/feature")
        with (
            mock.patch.object(
                upstream_mod,
                "fetch_upstream_head",
                return_value=(
                    None,
                    HookError(
                        "fetch_upstream_head",
                        "git fetch origin feature failed: offline",
                    ),
                ),
            ),
            mock.patch.object(upstream_mod, "has_unpushed_commits") as ahead,
        ):
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
        observation_mod.record_gate_decision(observer, decision)

        ahead.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "pass"
        assert decision.error is not None
        assert decision.error.message == "git fetch origin feature failed: offline"
        assert any(
            "could not verify the upstream" in warning for warning in observer.warnings
        ), f"expected the gate warning, got {observer.warnings!r}"
        assert observer.decisions == [
            ("unpushed_commits", "pass", "git error", str(decision.error))
        ]

    def test_unpushed_commits_gate_uses_local_ref_when_refresh_disabled(
        self,
    ) -> None:
        """The opt-out compares against the local remote-tracking ref."""
        state = self._state_with_upstream("origin/feature")
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(unpushed_commits_refresh_upstream=False),
        )
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ) as ahead,
        ):
            decision = _decide_unpushed(state, options)

        fetch.assert_not_called()
        ahead.assert_called_once_with(REPO, "origin/feature")
        assert decision.should_block is True

    def test_unpushed_commits_gate_reports_upstream_resolution_error(
        self,
    ) -> None:
        """An unreadable upstream config passes with a warning."""
        observer = _RecordingObserver()
        state = self._state_with_upstream(
            None,
            upstream_error=HookError(
                "resolve_upstream",
                "git config --get branch.feature.remote failed",
            ),
        )
        with mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
        observation_mod.record_gate_decision(observer, decision)

        fetch.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "pass"
        assert decision.error is not None
        assert decision.error.message == "git config --get branch.feature.remote failed"
        assert any(
            "could not resolve the upstream" in warning for warning in observer.warnings
        ), f"expected the gate warning, got {observer.warnings!r}"

    def test_unpushed_commits_gate_skips_without_upstream(self) -> None:
        """A branch with no configured upstream skips the check.

        The users' guide documents an unconfigured upstream as a skipped
        check, so the durable record must not claim a verified pass.
        """
        state = self._state_with_upstream(None)
        with mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        fetch.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "skip", (
            f"an unconfigured upstream must be a skipped check, got {decision!r}"
        )
        assert decision.reason == "no upstream configured"

    @pytest.mark.parametrize(
        "upstream",
        [("origin", None), (None, "feature")],
        ids=["no-branch", "no-remote"],
    )
    def test_unpushed_commits_gate_skips_a_partial_upstream(
        self, upstream: tuple[str | None, str | None]
    ) -> None:
        """A remote or branch missing from the facts skips without a block."""
        state = self._state_with_upstream("origin/feature", upstream=upstream)
        with mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        fetch.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.reason == "no upstream configured"

    def test_unpushed_commits_gate_skips_when_facts_are_missing(self) -> None:
        """A failed fact collection leaves the gate skipped, never blocked."""
        state = state_mod.HookState(git_facts=None)
        with mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )

        fetch.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.reason == "no upstream configured"

    def test_unpushed_commits_gate_skips_when_the_refresh_has_no_comparison(
        self,
    ) -> None:
        """A port that reports no upstream skips rather than claiming a pass."""
        state = self._state_with_upstream("origin/feature")

        class _NoUpstream:
            """Port reporting that the branch has no configured upstream."""

            def refresh_comparison(self) -> None:
                """Return no comparison."""

        decision = _decide_unpushed(
            state,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            source=typ.cast("upstream_port_mod.UpstreamHeadSource", _NoUpstream()),
        )

        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.reason == "no upstream configured"

    def test_unpushed_commits_gate_uses_local_upstream_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``.`` remote names a local branch that is already authoritative."""
        state = self._state_with_upstream(None, upstream=(".", "integration"))
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(
                upstream_mod, "has_unpushed_commits", return_value=(True, None)
            ) as ahead,
        ):
            refresh = _refresh_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
            decision = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the gate must decide from a refreshed comparison"
            )
            _emit_unpushed(refresh)

        payload = json.loads(capsys.readouterr().out)
        fetch.assert_not_called()
        ahead.assert_called_once_with(REPO, "refs/heads/integration")
        assert decision.should_block is True
        assert "integration" in payload["reason"]

    def test_protected_branch_skips_are_recorded(self) -> None:
        """Protected branch skips record bounded branch-state telemetry."""
        observer = _RecordingObserver()
        state = self._state_with_upstream("origin/main", upstream=("origin", "main"))
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            decision = _decide_unpushed(
                state, state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
            )
        observation_mod.record_gate_decision(observer, decision)

        assert decision.outcome == "skip"
        unpushed.assert_not_called()
        telemetry = dict(observer.telemetry)
        assert telemetry["branch_state_gate_skip"] == {
            "gate": "unpushed_commits",
            "outcome": "skip",
            "matched_branch": "main",
            "match_kind": "upstream",
        }

    @given(PROTECTED_BRANCH_SET_STRATEGY)
    def test_unpushed_gate_never_checks_ahead_for_protected_local_branch(
        self, branch_case: tuple[str, tuple[str, ...]]
    ) -> None:
        """Protected local branches never reach the ahead-of-upstream query."""
        protected_branch, protected_branches = branch_case
        state = self._state_with_upstream("origin/feature")
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(protected_branches=protected_branches),
        )
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            decision = _decide_unpushed(
                state, options, branch_state=FakeBranchState(branch=protected_branch)
            )

        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.matched_branch == protected_branch
        assert decision.match_kind == "local"
        unpushed.assert_not_called()

    @given(PROTECTED_BRANCH_SET_STRATEGY, REMOTE_NAME_STRATEGY)
    def test_unpushed_gate_never_checks_ahead_for_protected_upstream_branch(
        self, branch_case: tuple[str, tuple[str, ...]], remote: str
    ) -> None:
        """Protected upstream branches never reach the ahead-of-upstream query."""
        protected_branch, protected_branches = branch_case
        state = self._state_with_upstream(
            f"{remote}/{protected_branch}",
            upstream=(remote, protected_branch),
            branch="topic",
        )
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(protected_branches=protected_branches),
        )
        with mock.patch.object(upstream_mod, "has_unpushed_commits") as unpushed:
            decision = _decide_unpushed(
                state,
                options,
                branch_state=FakeBranchState(
                    branch="topic",
                    # The live upstream still matches the snapshot, so this test
                    # exercises the protection skip rather than a re-point.
                    live_upstream_ref=(
                        state.git_facts.upstream_ref if state.git_facts else None
                    ),
                ),
            )

        assert decision.should_block is False
        assert decision.outcome == "skip"
        assert decision.matched_branch == protected_branch
        assert decision.match_kind == "upstream"
        unpushed.assert_not_called()


class TestUnpushedSnapshotBinding:
    """The protected-upstream skip is bound to the snapshot's own branch."""

    @staticmethod
    def _state(*, branch: str | None) -> state_mod.HookState:
        """Return state whose configured upstream ``main`` is protected."""
        return state_mod.HookState(
            git_facts=GitFacts(
                primary_remote="origin",
                upstream_ref="origin/main",
                pr_base_local_ref=None,
                local_base_commit=None,
                three_way_merge_is_configured=False,
                upstream_remote="origin",
                upstream_branch="main",
                upstream_merge_ref="refs/heads/main",
                branch=branch,
            )
        )

    @staticmethod
    def _decide_while_checked_out(
        branch: str | None,
    ) -> tuple[pipeline_mod.BranchStateGateDecision, _FakeUpstreamSource]:
        """Decide the gate on ``topic`` from a snapshot collected on ``branch``."""
        source = _FakeUpstreamSource(_comparison("origin", "main", ahead=True))
        decision = _decide_unpushed(
            TestUnpushedSnapshotBinding._state(branch=branch),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            source,
            branch_state=FakeBranchState(branch="topic"),
        )
        return decision, source

    def test_a_snapshot_from_another_branch_is_not_applied(self) -> None:
        """A stale snapshot cannot lend ``topic`` its protection.

        The snapshot describes a checkout of ``release`` whose upstream is the
        protected ``main``, while ``topic`` is checked out now. Applying that
        protection would leave ``topic``'s unpushed commits unchecked, so the
        gate compares instead of skipping.
        """
        decision, source = self._decide_while_checked_out("release")

        assert source.calls == 1, "the gate must compare rather than skip"
        assert decision.match_kind is None, (
            f"the stale upstream protection must not be applied: {decision!r}"
        )
        assert decision.outcome == "block"

    def test_a_snapshot_without_a_branch_is_not_applied(self) -> None:
        """An unattributed upstream cannot protect the checked-out branch."""
        decision, source = self._decide_while_checked_out(None)

        assert source.calls == 1, "the gate must compare rather than skip"
        assert decision.match_kind is None, (
            f"an unattributed upstream must not protect the branch: {decision!r}"
        )
        assert decision.outcome == "block"

    def test_a_snapshot_for_the_checked_out_branch_still_skips(self) -> None:
        """A snapshot that names ``topic`` still applies its protection."""
        decision, source = self._decide_while_checked_out("topic")

        assert source.calls == 0, "a bound protected upstream must skip the gate"
        assert decision.outcome == "skip"
        assert decision.matched_branch == "main"
        assert decision.match_kind == "upstream"


class TestUnpushedUpstreamOptOut:
    """Opting out of upstream refresh can only use a local ref."""

    def test_url_upstream_with_refresh_disabled_passes(self) -> None:
        """A URL upstream has no local ref, so the gate fails open."""
        observer = _RecordingObserver()
        state = state_mod.HookState(
            git_facts=GitFacts(
                primary_remote="origin",
                upstream_ref=None,
                pr_base_local_ref=None,
                local_base_commit=None,
                three_way_merge_is_configured=False,
                upstream_remote=URL_UPSTREAM,
                upstream_branch="feature",
                upstream_merge_ref="refs/heads/feature",
            )
        )
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(unpushed_commits_refresh_upstream=False),
        )
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(upstream_mod, "has_unpushed_commits") as ahead,
        ):
            decision = _decide_unpushed(state, options)
        observation_mod.record_gate_decision(observer, decision)

        fetch.assert_not_called()
        ahead.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "pass"
        assert decision.error is not None
        assert decision.error.message == (
            "upstream refresh is disabled and the upstream is not a local ref"
        )
        assert any(
            "could not verify the upstream" in warning for warning in observer.warnings
        ), f"expected the gate warning, got {observer.warnings!r}"


def _comparison(  # noqa: PLR0913 - mirrors the value object it builds
    remote: str,
    branch: str,
    *,
    names: tuple[str, ...] | None = (),
    ahead: bool | None = None,
    error: HookError | None = None,
) -> upstream_port_mod.UpstreamComparison:
    """Build a prepared comparison for the pure decision tests."""
    return upstream_port_mod.UpstreamComparison(
        remote=remote,
        branch=branch,
        remote_names=names,
        ahead=ahead,
        error=error,
    )


class TestUpstreamLabel:
    """The upstream label is a pure rendering of prepared comparison fields."""

    @pytest.mark.parametrize(
        ("comparison", "expected"),
        [
            (
                _comparison("origin", "feature", names=("origin", "upstream")),
                "origin/feature",
            ),
            # A failed remote-name read degrades to the URL form.
            (_comparison("origin", "feature", names=None), "feature on origin"),
            (
                _comparison(URL_UPSTREAM, "feature", names=("origin",)),
                f"feature on {URL_UPSTREAM}",
            ),
            (
                _comparison(
                    "https://user:secret@example.invalid/hub.git",
                    "feature",
                    names=None,
                ),
                "feature on https://example.invalid/hub.git",
            ),
            (_comparison(".", "integration"), "integration"),
            # A malformed URL cannot be rendered safely, so only the branch is
            # shown; no part of the credential-bearing value may reach a
            # payload or a warning.
            (
                _comparison(
                    "https://user:p/ss@example.invalid/hub.git", "feature", names=()
                ),
                "feature",
            ),
        ],
        ids=[
            "remote-name",
            "names-unread",
            "url",
            "url-userinfo",
            "local",
            "malformed-url",
        ],
    )
    def test_renders_prepared_inputs_without_io(
        self, comparison: upstream_port_mod.UpstreamComparison, expected: str
    ) -> None:
        """The label never runs Git, however the remote is spelled."""
        with (
            mock.patch.object(upstream_mod, "run") as run,
            mock.patch.object(upstream_mod, "remote_names") as read_names,
        ):
            label = formatting_mod.upstream_label(comparison)

        run.assert_not_called()
        read_names.assert_not_called()
        assert label == expected


class TestUnpushedDecisionSeam:
    """The unpushed decision is a pure mapping from refreshed state."""

    def test_prepared_comparison_blocks_without_collecting_again(self) -> None:
        """A prepared comparison blocks without a fetch or a second comparison."""
        refresh = _comparison("origin", "feature", names=("origin",), ahead=True)
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(upstream_mod, "has_unpushed_commits") as ahead,
        ):
            decision = branch_gates_mod.unpushed_commits_gate(refresh)

        fetch.assert_not_called()
        ahead.assert_not_called()
        assert decision.should_block is True
        assert decision.payload is None, "the decision must not render a payload"
        assert decision.error is None

    def test_prepared_comparison_passes_without_collecting_again(self) -> None:
        """A prepared comparison with no unpushed commits passes."""
        refresh = _comparison("origin", "feature", names=("origin",), ahead=False)
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(upstream_mod, "has_unpushed_commits") as ahead,
        ):
            decision = branch_gates_mod.unpushed_commits_gate(refresh)

        fetch.assert_not_called()
        ahead.assert_not_called()
        assert decision.should_block is False
        assert decision.outcome == "pass"

    def test_the_gate_never_calls_the_port(self) -> None:
        """The decision takes a value, so it cannot trigger transport work."""
        source = _FakeUpstreamSource(
            _comparison("origin", "feature", names=("origin",), ahead=True)
        )
        decision = branch_gates_mod.unpushed_commits_gate(
            _comparison("origin", "feature")
        )

        assert source.calls == 0, "constructing the decision must not read the port"
        assert decision.should_block is False

    def test_emits_the_block_from_the_prepared_comparison(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The emitter renders the same comparison the gate decided from."""
        _emit_unpushed(_comparison("origin", "feature", names=("origin",), ahead=True))

        payload = json.loads(capsys.readouterr().out)
        assert payload["decision"] == "block"
        assert "origin/feature" in payload["reason"]

    def test_a_malformed_credential_url_reaches_no_payload(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unrenderable URL is replaced by the branch name alone."""
        _emit_unpushed(
            _comparison(
                "https://user:p/ss@example.invalid/hub.git", "feature", names=()
            )
        )

        payload = json.loads(capsys.readouterr().out)
        assert "ss@" not in payload["reason"], (
            "no part of the configured URL may survive an unsafe render"
        )
        assert "`feature`" in payload["reason"]


class _FakeUpstreamSource:
    """Stand-in upstream port that records whether it was consulted."""

    def __init__(self, comparison: upstream_port_mod.UpstreamComparison | None) -> None:
        """Serve ``comparison`` and start the consultation counter at zero."""
        self._comparison = comparison
        self.calls = 0

    def refresh_comparison(self) -> upstream_port_mod.UpstreamComparison | None:
        """Return the prepared comparison and count the read."""
        self.calls += 1
        return self._comparison


class TestUnpushedUpstreamPort:
    """The gate decides from an injected port without Git or the network."""

    @staticmethod
    def _state(
        remote: str | None, branch: str | None, upstream_ref: str | None = None
    ) -> state_mod.HookState:
        """Return hook state whose upstream facts describe the given target."""
        return state_mod.HookState(
            git_facts=GitFacts(
                primary_remote="origin",
                upstream_ref=upstream_ref,
                pr_base_local_ref=None,
                local_base_commit=None,
                three_way_merge_is_configured=False,
                upstream_remote=remote,
                upstream_branch=branch,
                upstream_merge_ref=(
                    f"refs/heads/{branch}" if branch is not None else None
                ),
            )
        )

    def test_prepared_block_is_decided_from_the_port(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An ahead comparison blocks without any Git call."""
        source = _FakeUpstreamSource(
            _comparison("origin", "feature", names=("origin",), ahead=True)
        )
        with (
            mock.patch.object(upstream_mod, "fetch_upstream_head") as fetch,
            mock.patch.object(upstream_mod, "has_unpushed_commits") as ahead,
        ):
            refresh = _refresh_unpushed(
                self._state("origin", "feature", "origin/feature"),
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                source,
            )
            decision = branch_gates_mod.unpushed_commits_gate(refresh)
            assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
                "the port must supply the comparison the gate decides from"
            )
            _emit_unpushed(refresh)

        fetch.assert_not_called()
        ahead.assert_not_called()
        assert source.calls == 1
        assert decision.should_block is True
        payload = json.loads(capsys.readouterr().out)
        assert "origin/feature" in payload["reason"]

    def test_unavailable_comparison_passes_and_is_reported(self) -> None:
        """An unverifiable upstream passes with the port's error."""
        observer = _RecordingObserver()
        source = _FakeUpstreamSource(
            _comparison(
                "origin",
                "feature",
                names=("origin",),
                ahead=None,
                error=HookError(
                    "fetch_upstream_head",
                    "git fetch origin feature failed: offline",
                ),
            )
        )
        decision = _decide_unpushed(
            self._state("origin", "feature", "origin/feature"),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            source,
        )
        observation_mod.record_gate_decision(observer, decision)

        assert decision.should_block is False
        assert decision.outcome == "pass"
        assert decision.error is not None
        assert decision.error.message == "git fetch origin feature failed: offline"
        assert any(
            "could not verify the upstream origin/feature" in warning
            for warning in observer.warnings
        ), f"expected the port error warning, got {observer.warnings!r}"

    def test_local_upstream_comparison_passes(self) -> None:
        """A local upstream comparison passes when nothing is ahead."""
        source = _FakeUpstreamSource(_comparison(".", "integration", ahead=False))
        decision = _decide_unpushed(
            self._state(".", "integration"),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            source,
        )

        assert decision.should_block is False
        assert decision.outcome == "pass"

    def test_disabled_gate_skips_without_consulting_the_port(self) -> None:
        """The gate opt-out returns a skip and never reads the port."""
        source = _FakeUpstreamSource(
            _comparison("origin", "feature", names=("origin",), ahead=True)
        )
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_unpushed_commits=False),
        )
        decision = _decide_unpushed(
            self._state("origin", "feature", "origin/feature"), options, source
        )

        assert source.calls == 0
        assert decision.outcome == "skip"


class _ModuleImportCollector(ast.NodeVisitor):
    """Collect imports made outside function and class bodies.

    Imports inside an ``if TYPE_CHECKING:`` block or another module-level
    conditional still describe the module's import graph, while a deliberately
    deferred import inside a function does not. A ``from package import
    member`` statement imports a module as well as a name, and a relative
    import names the same module as its absolute form, so both are recorded
    under the qualified name a boundary assertion can recognise.
    """

    def __init__(self, package: str) -> None:
        """Record imports relative to ``package``."""
        self.package = package
        self.imported: set[str] = set()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Skip a function body's deferred imports."""

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Skip a coroutine body's deferred imports."""

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Skip a class body, which holds no module-level imports."""

    def visit_Import(self, node: ast.Import) -> None:
        """Record a plain ``import`` statement."""
        self.imported.update(alias.name for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Record the module and members named by a ``from`` import."""
        module = self._resolve(node.module, node.level)
        if module is None:
            return
        self.imported.add(module)
        self.imported.update(f"{module}.{alias.name}" for alias in node.names)

    def _resolve(self, module: str | None, level: int) -> str | None:
        """Resolve a possibly relative module name against the package."""
        if level == 0:
            return module
        parts = self.package.split(".") if self.package else []
        parents = level - 1
        if parents > len(parts):
            return None
        base = parts[: len(parts) - parents]
        if module:
            base = [*base, module]
        return ".".join(base) or None


class TestUpstreamPortBoundary:
    """The domain-facing port stays independent of the Git adapter."""

    @staticmethod
    def _module_imports(module: object) -> set[str]:
        """Return the modules imported outside function bodies by ``module``."""
        module_file = getattr(module, "__file__", None)
        package = getattr(module, "__package__", "")
        assert isinstance(module_file, str), "the module must be a source module"
        assert isinstance(package, str), "the module must declare a package"
        tree = ast.parse(Path(module_file).read_text(encoding="utf-8"))
        collector = _ModuleImportCollector(package)
        collector.visit(tree)
        return collector.imported

    @staticmethod
    def _functions_calling(module: object, attribute: str) -> set[str]:
        """Return the top-level functions that reference ``attribute``."""
        module_file = getattr(module, "__file__", None)
        assert isinstance(module_file, str), "the module must be a source module"
        tree = ast.parse(Path(module_file).read_text(encoding="utf-8"))
        return {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(
                isinstance(sub, ast.Attribute) and sub.attr == attribute
                for sub in ast.walk(node)
            )
        }

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            (
                "import post_turn_quality_stop_hook.upstream",
                {"post_turn_quality_stop_hook.upstream"},
            ),
            (
                "from post_turn_quality_stop_hook import upstream",
                {
                    "post_turn_quality_stop_hook",
                    "post_turn_quality_stop_hook.upstream",
                },
            ),
            (
                "from . import upstream",
                {
                    "post_turn_quality_stop_hook",
                    "post_turn_quality_stop_hook.upstream",
                },
            ),
            (
                "from .upstream import GitUpstreamHeadSource",
                {
                    "post_turn_quality_stop_hook.upstream",
                    "post_turn_quality_stop_hook.upstream.GitUpstreamHeadSource",
                },
            ),
        ],
        ids=["module", "package-member", "relative-member", "relative-module"],
    )
    def test_records_every_import_form_under_its_qualified_name(
        self, source: str, expected: set[str]
    ) -> None:
        """Each spelling of the same dependency is visible to the boundary."""
        collector = _ModuleImportCollector("post_turn_quality_stop_hook")

        collector.visit(ast.parse(source))

        assert collector.imported == expected

    def test_function_body_imports_are_ignored(self) -> None:
        """A deferred import inside a function is not a module-scope import."""
        collector = _ModuleImportCollector("post_turn_quality_stop_hook")

        collector.visit(
            ast.parse(
                "def load():\n    from post_turn_quality_stop_hook import upstream\n"
            )
        )

        assert collector.imported == set()

    def test_port_module_imports_no_adapter_or_transport_module(self) -> None:
        """The port depends on no Git, process, or redaction module."""
        banned = {
            "post_turn_quality_stop_hook.git",
            "post_turn_quality_stop_hook.process",
            "post_turn_quality_stop_hook.redaction",
            "post_turn_quality_stop_hook.upstream",
            "subprocess",
        }

        assert not self._module_imports(upstream_port_mod) & banned

    def test_repository_port_imports_no_adapter_or_transport_module(self) -> None:
        """The repository port depends on no Git, subprocess, or adapter."""
        banned = {
            "post_turn_quality_stop_hook.git",
            "post_turn_quality_stop_hook.repository_git",
            "post_turn_quality_stop_hook.process",
            "post_turn_quality_stop_hook.redaction",
            "subprocess",
        }

        assert not self._module_imports(repository_port_mod) & banned, (
            "the repository port must stay free of the adapter it abstracts"
        )

    def test_the_gate_module_imports_ports_but_no_adapter(self) -> None:
        """The decision path imports no Git, GitHub, driver, or formatting unit."""
        imported = self._module_imports(branch_gates_mod)
        banned = {
            "post_turn_quality_stop_hook.git",
            "post_turn_quality_stop_hook.git_facts",
            "post_turn_quality_stop_hook.github",
            "post_turn_quality_stop_hook.driver",
            "post_turn_quality_stop_hook.formatting",
            "post_turn_quality_stop_hook.templates",
            "post_turn_quality_stop_hook.upstream",
            "subprocess",
        }

        assert not imported & banned, (
            f"the gate module must import only ports, but reached {imported & banned!r}"
        )
        assert "post_turn_quality_stop_hook.branch_state_port" in imported
        assert "post_turn_quality_stop_hook.repository_port" in imported
        assert "post_turn_quality_stop_hook.upstream_label" in imported

    def test_the_composition_root_is_where_the_adapter_is_imported(self) -> None:
        """The entry point, not the pipeline, builds the Git adapter."""
        imported = self._module_imports(hook_mod)

        assert "post_turn_quality_stop_hook.upstream" in imported

    def test_the_pipeline_imports_ports_but_no_git_adapter(self) -> None:
        """The orchestrator names the ports preparation and the gates use.

        Importing a concrete Git adapter here would put repository access back
        into the decision path, which is what the preparation and repository
        ports exist to prevent.
        """
        imported = self._module_imports(pipeline_mod)
        banned = {
            "post_turn_quality_stop_hook.git",
            "post_turn_quality_stop_hook.git_facts",
            "post_turn_quality_stop_hook.process",
            "post_turn_quality_stop_hook.repository_git",
            "post_turn_quality_stop_hook.repository_facts_git",
            "post_turn_quality_stop_hook.preparation_git",
            "post_turn_quality_stop_hook.branch_state_git",
            "post_turn_quality_stop_hook.upstream",
            "post_turn_quality_stop_hook.hook_composition",
            "subprocess",
        }

        assert not imported & banned, (
            f"the pipeline must import only ports, but reached {imported & banned!r}"
        )
        assert "post_turn_quality_stop_hook.preparation_port" in imported
        assert "post_turn_quality_stop_hook.repository_port" in imported

    def test_quality_execution_imports_no_process_adapter(self) -> None:
        """The unit that reports what ran names no process adapter.

        The status a record carries is a domain value on ``CommandResult``, so
        this unit never imports the process layer that produced it.
        """
        imported = self._module_imports(quality_execution_mod)
        banned = {
            "post_turn_quality_stop_hook.process",
            "post_turn_quality_stop_hook.execution",
            "post_turn_quality_stop_hook.git",
            "subprocess",
        }

        assert not imported & banned, (
            "quality execution must depend on the quality domain, but reached"
            f" {imported & banned!r}"
        )

    def test_only_the_refresh_command_reads_the_port(self) -> None:
        """The decision never calls the port; only the refresh step does."""
        assert self._functions_calling(branch_gates_mod, "refresh_comparison") == {
            "refresh_upstream_head"
        }


class TestTargetEnumerationLogging:
    """Target read failures remain visible at the quality execution boundary."""

    def test_enumeration_failure_warns_once(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A read error is reported once through the observer, not stdout."""
        error = "could not read /fake/repo/Makefile: permission denied"
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("app.py",))
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated(
                HookError("get_make_targets", error)
            ),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "no command should run after an enumeration failure"
            ),
            observer=observer,
        )
        result = quality_mod.evaluate_changes(
            stage,
            quality_mod.select_categories(state.changed_files),
        )

        assert isinstance(result.error, HookError), (
            f"expected HookError but got {result.error!r}"
        )
        assert result.error.operation == "get_make_targets", (
            f"expected get_make_targets but got {result.error.operation!r}"
        )
        assert str(result.error) == error, (
            f"expected {error!r} but got {str(result.error)!r}"
        )
        assert result.blocked is True, f"expected blocked but got {result.blocked!r}"
        assert result.targets_requested == (
            "check-fmt",
            "lint",
            "typecheck",
        ), f"expected requested code targets but got {result.targets_requested!r}"
        assert result.targets_present == (), (
            f"expected no present targets but got {result.targets_present!r}"
        )
        assert result.targets_skipped == (), (
            f"expected no skipped targets but got {result.targets_skipped!r}"
        )
        assert result.commands == (), (
            f"expected no commands but got {result.commands!r}"
        )
        expected = (
            "Could not enumerate build targets (get_make_targets): "
            "the declared targets are unavailable"
        )
        assert observer.warnings == [expected], (
            "expected exactly one enumeration warning through the observer"
        )
        leaked = [w for w in observer.warnings if "permission denied" in w]
        assert not leaked, "the warning must not carry the diagnostic"
        assert capsys.readouterr().out == "", "expected the unit to stay silent"

    def test_disabled_quality_gate_skips_driver_selection(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A disabled gate records the exact skip without selecting a driver."""
        state = state_mod.HookState(changed_files=("app.py",))
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_quality_checks=False),
        )
        observer = _RecordingObserver()
        with mock.patch.object(pipeline_mod, "select_build_driver") as select:
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert result is None, f"expected no blocking result but got {result!r}"
        select.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "gate disabled by configuration",
                None,
            )
        ], f"expected the disabled-gate decision, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected the skip telemetry, got {observer.telemetry!r}"
        assert capsys.readouterr().out == "", "expected no output"

    def test_returns_enumeration_failure_report(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The quality stage returns the blocking report without printing it."""
        error = "could not read /fake/repo/Makefile: permission denied"
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(
                pipeline_mod,
                "get_build_targets",
                return_value=enumerated(HookError("get_make_targets", error)),
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.BlockingDecision), (
            f"expected a blocking decision but got {result!r}"
        )
        assert f"Error: {error}" in result.reason, (
            f"expected {error!r} in the decision reason but got {result.reason!r}"
        )
        assert "Requested build targets: check-fmt lint typecheck" in result.reason, (
            f"expected requested targets in the reason but got {result.reason!r}"
        )
        expected = (
            "Could not enumerate build targets (get_make_targets): "
            "the declared targets are unavailable"
        )
        assert observer.warnings == [expected], (
            "expected the quality unit to report the warning once"
        )
        assert capsys.readouterr().out == "", "expected the stage to stay silent"


class TestPrRebaseCheck:
    """Tests for the pull-request rebase gate.

    Every answer comes from a prepared port, so these tests run no Git,
    GitHub, subprocess, or template renderer. ``pr_rebase_gate`` renders the
    payload the gate decided on, which is the seam the payload assertions use.
    """

    @staticmethod
    def _state(*, three_way: bool = False) -> state_mod.HookState:
        """Return hook state whose facts name the primary remote."""
        return state_mod.HookState(
            git_facts=GitFacts(
                primary_remote="origin",
                upstream_ref="origin/feature",
                pr_base_local_ref=None,
                local_base_commit="base",
                three_way_merge_is_configured=three_way,
            )
        )

    @staticmethod
    def _ports(
        *,
        branch_state: FakeBranchState | None = None,
        available: frozenset[str] | HookError | None = None,
    ) -> branch_state_mod.BranchGatePorts:
        """Return ports that locate one open pull request."""
        return gate_ports(
            branch_state or FakeBranchState(),
            summary=pull_request(),
            available=available,
        )

    @pytest.mark.parametrize("target_error", [None, "Makefile permission denied"])
    def test_pr_base_ahead_blocks(
        self,
        capsys: pytest.CaptureFixture[str],
        target_error: str | None,
    ) -> None:
        """Ahead PR base emits the rebase template as a block payload."""
        observer = _RecordingObserver()
        available: frozenset[str] | HookError = (
            HookError("get_make_targets", target_error)
            if target_error
            else frozenset({"check-fmt", "lint", "typecheck"})
        )
        branch_state = FakeBranchState(ancestor=True)

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(three_way=True),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state, available=available),
        )

        assert capsys.readouterr().out == "", "the gate must not write stdout"
        assert decision is not None, "an ahead base must return a blocking decision"
        assert decision.decision == "block"
        assert "Please rebase this branch onto `origin/main`" in decision.reason
        assert "using the `rebase` skill" in decision.reason
        assert ("`make typecheck`" in decision.reason) is (target_error is None)
        expected = (
            [
                (
                    "Could not enumerate build targets (get_make_targets): "
                    "the declared targets are unavailable"
                )
            ]
            if target_error
            else []
        )
        assert observer.warnings == expected
        assert "ensure_remote_branch_ref" in branch_state.calls, (
            "the gate must refresh the pull-request base before comparing"
        )

    def test_pr_lookup_skipped_without_primary_remote(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Missing primary remote silently skips the PR gate."""
        state = state_mod.HookState(
            git_facts=GitFacts(
                primary_remote=None,
                upstream_ref=None,
                pr_base_local_ref=None,
                local_base_commit=None,
                three_way_merge_is_configured=False,
            )
        )
        lookup = FakePullRequestLookup(pull_request())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=FakeBranchState(),
            lookup_pull_request=lookup,
            enumerate_build_targets=FakeTargetEnumerator(frozenset()),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            state,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=NullObserver(_no_warnings),
            ports=ports,
        )

        assert decision is None, "a missing remote must not block"
        assert lookup.calls == [], "a missing remote must not reach the lookup"
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("branch_state", "reason"),
        [
            (
                FakeBranchState(fetch_ok=False),
                "could not fetch the pull request base",
            ),
            (
                FakeBranchState(merged=None, merge_error=HookError("m", "failed")),
                "could not compute the pull request merge base",
            ),
            (
                FakeBranchState(ancestor=None, ancestor_error=HookError("a", "failed")),
                "could not compare the pull request base",
            ),
        ],
        ids=["fetch-failed", "merge-base-failed", "ancestry-failed"],
    )
    def test_an_undetermined_base_is_a_skip_not_a_pass(
        self,
        capsys: pytest.CaptureFixture[str],
        branch_state: FakeBranchState,
        reason: str,
    ) -> None:
        """A failed step leaves the gate undetermined, never a silent pass.

        The durable log records a skip so a failed fetch, merge base, or
        ancestry comparison is never mistaken for a verifying pass. The gate
        still prints nothing and returns ``0``.
        """
        observer = _RecordingObserver()

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state),
        )

        assert decision is None, "an undetermined gate must not block"
        assert observer.decisions == [("pr_rebase", "skip", reason, None)], (
            "expected the undetermined gate to be recorded as a skip but got"
            f" {observer.decisions!r}"
        )
        assert observer.blocks == [], "an undetermined gate must not mark a block"
        assert capsys.readouterr().out == "", "an undetermined gate prints nothing"

    def test_the_typecheck_hint_follows_the_declared_targets(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The hint is shown only for a declared ``typecheck`` target.

        A driver that declares other quality targets but no ``typecheck``
        target omits the hint without reporting a target-read failure, so the
        hint decision and the warning stay derived from one enumeration.
        """
        observer = _RecordingObserver()

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(
                branch_state=FakeBranchState(ancestor=True),
                available=frozenset({"check-fmt", "lint"}),
            ),
        )

        assert capsys.readouterr().out == "", "the gate must not write stdout"
        assert decision is not None, "the ahead base must return a decision"
        assert decision.decision == "block"
        assert "`make typecheck`" not in decision.reason
        assert observer.warnings == []

    def test_the_base_is_compared_with_the_captured_commit(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The merge base uses the commit captured when the lookup began.

        ``git merge-base`` defaults to live ``HEAD``. Pinning it to the
        captured commit keeps the comparison about the branch the pull
        request was looked up for.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState(commit="captured")

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state),
        )

        assert decision is None, "a passing gate must not return a decision"
        assert "merge_base:captured" in branch_state.calls, (
            f"the captured commit must pin the merge base, got {branch_state.calls!r}"
        )
        assert "merge_base:HEAD" not in branch_state.calls
        assert observer.decisions == [
            ("pr_rebase", "pass", "pull request base is not ahead", None)
        ], f"expected the passing comparison to be recorded, got {observer.decisions!r}"
        assert capsys.readouterr().out == "", "a passing gate prints nothing"

    @pytest.mark.parametrize(
        ("branches", "commits"),
        [
            (["feature", "feature", "other"], None),
            (None, ["captured", "moved", "moved"]),
        ],
        ids=["branch-moved", "commit-moved"],
    )
    def test_a_checkout_that_moves_is_a_skip_not_a_block(
        self,
        capsys: pytest.CaptureFixture[str],
        branches: list[str | None] | None,
        commits: list[str | None] | None,
    ) -> None:
        """A checkout that moves during the check is undetermined.

        The ancestry answer would otherwise report a rebase for a branch that
        is no longer checked out, so the gate skips with its fixed reason. The
        branch case moves only between the commit comparison and the final
        branch re-read, so the guard's second read is what fails it closed.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState(
            commit="captured", ancestor=True, branches=branches, commits=commits
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state),
        )

        assert decision is None, "a moved checkout must not block"
        assert observer.decisions == [
            (
                "pr_rebase",
                "skip",
                "the checkout changed during the pull request check",
                None,
            )
        ], f"a moved checkout must be recorded as a skip, got {observer.decisions!r}"
        assert capsys.readouterr().out == "", "a moved checkout prints nothing"

    def test_the_base_is_the_reported_commit_not_the_moved_tracking_ref(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A fetch that moves the tracking ref cannot turn a block into a pass.

        The lookup reports base ``B``, and the fetch advances
        ``refs/remotes/origin/main`` to ``C``. A merge base computed from the
        tracking ref would be ``C``, and asking whether ``C`` is an ancestor of
        ``B`` answers no, which would record a verified pass although the
        branch does not contain ``B``. Both sides must therefore name ``B``.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState(ancestor=True)

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=gate_ports(
                branch_state,
                summary=pull_request(base_oid="reported-base"),
                available=frozenset({"check-fmt", "lint", "typecheck"}),
            ),
        )

        assert capsys.readouterr().out == "", "the gate must not write stdout"
        assert decision is not None, "the ahead base must return a decision"
        assert branch_state.merge_base_refs == ["reported-base"], (
            "the reported base commit must be the merge-base ref, got "
            f"{branch_state.merge_base_refs!r}"
        )
        assert decision.decision == "block", (
            f"expected the ahead base to block but got {decision.decision!r}"
        )

    def test_a_checkout_that_moves_during_the_target_read_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The captured checkout is compared again after target enumeration.

        Reading the targets runs a command, so the worktree can switch branch
        while the block is being prepared. The block would then name facts for
        a branch the worktree has left, so the gate must record a skip instead.
        The scripted answers let the checkout move only on the reread that
        follows enumeration: the earlier guard reads "feature" three times,
        and the fourth read is the one the new check makes.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState(
            ancestor=True,
            branches=["feature", "feature", "feature", "other"],
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state),
        )

        assert decision is None, "a moved checkout must not block"
        assert observer.decisions == [
            (
                "pr_rebase",
                "skip",
                "the checkout changed during the pull request check",
                None,
            )
        ], f"a checkout moved during enumeration must skip, got {observer.decisions!r}"
        assert capsys.readouterr().out == "", "a moved checkout prints nothing"

    def test_an_unreadable_commit_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A lookup that cannot bind to a commit leaves the gate undetermined."""
        observer = _RecordingObserver()

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(
                branch_state=FakeBranchState(
                    commit=None,
                    commit_error=HookError("head_commit", "HEAD is unreadable"),
                )
            ),
        )

        assert decision is None, "an unreadable commit must not block"
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not determine the current commit", None)
        ], f"an unreadable commit must skip, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# run() - OSError resilience

# ---------------------------------------------------------------------------


class TestHookStateImmutability:
    """Tests for the frozen reporting snapshot."""

    def test_attribute_assignment_is_rejected(self) -> None:
        """Check HookState cannot be mutated through attribute assignment."""
        state = state_mod.HookState()
        # The write is deliberately invalid; the frozen dataclass must reject it.
        field_name = "base_ref"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(state, field_name, False)

    def test_collection_fields_reject_mutation(self) -> None:
        """Domain snapshots expose only immutable collection types."""
        state = state_mod.HookState(changed_files=("src/a.py",))

        assert isinstance(state.changed_files, tuple), (
            "the snapshot must expose its files as a tuple"
        )
        field_name = "changed_files"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(state, field_name, (*state.changed_files, "src/b.py"))

    def test_quality_report_is_a_new_frozen_value(self) -> None:
        """A blocked evaluation yields a new frozen report; a pass yields None."""
        blocked = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            commands=(_command(exit_code=1),),
        )

        before = dataclasses.replace(blocked)

        report = quality_mod.quality_report(blocked)
        repeated = quality_mod.quality_report(blocked)

        assert report is not None, "a blocked evaluation must produce a report"
        assert repeated == report, "repeated calls must return equal reports"
        assert blocked == before, "the evaluation must not be mutated"
        field_name = "error"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(report, field_name, "changed")
        assert quality_mod.quality_report(state_mod.QualityEvaluation()) is None

    def test_recorded_commands_remain_frozen(self) -> None:
        """A recorded command cannot change the snapshot's blocked result."""
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            commands=(_command(exit_code=1),),
        )

        field_name = "exit_code"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(evaluation.commands[0], field_name, 0)
        assert evaluation.blocked is True, (
            "a failed recorded command must keep the evaluation blocking"
        )

    def test_source_mutation_does_not_change_snapshot(self) -> None:
        """Mutating the input list after construction leaves the snapshot intact."""
        files = ["src/a.py"]
        state = state_mod.HookState(changed_files=tuple(files))

        files.append("src/b.py")

        assert state.changed_files == ("src/a.py",), (
            f"expected the snapshot to keep its own files but got "
            f"{state.changed_files!r}"
        )


# ---------------------------------------------------------------------------
# format_reason

# ---------------------------------------------------------------------------


class TestFormatReason:
    """Tests for format_reason()."""

    def test_returns_non_empty_string(self) -> None:
        """Check format_reason returns a non-empty string for default inputs."""
        reason = formatting_mod.format_reason(
            state_mod.HookState(), state_mod.QualityReport()
        )
        assert isinstance(reason, str), f"expected str but got {type(reason)}"
        assert len(reason) > 0, "expected non-empty reason string"

    def test_contains_base_ref(self) -> None:
        """Check the formatted reason mentions the base ref."""
        state = state_mod.HookState(base_ref="origin/main")
        reason = formatting_mod.format_reason(state, state_mod.QualityReport())
        assert "origin/main" in reason, (
            f"expected base_ref in reason but got {reason!r}"
        )

    def test_contains_error_message(self) -> None:
        """Check the formatted reason includes the reported error message."""
        reason = formatting_mod.format_reason(
            state_mod.HookState(), state_mod.QualityReport(error="something broke")
        )
        assert "something broke" in reason, (
            f"expected error message in reason but got {reason!r}"
        )
