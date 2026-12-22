"""Shared expected values and query patches for the branch-gate tests.

The gate tests assert complete decisions, telemetry records and Git query
arguments. Building those expected values once keeps each test focused on the
path it exercises, rather than repeating the same decision shape.
"""

from __future__ import annotations

import contextlib
import typing as typ
from unittest import mock

from post_turn_quality_stop_hook import compush as compush_mod
from post_turn_quality_stop_hook import state as state_mod

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.errors import HookError


def _protected_skip(
    gate: str, branch: str, kind: typ.Literal["local", "upstream"]
) -> state_mod.BranchStateGateDecision:
    """Build the expected skip for a protected branch."""
    return state_mod.BranchStateGateDecision(
        gate=gate,
        outcome="skip",
        matched_branch=branch,
        match_kind=kind,
        reason=f"protected branch {branch} ({kind})",
    )


def _unpushed_skip(
    branch: str, kind: typ.Literal["local", "upstream"]
) -> state_mod.BranchStateGateDecision:
    """Build the expected protected-upstream skip."""
    return _protected_skip("unpushed_commits", branch, kind)


def _unpushed_pass() -> state_mod.BranchStateGateDecision:
    """Build the expected pass when nothing is ahead."""
    return state_mod.BranchStateGateDecision(
        gate="unpushed_commits", outcome="pass", reason="no unpushed commits"
    )


def _unpushed_block() -> state_mod.BranchStateGateDecision:
    """Build the expected block for unpushed commits."""
    return state_mod.BranchStateGateDecision(
        gate="unpushed_commits", outcome="block", reason="unpushed commits present"
    )


def _uncommitted_block() -> state_mod.BranchStateGateDecision:
    """Build the expected block for a dirty worktree."""
    return state_mod.BranchStateGateDecision(
        gate="uncommitted_changes",
        outcome="block",
        payload=state_mod.BlockPayload(template="uncommitted_required.j2"),
        reason="uncommitted changes present",
    )


def _disabled_skip(gate: str) -> state_mod.BranchStateGateDecision:
    """Build the expected skip for a gate disabled by configuration."""
    return state_mod.BranchStateGateDecision(
        gate=gate, outcome="skip", reason="gate disabled by configuration"
    )


def _unpushed_no_upstream() -> state_mod.BranchStateGateDecision:
    """Build the expected skip for a branch without a usable upstream."""
    return state_mod.BranchStateGateDecision(
        gate="unpushed_commits", outcome="skip", reason="no upstream configured"
    )


def _uncommitted_clean_pass() -> state_mod.BranchStateGateDecision:
    """Build the expected pass for a clean worktree."""
    return state_mod.BranchStateGateDecision(
        gate="uncommitted_changes", outcome="pass", reason="working tree clean"
    )


def _git_error_pass(
    gate: str, error: HookError, *, warning: str | None = None
) -> state_mod.BranchStateGateDecision:
    """Build the expected fail-open pass for a Git read error."""
    return state_mod.BranchStateGateDecision(
        gate=gate,
        outcome="pass",
        error=error,
        reason="git error",
        warning=warning,
    )


def _gate_telemetry(
    outcome: str,
    gate: str,
    *,
    matched_branch: str | None = None,
    match_kind: str | None = None,
) -> tuple[str, dict[str, object]]:
    """Build one expected branch-gate telemetry record."""
    return (
        f"branch_state_gate_{outcome}",
        {
            "gate": gate,
            "outcome": outcome,
            "matched_branch": matched_branch,
            "match_kind": match_kind,
        },
    )


@contextlib.contextmanager
def _compush_queries(
    *,
    upstream: tuple[str | None, str | HookError | None] = ("origin/feature", None),
    dirty: tuple[bool | None, str | HookError | None] = (True, None),
    ahead: tuple[bool | None, str | HookError | None] = (True, None),
) -> typ.Generator[tuple[mock.Mock, mock.Mock, mock.Mock]]:
    """Patch the three Git queries ``compush_check`` makes."""
    with (
        mock.patch.object(
            compush_mod, "get_upstream_ref", return_value=upstream
        ) as get_upstream,
        mock.patch.object(
            compush_mod, "has_uncommitted_changes", return_value=dirty
        ) as dirty_query,
        mock.patch.object(
            compush_mod, "has_unpushed_commits", return_value=ahead
        ) as ahead_query,
    ):
        yield get_upstream, dirty_query, ahead_query
