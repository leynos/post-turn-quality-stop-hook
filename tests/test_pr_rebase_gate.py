"""Tests for the pull-request rebase gate orchestration.

Every answer comes from a prepared port, so these tests run no Git, GitHub,
subprocess, or template renderer. `pr_rebase_gate` renders the payload the gate
decided on, which is the seam the payload assertions use.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest import mock

import pytest
from branch_support import (
    PR_REMOTE_URL,
    FakeBranchState,
    FakePullRequestLookup,
    FakeTargetEnumerator,
    gate_ports,
    pull_request,
)
from mutmut_support import MUTMUT_INSTRUMENTED
from observer_support import RecordingObserver as _RecordingObserver
from observer_support import no_warnings as _no_warnings
from pr_rebase_support import facts as _facts
from pr_rebase_support import ports as _ports
from pr_rebase_support import state as _state

from post_turn_quality_stop_hook import branch_gates as branch_gates_mod
from post_turn_quality_stop_hook import branch_state_port as branch_state_mod
from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.observer import NullObserver
from post_turn_quality_stop_hook.state import GitFacts

REPO = Path("/fake/repo")


def _read_targets(
    repo: Path, driver: driver_mod.BuildDriver
) -> frozenset[str] | HookError:
    """Read the declared build targets with the production reader."""
    return driver_mod.get_build_targets(repo, driver).available


class TestPrRebaseGate:
    """Tests for the gate's guards, forwarding and rendered payload."""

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
            _state(three_way=True),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(branch_state=branch_state, available=available),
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
        assert observer.decisions == [
            ("pr_rebase", "block", "pull request base is ahead", None)
        ], f"the block must be recorded once, got {observer.decisions!r}"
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
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(
                branch_state=FakeBranchState(ancestor=True),
                available=frozenset({"check-fmt", "lint"}),
            ),
        )

        assert capsys.readouterr().out == "", "the gate must not write stdout"
        assert decision is not None, "the ahead base must return a decision"
        assert decision.decision == "block"
        assert "`make typecheck`" not in decision.reason
        assert observer.warnings == []

    @pytest.mark.parametrize(
        "case",
        [(True, False), (False, True)],
        ids=["moved", "stable"],
    )
    def test_the_checkout_is_rechecked_after_the_target_read(
        self,
        capsys: pytest.CaptureFixture[str],
        case: tuple[bool, bool],
    ) -> None:
        """The target read can move the checkout; the gate rechecks it after.

        The enumerator changes the branch itself, so the movement happens only
        when the target read runs. If the gate checked the checkout before
        enumeration, the moved branch would still be reported as a block. The
        stable control proves the same path blocks while the checkout holds.
        """
        moves, expected_block = case
        observer = _RecordingObserver()
        branch_state = FakeBranchState(ancestor=True)
        reads: list[int] = []

        def read_targets(repo: Path, driver: driver_mod.BuildDriver) -> frozenset[str]:
            """Record one read and move the checkout when asked."""
            del repo, driver
            reads.append(1)
            if moves:
                branch_state.branch = "other"
            return frozenset({"typecheck"})

        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=FakePullRequestLookup(pull_request()),
            enumerate_build_targets=read_targets,
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert len(reads) == 1, "the gate must read the targets exactly once"
        if expected_block:
            assert decision is not None, "a stable checkout must block"
            assert decision.decision == "block"
            assert observer.decisions == [
                ("pr_rebase", "block", "pull request base is ahead", None)
            ]
        else:
            assert decision is None, "a moved checkout must not block"
            assert observer.decisions == [
                (
                    "pr_rebase",
                    "skip",
                    "the checkout changed during the pull request check",
                    None,
                )
            ], f"expected a skip after the move, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""

    def test_an_unreadable_commit_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A lookup that cannot bind to a commit leaves the gate undetermined."""
        observer = _RecordingObserver()

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(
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

    def test_the_gate_is_skipped_when_disabled(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A disabled gate is a recorded skip and consults no port."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState()
        lookup = FakePullRequestLookup(pull_request())
        enumerator = FakeTargetEnumerator(frozenset({"typecheck"}))
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=enumerator,
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(
                always_fetch=False,
                max_out=12000,
                config=Config(gate_pr_rebase=False),
            ),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [
            ("pr_rebase", "skip", "gate disabled by configuration", None)
        ], f"expected the disabled gate to be recorded, got {observer.decisions!r}"
        assert branch_state.calls == [], "a disabled gate must not read Git state"
        assert lookup.calls == [], "a disabled gate must not look up a pull request"
        assert enumerator.calls == 0, "a disabled gate must not read build targets"
        assert capsys.readouterr().out == ""

    def test_missing_git_facts_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Unavailable Git facts leave the gate undetermined.

        The fact guard must also hold when the gate is enabled but the facts
        value itself is ``None``: only one side of its disjunction needs to
        match.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState()
        lookup = FakePullRequestLookup(pull_request())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=FakeTargetEnumerator(frozenset()),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            state_mod.HookState(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [
            ("pr_rebase", "skip", "no primary remote", None)
        ], f"missing facts must skip the gate, got {observer.decisions!r}"
        assert branch_state.calls == [], "missing facts must not read Git state"
        assert lookup.calls == [], "missing facts must not look up a pull request"
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "case",
        [
            (
                FakeBranchState(branch=None),
                FakePullRequestLookup(pull_request()),
                "could not determine the current branch",
                ["current_branch"],
                [],
            ),
            (
                FakeBranchState(remote=None),
                FakePullRequestLookup(pull_request()),
                "could not determine the remote URL",
                ["current_branch", "head_commit", "remote_url"],
                [],
            ),
            (
                FakeBranchState(),
                FakePullRequestLookup(None),
                "could not determine an open pull request",
                ["current_branch", "head_commit", "remote_url"],
                [(PR_REMOTE_URL, "feature")],
            ),
        ],
        ids=["unreadable-branch", "unreadable-url", "missing-pull-request"],
    )
    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="instrumented call recording makes the port log order-dependent",
    )
    def test_an_undetermined_lookup_input_is_a_skip(
        self,
        capsys: pytest.CaptureFixture[str],
        case: tuple[
            FakeBranchState,
            FakePullRequestLookup,
            str,
            list[str],
            list[tuple[str, str]],
        ],
    ) -> None:
        """A failing lookup input stops the gate before it can decide."""
        branch_state, lookup, reason, calls, lookup_calls = case
        observer = _RecordingObserver()
        enumerator = FakeTargetEnumerator(frozenset())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=enumerator,
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [("pr_rebase", "skip", reason, None)]
        assert branch_state.calls == calls
        assert lookup.calls == lookup_calls
        assert enumerator.calls == 0
        assert capsys.readouterr().out == ""

    def test_the_target_reader_receives_the_make_driver(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The bound target reader names the repository and Make driver."""
        enumerator = FakeTargetEnumerator(frozenset({"typecheck"}))
        ports = branch_state_mod.BranchGatePorts(
            branch_state=FakeBranchState(ancestor=True),
            lookup_pull_request=FakePullRequestLookup(pull_request()),
            enumerate_build_targets=enumerator,
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(
                always_fetch=False, max_out=12000, make_bin="gmake"
            ),
            observer=_RecordingObserver(),
            ports=ports,
        )

        assert decision is not None, "the ahead base must block"
        assert decision.decision == "block"
        assert enumerator.requests == [
            (REPO, driver_mod.BuildDriver("make", "gmake", "Makefile"))
        ], f"expected the Make driver, got {enumerator.requests!r}"
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "case",
        [
            (
                True,
                frozenset({"check-fmt", "test", "lint", "typecheck"}),
                True,
                True,
            ),
            (True, frozenset({"check-fmt", "test", "lint"}), True, False),
            (
                False,
                frozenset({"check-fmt", "test", "lint", "typecheck"}),
                False,
                True,
            ),
            (False, frozenset({"check-fmt", "test", "lint"}), False, False),
        ],
        ids=[
            "merge-and-typecheck",
            "merge-without-typecheck",
            "no-merge-with-typecheck",
            "no-merge-without-typecheck",
        ],
    )
    def test_the_reason_reflects_the_merge_configuration_and_targets(
        self,
        capsys: pytest.CaptureFixture[str],
        case: tuple[bool, frozenset[str], bool, bool],
    ) -> None:
        """The rendered reason carries the configured merge and target hints."""
        three_way, targets, expects_zdiff3, expects_typecheck = case
        summary = dataclasses.replace(pull_request(), base_branch="develop")
        ports = gate_ports(
            FakeBranchState(ancestor=True), summary=summary, available=targets
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(three_way=three_way),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=_RecordingObserver(),
            ports=ports,
        )

        assert decision is not None, "the ahead base must block"
        assert decision.decision == "block"
        assert "Please rebase this branch onto `origin/develop`" in decision.reason
        assert "`make check-fmt`" in decision.reason
        assert "`make test`" in decision.reason
        assert "`make lint`" in decision.reason
        assert ("zdiff3" in decision.reason) is expects_zdiff3, (
            "the merge configuration hint must follow the collected fact"
        )
        assert ("`make typecheck`" in decision.reason) is expects_typecheck, (
            "the typecheck hint must follow the declared targets"
        )
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("options", "facts"),
        [
            (
                state_mod.StopCheckOptions(
                    always_fetch=False,
                    max_out=12000,
                    config=Config(gate_pr_rebase=False),
                ),
                GitFacts(
                    primary_remote="origin",
                    upstream_ref=None,
                    pr_base_local_ref=None,
                    local_base_commit=None,
                    three_way_merge_is_configured=False,
                ),
            ),
            (state_mod.StopCheckOptions(always_fetch=False, max_out=12000), None),
            (
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                GitFacts(
                    primary_remote=None,
                    upstream_ref=None,
                    pr_base_local_ref=None,
                    local_base_commit=None,
                    three_way_merge_is_configured=False,
                ),
            ),
        ],
        ids=["disabled", "missing-facts", "missing-remote"],
    )
    def test_the_fact_guard_rejects_a_gate_that_cannot_run(
        self, options: state_mod.StopCheckOptions, facts: GitFacts | None
    ) -> None:
        """A disabled gate, missing facts or missing remote has no fact value."""
        assert branch_gates_mod._pr_rebase_facts(options, facts) is None

    def test_the_fact_guard_returns_collected_facts(self) -> None:
        """Enabled facts with a primary remote are reused unchanged."""
        facts = _facts()
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)

        assert branch_gates_mod._pr_rebase_facts(options, facts) is facts

    def test_a_target_read_failure_sets_the_hint_to_false(self) -> None:
        """A failed target read supplies a definite false hint to the template."""
        target_error = HookError("get_make_targets", "permission denied")

        outcome = branch_gates_mod.pr_rebase_decision(
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            branch_state=FakeBranchState(ancestor=True),
            lookup_pr=FakePullRequestLookup(pull_request()),
            enumerate_targets=lambda: target_error,
            fetch_observer=mock.Mock(),
        )

        assert outcome.target_error is target_error
        payload = outcome.decision.payload
        assert payload is not None, "an ahead base must carry a template payload"
        assert payload.variables["makefile_has_typecheck_target"] is False, (
            "the failed read must set the hint to false, not to an empty value"
        )

    def test_a_comparison_without_a_remote_is_a_skip(self) -> None:
        """The context refuses facts that lost their remote after the guard."""
        facts = _facts(primary_remote=None)
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)

        with mock.patch.object(
            branch_gates_mod, "_pr_rebase_facts", return_value=facts
        ):
            context = branch_gates_mod._pr_rebase_context(
                _state(),
                options,
                FakeBranchState(),
                FakePullRequestLookup(pull_request()),
            )

        assert isinstance(context, branch_gates_mod._PrRebaseSkip)
        assert context.reason == "no primary remote"

    @pytest.mark.parametrize(
        "case",
        [(True, True), (False, False)],
        ids=["typecheck-target", "no-typecheck-target"],
    )
    def test_a_real_makefile_reaches_the_rendered_reason(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        case: tuple[bool, bool],
    ) -> None:
        """The production target reader and real template agree on the hint."""
        has_typecheck, expects_hint = case
        rules = "check-fmt:\n\ttrue\n\ntest:\n\ttrue\n\nlint:\n\ttrue\n"
        if has_typecheck:
            rules += "\ntypecheck: check-fmt\n\ttrue\n"
        (tmp_path / "Makefile").write_text(rules, encoding="utf-8")
        ports = branch_state_mod.BranchGatePorts(
            branch_state=FakeBranchState(ancestor=True),
            lookup_pull_request=FakePullRequestLookup(pull_request()),
            enumerate_build_targets=_read_targets,
        )

        decision = pipeline_mod.pr_rebase_gate(
            tmp_path,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=_RecordingObserver(),
            ports=ports,
        )

        assert decision is not None, "the ahead base must block"
        assert decision.decision == "block"
        assert ("`make typecheck`" in decision.reason) is expects_hint
        assert "`make check-fmt`" in decision.reason
        assert capsys.readouterr().out == ""
