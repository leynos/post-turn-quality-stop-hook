"""Tests for the prepared-port side of the pull-request base comparison.

These tests pin the comparison's exact arguments, short-circuits and checkout
revalidation. The real-Git histories live in ``test_pr_base_ahead``.
"""

from __future__ import annotations

import dataclasses
import typing as typ
from pathlib import Path

import pytest
from branch_support import (
    FakeBranchState,
    FakePullRequestLookup,
    FakeTargetEnumerator,
    gate_ports,
    pull_request,
)
from observer_support import RecordingObserver as _RecordingObserver
from pr_rebase_support import ports as _ports
from pr_rebase_support import state as _state

from post_turn_quality_stop_hook import branch_gates as branch_gates_mod
from post_turn_quality_stop_hook import branch_state_port as branch_state_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.fetch_port import FetchReporter

REPO = Path("/fake/repo")


def _assert_fetch_is_reported(
    observer: _RecordingObserver, fetch_observer: FetchReporter | None
) -> None:
    """Assert the gate reported the base fetch through its observer."""
    assert fetch_observer is not None, (
        "the gate must report the base fetch to its observer"
    )
    token = fetch_observer.fetch_started()
    fetch_observer.fetch_finished(token, 0)
    assert observer.started_commands == [("fetch", "git fetch", ())]
    assert observer.finished_commands == [("fetch", 0)]


class TestPrBaseComparison:
    """Tests for the prepared-port base comparison."""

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
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(branch_state=branch_state),
        )

        assert decision is None, "an undetermined gate must not block"
        assert observer.decisions == [("pr_rebase", "skip", reason, None)], (
            "expected the undetermined gate to be recorded as a skip but got"
            f" {observer.decisions!r}"
        )
        assert observer.blocks == [], "an undetermined gate must not mark a block"
        assert capsys.readouterr().out == "", "an undetermined gate prints nothing"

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
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(branch_state=branch_state),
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
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(branch_state=branch_state),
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
            _state(),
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

    def test_the_lookup_and_fetch_receive_the_configured_values(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The lookup, fetch and merge base carry the exact prepared values."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState(
            branch="feature-x",
            commit="captured",
            remote="https://github.com/upstream/repo.git",
            merged="local-base",
        )
        lookup = FakePullRequestLookup(
            dataclasses.replace(
                pull_request(base_oid="reported-oid"), base_branch="develop"
            )
        )
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=FakeTargetEnumerator(frozenset()),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(primary_remote="upstream"),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None, "the prepared comparison is not ahead"
        assert lookup.calls == [
            ("https://github.com/upstream/repo.git", "feature-x")
        ], f"the lookup must receive the URL and branch, got {lookup.calls!r}"
        assert branch_state.remote_url_requests == ["upstream"], (
            "the gate must read the URL of the primary remote"
        )
        assert len(branch_state.fetch_requests) == 1, (
            f"one base fetch must run, got {branch_state.fetch_requests!r}"
        )
        remote, base_branch, always_fetch, fetch_observer = branch_state.fetch_requests[
            0
        ]
        assert (remote, base_branch, always_fetch) == (
            "upstream",
            "develop",
            True,
        ), (
            "the fetch must name the primary remote and pull request base, and"
            " always request the fetch"
        )
        assert branch_state.merge_base_refs == ["reported-oid"], (
            "the comparison must use the reported base OID"
        )
        assert "merge_base:captured" in branch_state.calls, (
            "the comparison must pin the captured commit"
        )
        assert branch_state.is_ancestor_requests == [("local-base", "reported-oid")], (
            "the ancestry question must compare the merge base with the reported OID"
        )
        _assert_fetch_is_reported(observer, fetch_observer)
        assert observer.decisions == [
            ("pr_rebase", "pass", "pull request base is not ahead", None)
        ], f"the passing comparison must be recorded, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""

    def test_an_equal_base_commit_passes_without_asking_ancestry(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An equal merge base short-circuits the ancestry question."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState(merged="same-oid", ancestor=True)
        ports = gate_ports(
            branch_state,
            summary=pull_request(base_oid="same-oid"),
            available=frozenset(),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None, "an equal base is not ahead"
        assert "is_ancestor" not in branch_state.calls, (
            "an equal merge base must not ask Git about ancestry"
        )
        assert observer.decisions == [
            ("pr_rebase", "pass", "pull request base is not ahead", None)
        ], f"the equal base must pass, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "branch_state",
        [FakeBranchState(branch=None), FakeBranchState(commit=None)],
        ids=["unreadable-branch", "unreadable-commit"],
    )
    def test_an_unreadable_checkout_never_matches(
        self, branch_state: FakeBranchState
    ) -> None:
        """A checkout whose branch or commit cannot be read cannot match."""
        checkout = branch_gates_mod._PrCheckout(branch="feature", commit="head")

        assert branch_gates_mod._checkout_is(branch_state, checkout) is False

    def test_the_base_relation_names_the_block_reason(self) -> None:
        """The relation helper reports the fixed block reason it produced."""
        outcome = branch_gates_mod._pr_base_relation(
            FakeBranchState(ancestor=True), "local", "remote"
        )

        assert outcome.kind == "block"
        assert outcome.reason == "pull request base is ahead"

    def test_an_undetermined_relation_is_reported_before_the_checkout_recheck(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A skip returns before the captured checkout is read again.

        The checkout is scripted to move after the lookup, which the later
        recheck would notice. A skip must still report the comparison failure
        that stopped it, not the movement.
        """
        observer = _RecordingObserver()
        branch_state = FakeBranchState(
            ancestor=None,
            ancestor_error=HookError("is_ancestor", "comparison failed"),
            branches=["feature", "other", "other"],
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            _state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=_ports(branch_state=branch_state),
        )

        assert decision is None, "an undetermined comparison must not block"
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not compare the pull request base", None)
        ], f"the comparison failure must be reported, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""
