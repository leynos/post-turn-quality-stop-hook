"""Shared values for the feature-focused pipeline test modules.

The orchestration tests were split by feature so each module stays a coherent
unit. Preparation and the branch-gate suite still need the same prepared
``GitFacts`` value, so it lives here rather than being copied into both.
"""

from __future__ import annotations

from post_turn_quality_stop_hook.state import GitFacts

#: Base ref the preparation tests compare against.
PREPARATION_BASE_REF = "upstream/develop"

#: Merge base the prepared port returns.
PREPARATION_COMMIT = "abc1234"

#: Changed and untracked paths the prepared operations return.
PREPARATION_FILES = ("b.py", "a.md")
PREPARATION_UNTRACKED = ("new.py",)


def preparation_facts(primary_remote: str | None = "upstream") -> GitFacts:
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
