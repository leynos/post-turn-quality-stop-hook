"""Prepared values shared by the pull-request rebase gate tests."""

from __future__ import annotations

import typing as typ

from branch_support import FakeBranchState, gate_ports, pull_request

from post_turn_quality_stop_hook.state import GitFacts, HookState

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.branch_state_port import BranchGatePorts
    from post_turn_quality_stop_hook.errors import HookError


def state(*, three_way: bool = False, primary_remote: str = "origin") -> HookState:
    """Return hook state whose facts name the primary remote."""
    return HookState(
        git_facts=GitFacts(
            primary_remote=primary_remote,
            upstream_ref=f"{primary_remote}/feature",
            pr_base_local_ref=None,
            local_base_commit="base",
            three_way_merge_is_configured=three_way,
        )
    )


def facts(*, primary_remote: str | None = "origin") -> GitFacts:
    """Return collected Git facts naming ``primary_remote``."""
    return GitFacts(
        primary_remote=primary_remote,
        upstream_ref=None,
        pr_base_local_ref=None,
        local_base_commit=None,
        three_way_merge_is_configured=False,
    )


def ports(
    *,
    branch_state: FakeBranchState | None = None,
    available: frozenset[str] | HookError | None = None,
) -> BranchGatePorts:
    """Return ports that locate one open pull request."""
    return gate_ports(
        branch_state or FakeBranchState(),
        summary=pull_request(),
        available=available,
    )
