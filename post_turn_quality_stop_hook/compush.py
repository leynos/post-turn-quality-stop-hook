"""The legacy commit/push reminder retained for downstream imports.

``compush_check`` predates the configuration-driven branch-state gates. It is
not part of ``run_stop_checks`` and must not become one: a run decides those
gates itself, with their own skip and block semantics. The helper stays
importable at ``post_turn_quality_stop_hook.pipeline.compush_check`` for
callers that already use it, and this module is where its Git queries live.

Keeping the helper out of the orchestrator is deliberate. ``pipeline.py``
decides the order gates run in and composes their ports, so it must not import
the Git adapter; a legacy helper whose job is three direct Git queries belongs
beside them rather than in the decision path.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook.git import (
    get_upstream_ref,
    has_uncommitted_changes,
    has_unpushed_commits,
)
from post_turn_quality_stop_hook.output import emit_blocking_decision
from post_turn_quality_stop_hook.state import BlockingDecision

if typ.TYPE_CHECKING:
    from pathlib import Path


def compush_check(repo: Path) -> int:
    """Retain the historical commit/push reminder for downstream imports.

    This compatibility helper is not part of ``run_stop_checks``. The active
    hook uses its separate configuration-driven branch-state gates.

    Parameters
    ----------
    repo
        Repository root path.

    Returns
    -------
    int
        Exit code for the hook (always zero per the legacy contract).

    """
    upstream, _err = get_upstream_ref(repo)
    upstream_name = upstream or "origin (upstream not configured)"

    dirty, err = has_uncommitted_changes(repo)
    if err is not None:
        return 0
    if dirty:
        return emit_blocking_decision(
            BlockingDecision(reason=f"Please commit and push to {upstream_name}")
        )
        return 0

    if upstream is None:
        return 0

    ahead, err = has_unpushed_commits(repo, upstream)
    if err is not None or not ahead:
        return 0

    return emit_blocking_decision(
        BlockingDecision(reason=f"Please push committed changes to {upstream_name}")
    )
