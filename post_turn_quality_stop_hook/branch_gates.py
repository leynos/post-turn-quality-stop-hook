"""Decide the branch-state and pull-request rebase gates.

Every function here returns a :class:`~.state.BranchStateGateDecision` (or the
value the next step decides from) rather than printing, logging, or reporting.
A gate therefore describes what it decided without writing anywhere, and the
orchestration in :mod:`post_turn_quality_stop_hook.pipeline` owns the payload
emission and the observer events that follow.

The module imports no adapter. Git branch-state questions arrive through the
:class:`~.branch_state_port.BranchState` port, repository questions the
uncommitted gate asks through the :class:`~.repository_port.RepositoryOperations`
port, the pull-request lookup and the build-target reader arrive as callables,
and a block names the template and domain facts it would render rather than
rendering them. Both ports bind the repository root when the composition root
builds them, so no gate function receives or passes a repository path. The
entry point binds the concrete adapters, so a test decides every gate from
prepared answers.

Neither port accepts a path to exclude, and no gate is told where the decision
log lives. Excluding a storage location from a changed-path or dirtiness answer
is the adapter's business: a gate that received an exclusion path would have to
know that a file the hook itself wrote exists, which is precisely the storage
detail the domain must not carry.

Branch-state precedence is ``uncommitted_changes_gate``,
``unpushed_commits_gate``, then the pull-request rebase gate. The unpushed gate
is decided from state collected by :func:`refresh_upstream_head`, which is the
one step that consults the upstream port; the decision itself performs no
transport work.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.state import (
    BlockPayload,
    BranchStateGateDecision,
    HookState,
    StopCheckOptions,
)
from post_turn_quality_stop_hook.upstream_label import upstream_label

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.branch_state_port import (
        BranchState,
        PullRequestLookup,
        TargetAvailability,
    )
    from post_turn_quality_stop_hook.fetch_port import FetchReporter
    from post_turn_quality_stop_hook.pull_request import PullRequestSummary
    from post_turn_quality_stop_hook.repository_port import RepositoryOperations
    from post_turn_quality_stop_hook.state import GitFacts
    from post_turn_quality_stop_hook.upstream_port import (
        UpstreamComparison,
        UpstreamHeadSource,
    )


@dataclasses.dataclass(slots=True, frozen=True)
class BranchProtectionCheck:
    """Result of comparing a branch name with configured protected branches.

    Attributes
    ----------
    is_protected
        Whether the branch matched the protected branch set.
    branch
        Branch name compared with ``protected_branches`` when available.
    error
        Hook error encountered while reading branch information.

    """

    is_protected: bool
    branch: str | None = None
    error: HookError | None = None


def uncommitted_changes_gate(
    repository: RepositoryOperations,
    options: StopCheckOptions,
    *,
    untracked: tuple[str, ...] | None = None,
) -> BranchStateGateDecision:
    """Block when the working tree has uncommitted changes.

    The gate asks the repository-operations port two domain questions — which
    branch is checked out, and whether any work is outstanding — and never
    names a path, a storage location, or a Git command. A caller supplies the
    port bound to the repository it wants examined.

    Parameters
    ----------
    repository
        Repository operations bound to the checkout this run examines.
    options
        Runtime options whose config controls whether this gate runs.
    untracked
        Untracked paths a previous discovery observed, supplied only when no
        build recipe has run since. The port uses them instead of querying
        Git again; ``None`` asks the worktree.

    Returns
    -------
    BranchStateGateDecision
        Decision describing whether the gate passed, skipped, or blocked.

    """
    gate = "uncommitted_changes"
    if not options.config.gate_uncommitted_changes:
        return BranchStateGateDecision(
            gate=gate, outcome="skip", reason="gate disabled by configuration"
        )
    # The protected-branch answer is the same shape the unpushed preflight
    # applies, so both gates decide a Git failure and a protected skip here.
    protection_decision = _protected_branch_skip_decision(
        gate,
        _repository_branch_protection(repository, options.config.protected_branches),
        "local",
    )
    if protection_decision is not None:
        return protection_decision
    dirty, err = repository.has_uncommitted_work(untracked=untracked)
    if err is not None:
        return BranchStateGateDecision(
            gate=gate,
            outcome="pass",
            error=err,
            reason="git error",
        )
    if not dirty:
        return BranchStateGateDecision(
            gate=gate, outcome="pass", reason="working tree clean"
        )
    return BranchStateGateDecision(
        gate=gate,
        outcome="block",
        payload=BlockPayload(template="uncommitted_required.j2"),
        reason="uncommitted changes present",
    )


def refresh_upstream_head(  # the upstream port and the branch-state port are inputs.
    facts: GitFacts | None,
    options: StopCheckOptions,
    source: UpstreamHeadSource,
    *,
    branch_state: BranchState,
) -> BranchStateGateDecision | UpstreamComparison:
    """Collect the refreshed upstream state the unpushed gate decides from.

    This command step settles the preflight outcomes (disabled gate, missing
    facts, an unreadable upstream, or a protected branch) and then asks the
    upstream port for a refreshed comparison. The port performs the transport
    work and the HEAD comparison; this function returns the value. Keeping this
    split lets ``unpushed_commits_gate`` stay a pure mapping from collected
    state to a decision.

    Parameters
    ----------
    facts
        Collected Git facts, or ``None`` when collection failed.
    options
        Runtime options and configuration for the refresh.
    source
        Refreshed-upstream port supplied by the caller. The entry point builds
        the Git adapter in ``hook.main``; a test supplies a fake one.
    branch_state
        Git branch-state port the protected-branch preflight asks, bound to the
        repository this run examines.

    Returns
    -------
    BranchStateGateDecision | UpstreamComparison
        Terminal decision, or the refreshed upstream comparison.

    """
    gate = "unpushed_commits"
    if not options.config.gate_unpushed_commits:
        return BranchStateGateDecision(
            gate=gate, outcome="skip", reason="gate disabled by configuration"
        )

    preflight = _unpushed_preflight(facts, options, branch_state)
    if preflight is not None:
        return preflight

    comparison = source.refresh_comparison()
    if comparison is None:
        # No upstream means there is nothing to compare, which the users' guide
        # documents as a skipped check rather than a verified pass.
        return BranchStateGateDecision(
            gate=gate, outcome="skip", reason="no upstream configured"
        )
    return comparison


def _unpushed_preflight(
    facts: GitFacts | None,
    options: StopCheckOptions,
    branch_state: BranchState,
) -> BranchStateGateDecision | None:
    """Return a terminal decision, or ``None`` when the gate should proceed.

    Missing facts, an unreadable upstream, or a protected branch settles the
    gate here, before any transport work or comparison.
    """
    gate = "unpushed_commits"
    if facts is None:
        # Missing facts and an unconfigured upstream both leave the gate
        # without a comparison, so they are recorded as skipped checks rather
        # than as verified passes.
        return BranchStateGateDecision(
            gate=gate, outcome="skip", reason="no upstream configured"
        )
    if facts.upstream_error is not None:
        # A Git error stays a fail-open pass: the hook could not answer, but a
        # failed query must never block the turn.
        return BranchStateGateDecision(
            gate=gate,
            outcome="pass",
            error=facts.upstream_error,
            reason="git error",
            # Fixed text: a HookError's message is the Git diagnostic, which
            # can carry command output or a path. The decision already fails
            # open for this error, so the warning only needs to say so.
            warning="unpushed gate could not resolve the upstream",
        )
    if facts.upstream_remote is None or facts.upstream_branch is None:
        return BranchStateGateDecision(
            gate=gate, outcome="skip", reason="no upstream configured"
        )
    return _protected_upstream_decision(branch_state, facts, options)


def _protected_upstream_decision(
    branch_state: BranchState,
    facts: GitFacts,
    options: StopCheckOptions,
) -> BranchStateGateDecision | None:
    """Skip the gate when either side of the comparison is protected.

    The local branch is read live, so a skip it produces always describes the
    checkout. The upstream comes from the collected snapshot instead, so its
    protection is applied only while that snapshot still describes the
    checked-out branch: a checkout that moved after collection would otherwise
    lend the current branch another branch's protected upstream and leave its
    own unpushed commits unchecked.
    """
    gate = "unpushed_commits"
    local_protection = _current_branch_protection(
        branch_state, options.config.protected_branches
    )
    local_decision = _protected_branch_skip_decision(gate, local_protection, "local")
    if local_decision is not None:
        return local_decision
    if not _snapshot_describes_checkout(facts, local_protection):
        return None
    if not _upstream_matches_snapshot(branch_state, facts):
        # The branch may have been re-pointed at another upstream after the
        # facts were collected. Skipping on the snapshot would then protect a
        # branch that currently tracks something unprotected, and its pending
        # commits would never be checked, so the gate decides normally.
        return None
    return _protected_branch_skip_decision(
        gate,
        BranchProtectionCheck(
            is_protected=facts.upstream_branch in options.config.protected_branches,
            branch=facts.upstream_branch,
        ),
        "upstream",
    )


def _upstream_matches_snapshot(branch_state: BranchState, facts: GitFacts) -> bool:
    """Whether the checkout still tracks the upstream the snapshot recorded.

    A failed or unreadable answer is treated as a mismatch: the protection
    this guards must not be applied on a snapshot that cannot be shown to
    describe the current checkout. A URL-valued upstream has no tracking ref in
    either answer, so both sides being ``None`` is a match.
    """
    current, err = branch_state.upstream_ref()
    return err is None and current == facts.upstream_ref


def _snapshot_describes_checkout(
    facts: GitFacts, live_protection: BranchProtectionCheck
) -> bool:
    """Whether the collected facts still describe the checked-out branch."""
    return facts.branch is not None and facts.branch == live_protection.branch


def unpushed_commits_gate(
    refresh: BranchStateGateDecision | UpstreamComparison,
) -> BranchStateGateDecision:
    """Decide the unpushed gate from collected upstream state.

    The refresh step has already resolved the upstream, fetched its head, and
    compared it with HEAD. This decision function performs no I/O, no port
    call, no rendering, and no logging, so it can be exercised with a prepared
    comparison and its result inspected directly. The orchestration renders
    and emits the block when the hook reports it.

    Parameters
    ----------
    refresh
        Terminal preflight decision or collected upstream comparison.

    Returns
    -------
    BranchStateGateDecision
        Decision describing whether the gate passed, skipped, or blocked.

    """
    gate = "unpushed_commits"
    if isinstance(refresh, BranchStateGateDecision):
        return refresh
    if refresh.error is not None:
        return BranchStateGateDecision(
            gate=gate,
            outcome="pass",
            error=refresh.error,
            reason="git error",
            # The label is derived from the configured remote and is safe; the
            # error's own text is Git output, which this channel must not carry.
            warning=(
                f"unpushed gate could not verify the upstream {upstream_label(refresh)}"
            ),
        )
    if not refresh.ahead:
        return BranchStateGateDecision(
            gate=gate, outcome="pass", reason="no unpushed commits"
        )
    return BranchStateGateDecision(
        gate=gate, outcome="block", reason="unpushed commits present"
    )


def _protection_from_answer(
    branch: str | None,
    error: HookError | None,
    protected_branches: tuple[str, ...],
) -> BranchProtectionCheck:
    """Build the protection answer from one branch read."""
    if error is not None:
        return BranchProtectionCheck(is_protected=False, error=error)
    if branch is None:
        return BranchProtectionCheck(is_protected=False)
    return BranchProtectionCheck(
        is_protected=branch in protected_branches,
        branch=branch,
    )


def _repository_branch_protection(
    repository: RepositoryOperations, protected_branches: tuple[str, ...]
) -> BranchProtectionCheck:
    """Return protected-branch status for the port's checked-out branch.

    The uncommitted gate asks the repository-operations port, which binds its
    root at construction, so protection is decided without a repository path in
    the gate's signature.
    """
    branch, err = repository.current_branch()
    return _protection_from_answer(branch, err, protected_branches)


def _current_branch_protection(
    branch_state: BranchState, protected_branches: tuple[str, ...]
) -> BranchProtectionCheck:
    """Return protected-branch status for the current local branch."""
    branch, err = branch_state.current_branch()
    return _protection_from_answer(branch, err, protected_branches)


def _protected_branch_skip_decision(
    gate: str,
    protection: BranchProtectionCheck,
    match_kind: typ.Literal["local", "upstream"],
) -> BranchStateGateDecision | None:
    """Return a skip/pass decision when branch protection decides the gate."""
    if protection.error is not None:
        return BranchStateGateDecision(
            gate=gate,
            outcome="pass",
            error=protection.error,
            reason="git error",
        )
    if not protection.is_protected:
        return None
    return BranchStateGateDecision(
        gate=gate,
        outcome="skip",
        matched_branch=protection.branch,
        match_kind=match_kind,
        reason=f"protected branch {protection.branch} ({match_kind})",
    )


@dataclasses.dataclass(slots=True, frozen=True)
class PrRebaseDecision:
    """The pull-request rebase gate's decision and its rendering inputs.

    Attributes
    ----------
    decision
        Gate outcome the orchestration records and emits. A block names the
        template and domain facts the formatter renders, so the decision itself
        stays free of printing and rendering.
    target_error
        Failure to read the Makefile's targets while preparing the block's
        typecheck hint. The orchestration reports it as an operator warning;
        a skip or pass leaves it ``None``.

    """

    decision: BranchStateGateDecision
    target_error: HookError | None = None


def pr_rebase_decision(  # ruff:ignore[too-many-parameters]  # the state, the two prepared values, and the ports are distinct inputs.
    state: HookState,
    options: StopCheckOptions,
    *,
    branch_state: BranchState,
    lookup_pr: PullRequestLookup,
    enumerate_targets: cabc.Callable[[], TargetAvailability],
    fetch_observer: FetchReporter,
) -> PrRebaseDecision:
    """Decide whether the open pull request's base is ahead of this branch.

    Parameters
    ----------
    state
        Hook state containing collected Git facts.
    options
        Runtime options and configuration that control whether the gate runs.
    branch_state
        Git branch-state port the checkout questions ask.
    lookup_pr
        Open-pull-request lookup with its timeout already bound.
    enumerate_targets
        Reads the declared build targets. It takes no arguments because the
        composition edge binds the repository and driver.
    fetch_observer
        Reports the base fetch to the run's observer, if one runs.

    Returns
    -------
    PrRebaseDecision
        The gate outcome, its fixed reason, the template and facts a block
        renders from, and an optional target-read failure the orchestration
        warns about. The captured checkout is compared again after the target
        read: a block is reported only while the branch and commit the lookup
        was made for are still checked out.

    """
    outcome, comparison = _pr_rebase_outcome(
        state, options, branch_state, lookup_pr, fetch_observer
    )
    if comparison is None:
        return PrRebaseDecision(
            decision=BranchStateGateDecision(
                gate="pr_rebase", outcome=outcome.kind, reason=outcome.reason
            )
        )
    facts = comparison.facts
    summary = comparison.summary

    match enumerate_targets():
        case HookError() as target_error:
            makefile_has_typecheck_target = False
        case available_targets:
            makefile_has_typecheck_target = "typecheck" in available_targets
            target_error = None
    # Reading the targets runs a command, so the checkout can move during it.
    # The block is built from the facts captured when the lookup began, so it
    # is only still a verified block while that same branch and commit are
    # checked out.
    if not _checkout_is(branch_state, comparison.checkout):
        return PrRebaseDecision(
            decision=BranchStateGateDecision(
                gate="pr_rebase",
                outcome="skip",
                reason="the checkout changed during the pull request check",
            )
        )
    return PrRebaseDecision(
        decision=BranchStateGateDecision(
            gate="pr_rebase",
            outcome="block",
            payload=BlockPayload(
                template="rebase_required.j2",
                variables={
                    "primary_remote": facts.primary_remote,
                    "base_branch": summary.base_branch,
                    "three_way_merge_is_configured": (
                        facts.three_way_merge_is_configured
                    ),
                    "makefile_has_typecheck_target": makefile_has_typecheck_target,
                },
            ),
            reason="pull request base is ahead",
        ),
        target_error=target_error,
    )


@dataclasses.dataclass(slots=True, frozen=True)
class _PrRebaseOutcome:
    """The gate's outcome and its fixed decision-log reason.

    Attributes
    ----------
    kind
        ``block`` when the base is ahead, ``pass`` when it is known not to be
        ahead, and ``skip`` when the comparison could not be determined.
    reason
        Fixed, output-free explanation recorded in the decision log.

    """

    kind: typ.Literal["pass", "skip", "block"]
    reason: str


def _pr_rebase_outcome(  # ruff:ignore[too-many-parameters,too-many-positional-parameters]  # the prepared values and the ports are distinct inputs.
    state: HookState,
    options: StopCheckOptions,
    branch_state: BranchState,
    lookup_pr: PullRequestLookup,
    fetch_observer: FetchReporter,
) -> tuple[_PrRebaseOutcome, _PrRebaseComparison | None]:
    """Decide the gate, reporting every undetermined step as a skip.

    A pass is recorded only when the base is known not to be ahead. A disabled
    gate, a missing remote, an unreadable branch or URL, no open pull request,
    a failed base fetch, or an undeterminable ancestry is a skip with its
    reason, so a failed lookup is never mistaken for a passing check.

    The comparison is returned for a block only. It carries the checkout
    captured when the lookup began, which the caller rechecks after reading
    the build targets, so a worktree that moves during that read cannot be
    reported as a verified block.
    """
    context = _pr_rebase_context(state, options, branch_state, lookup_pr)
    match context:
        case _PrRebaseComparison() as comparison:
            outcome = _pr_base_is_ahead(
                comparison.facts.primary_remote or "",
                comparison,
                branch_state,
                fetch_observer,
            )
            blocked = outcome.kind == "block"
            return outcome, (comparison if blocked else None)
        case _PrRebaseSkip(reason=reason):
            return _PrRebaseOutcome(kind="skip", reason=reason), None


@dataclasses.dataclass(slots=True, frozen=True)
class _PrCheckout:
    """The checkout a pull request lookup was made for.

    Attributes
    ----------
    branch
        Branch that was checked out when the lookup began.
    commit
        Commit ``HEAD`` named when the lookup began.

    """

    branch: str
    commit: str


@dataclasses.dataclass(slots=True, frozen=True)
class _PrRebaseComparison:
    """The PR the gate found, with the facts its prompt renders from.

    Attributes
    ----------
    facts
        Collected Git facts the pull request was looked up through.
    summary
        Located pull request whose base must be compared.
    checkout
        Branch and commit captured when the lookup began. The base is
        compared with this commit, so a checkout that moves during the fetch
        cannot change what the comparison means.

    """

    facts: GitFacts
    summary: PullRequestSummary
    checkout: _PrCheckout


@dataclasses.dataclass(slots=True, frozen=True)
class _PrRebaseSkip:
    """A step that left the gate undetermined, with its fixed reason.

    Attributes
    ----------
    reason
        Fixed, output-free explanation recorded in the decision log.

    """

    reason: str


def _pr_rebase_context(  # ruff:ignore[too-many-return-statements]  # each undetermined step reports its own fixed reason; the prepared values and ports are distinct inputs.
    state: HookState,
    options: StopCheckOptions,
    branch_state: BranchState,
    lookup_pr: PullRequestLookup,
) -> _PrRebaseComparison | _PrRebaseSkip:
    """Locate the open pull request, or report why the gate cannot decide.

    The gate is undetermined when it is disabled, no remote or branch is known,
    the remote URL cannot be read, or no open pull request matches. Each case
    names its own fixed reason so the record explains the skip rather than
    reporting a generic failure. The base fetch happens after this lookup and is
    reported through the orchestrator's fetch reporter.
    """
    if not options.config.gate_pr_rebase:
        return _PrRebaseSkip(reason="gate disabled by configuration")
    facts = _pr_rebase_facts(options, state.git_facts)
    if facts is None:
        return _PrRebaseSkip(reason="no primary remote")
    remote = facts.primary_remote
    if remote is None:
        return _PrRebaseSkip(reason="no primary remote")
    branch, _err = branch_state.current_branch()
    if branch is None:
        return _PrRebaseSkip(reason="could not determine the current branch")
    commit, _err = branch_state.head_commit()
    if commit is None:
        return _PrRebaseSkip(reason="could not determine the current commit")
    url, _err = branch_state.remote_url(remote)
    if url is None:
        return _PrRebaseSkip(reason="could not determine the remote URL")
    summary = lookup_pr(url, branch)
    if summary is None:
        return _PrRebaseSkip(reason="could not determine an open pull request")
    return _PrRebaseComparison(
        facts=facts,
        summary=summary,
        checkout=_PrCheckout(branch=branch, commit=commit),
    )


def _pr_rebase_facts(
    options: StopCheckOptions, facts: GitFacts | None
) -> GitFacts | None:
    """Return the git facts when the PR rebase gate applies, otherwise None.

    The gate applies when it is enabled and a primary remote is known.
    """
    if not options.config.gate_pr_rebase or facts is None:
        return None
    return facts if facts.primary_remote else None


def _pr_base_is_ahead(  # the remote, comparison, port and reporter are inputs.
    remote: str,
    comparison: _PrRebaseComparison,
    branch_state: BranchState,
    fetch_observer: FetchReporter,
) -> _PrRebaseOutcome:
    """Decide whether the PR base has commits beyond the local merge base.

    The remote base branch is fetched first. A failed fetch, an unresolvable
    merge base, or an undeterminable ancestry leaves the comparison
    *undetermined*: it is recorded as a skip with its fixed reason, so a failed
    lookup is never mistaken for a passing check. Only a base that is known
    not to be ahead is a pass. The fetch is a blocking command, so it is
    reported through ``fetch_observer`` with its own exit code.

    The merge base is computed against the commit captured when the lookup
    began, not live ``HEAD``, so a checkout that moves during the fetch cannot
    change what is compared. A pass or block is reported only while that
    branch and commit are still checked out; otherwise the gate is
    undetermined and says so.

    Both sides of the comparison use the base commit the pull request lookup
    reported, never the fetch's tracking ref. That ref is mutable: the fetch
    can move ``refs/remotes/<remote>/<branch>`` from the reported base to a
    newer commit, and comparing against the newer one would report a pass for
    a branch that does not contain what the pull request is based on. The
    fetch is still needed, because it is what brings the reported commit into
    the local object database; an unresolvable reported commit is an
    undetermined comparison, not a pass.
    """
    summary = comparison.summary
    checkout = comparison.checkout
    ok, _err, _fetched = branch_state.ensure_remote_branch_ref(
        remote,
        summary.base_branch,
        always_fetch=True,
        observer=fetch_observer,
    )
    if not ok:
        return _PrRebaseOutcome(
            kind="skip", reason="could not fetch the pull request base"
        )

    local_base, _err = branch_state.merge_base(summary.base_oid, commit=checkout.commit)
    if local_base is None:
        return _PrRebaseOutcome(
            kind="skip", reason="could not compute the pull request merge base"
        )
    outcome = _pr_base_relation(branch_state, local_base, summary.base_oid)
    if outcome.kind == "skip":
        return outcome
    if not _checkout_is(branch_state, checkout):
        return _PrRebaseOutcome(
            kind="skip", reason="the checkout changed during the pull request check"
        )
    return outcome


def _pr_base_relation(
    branch_state: BranchState, local_base: str, base_oid: str
) -> _PrRebaseOutcome:
    """Relate the local merge base to the pull request's base commit."""
    if local_base == base_oid:
        return _PrRebaseOutcome(kind="pass", reason="pull request base is not ahead")
    ancestor, _err = branch_state.is_ancestor(local_base, base_oid)
    if ancestor is None:
        return _PrRebaseOutcome(
            kind="skip", reason="could not compare the pull request base"
        )
    if not ancestor:
        return _PrRebaseOutcome(kind="pass", reason="pull request base is not ahead")
    return _PrRebaseOutcome(kind="block", reason="pull request base is ahead")


def _capture_checkout(branch_state: BranchState) -> _PrCheckout | None:
    """Return the branch and commit checked out now, or ``None`` if unreadable."""
    branch, _err = branch_state.current_branch()
    if branch is None:
        return None
    commit, _err = branch_state.head_commit()
    if commit is None:
        return None
    return _PrCheckout(branch=branch, commit=commit)


def _checkout_is(branch_state: BranchState, checkout: _PrCheckout) -> bool:
    """Whether the captured branch and commit are still checked out.

    The pair is read twice, and both reads must name the captured pair. A
    single read cannot rule out a checkout that moves between the branch and
    the commit query: another Git process can advance the branch after the
    first answer and before the second, and one comparison would then accept
    a branch the worktree has already left. Requiring the whole pair twice
    makes that race fail closed, at the cost of one extra query per gate.
    """
    if _capture_checkout(branch_state) != checkout:
        return False
    return _capture_checkout(branch_state) == checkout
