"""Tests for the pull-request rebase gate.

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
from observer_support import RecordingObserver as _RecordingObserver
from observer_support import no_warnings as _no_warnings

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


class TestPrRebaseCheck:  # ruff:ignore[too-many-public-methods]  # one test per gate path is the point of the class.
    """Tests for the pull-request rebase gate.

    Every answer comes from a prepared port, so these tests run no Git,
    GitHub, subprocess, or template renderer. ``pr_rebase_gate`` renders the
    payload the gate decided on, which is the seam the payload assertions use.
    """

    @staticmethod
    def _state(
        *, three_way: bool = False, primary_remote: str = "origin"
    ) -> state_mod.HookState:
        """Return hook state whose facts name the primary remote."""
        return state_mod.HookState(
            git_facts=GitFacts(
                primary_remote=primary_remote,
                upstream_ref=f"{primary_remote}/feature",
                pr_base_local_ref=None,
                local_base_commit="base",
                three_way_merge_is_configured=three_way,
            )
        )

    @staticmethod
    def _facts(*, primary_remote: str | None = "origin") -> GitFacts:
        """Return collected Git facts naming ``primary_remote``."""
        return GitFacts(
            primary_remote=primary_remote,
            upstream_ref=None,
            pr_base_local_ref=None,
            local_base_commit=None,
            three_way_merge_is_configured=False,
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
            self._state(),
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

    def test_an_unreadable_current_branch_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A branch that cannot be read stops the lookup before it starts."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState(branch=None)
        lookup = FakePullRequestLookup(pull_request())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=FakeTargetEnumerator(frozenset()),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not determine the current branch", None)
        ], f"an unreadable branch must skip, got {observer.decisions!r}"
        assert branch_state.calls == ["current_branch"], (
            "the gate must stop after the unreadable branch"
        )
        assert lookup.calls == [], "an unreadable branch must not reach the lookup"
        assert capsys.readouterr().out == ""

    def test_an_unreadable_remote_url_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A remote without a readable URL stops the lookup before it starts."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState(remote=None)
        lookup = FakePullRequestLookup(pull_request())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=FakeTargetEnumerator(frozenset()),
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not determine the remote URL", None)
        ], f"an unreadable URL must skip, got {observer.decisions!r}"
        assert branch_state.calls == [
            "current_branch",
            "head_commit",
            "remote_url",
        ], "the gate must stop after the unreadable URL"
        assert lookup.calls == [], "an unreadable URL must not reach the lookup"
        assert capsys.readouterr().out == ""

    def test_a_missing_pull_request_is_a_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No open pull request is undetermined, never a silent pass."""
        observer = _RecordingObserver()
        branch_state = FakeBranchState()
        lookup = FakePullRequestLookup(None)
        enumerator = FakeTargetEnumerator(frozenset())
        ports = branch_state_mod.BranchGatePorts(
            branch_state=branch_state,
            lookup_pull_request=lookup,
            enumerate_build_targets=enumerator,
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=ports,
        )

        assert decision is None
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not determine an open pull request", None)
        ], f"a missing pull request must skip, got {observer.decisions!r}"
        assert lookup.calls == [(PR_REMOTE_URL, "feature")], (
            f"the lookup must name the branch's remote and name, got {lookup.calls!r}"
        )
        assert enumerator.calls == 0, "a missing pull request must not read targets"
        assert capsys.readouterr().out == ""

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
            self._state(primary_remote="upstream"),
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
        assert fetch_observer is not None, (
            "the gate must report the base fetch to its observer"
        )
        token = fetch_observer.fetch_started()
        fetch_observer.fetch_finished(token, 0)
        assert observer.started_commands == [("fetch", "git fetch", ())], (
            "the fetch observer must report through the gate's observer"
        )
        assert observer.finished_commands == [("fetch", 0)]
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
            self._state(),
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
            self._state(),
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
        ("three_way", "targets", "expects_zdiff3", "expects_typecheck"),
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
    def test_the_reason_reflects_the_merge_configuration_and_targets(  # ruff:ignore[too-many-arguments,too-many-positional-arguments]  # each expectation is an independent input.
        self,
        capsys: pytest.CaptureFixture[str],
        three_way: bool,
        targets: frozenset[str],
        expects_zdiff3: bool,
        expects_typecheck: bool,
    ) -> None:
        """The rendered reason carries the configured merge and target hints."""
        summary = dataclasses.replace(pull_request(), base_branch="develop")
        ports = gate_ports(
            FakeBranchState(ancestor=True), summary=summary, available=targets
        )

        decision = pipeline_mod.pr_rebase_gate(
            REPO,
            self._state(three_way=three_way),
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
        facts = self._facts()
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)

        assert branch_gates_mod._pr_rebase_facts(options, facts) is facts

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

    def test_a_target_read_failure_sets_the_hint_to_false(self) -> None:
        """A failed target read supplies a definite false hint to the template."""
        target_error = HookError("get_make_targets", "permission denied")

        outcome = branch_gates_mod.pr_rebase_decision(
            self._state(),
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
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=observer,
            ports=self._ports(branch_state=branch_state),
        )

        assert decision is None, "an undetermined comparison must not block"
        assert observer.decisions == [
            ("pr_rebase", "skip", "could not compare the pull request base", None)
        ], f"the comparison failure must be reported, got {observer.decisions!r}"
        assert capsys.readouterr().out == ""

    def test_a_comparison_without_a_remote_is_a_skip(self) -> None:
        """The context refuses facts that lost their remote after the guard."""
        facts = self._facts(primary_remote=None)
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)

        with mock.patch.object(
            branch_gates_mod, "_pr_rebase_facts", return_value=facts
        ):
            context = branch_gates_mod._pr_rebase_context(
                self._state(),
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
            self._state(),
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            observer=_RecordingObserver(),
            ports=ports,
        )

        assert decision is not None, "the ahead base must block"
        assert decision.decision == "block"
        assert ("`make typecheck`" in decision.reason) is expects_hint
        assert "`make check-fmt`" in decision.reason
        assert capsys.readouterr().out == ""
