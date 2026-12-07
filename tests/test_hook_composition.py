"""Exercise the hook's composition edge for the pull-request lookup."""

from __future__ import annotations

import typing as typ
from unittest import mock

from post_turn_quality_stop_hook import hook
from post_turn_quality_stop_hook.pull_request import PullRequestSummary

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_the_lookup_binds_the_configured_timeout(tmp_path: Path) -> None:
    """The composed lookup forwards the configured GitHub timeout."""
    process = hook.ProcessSnapshot(environ={}, home=tmp_path, cwd=None)
    ports_for = hook._branch_gate_ports_factory(
        hook.Config(github_timeout_seconds=7.5), process=process
    )
    ports = ports_for(tmp_path)
    summary = PullRequestSummary(number=1, base_branch="main", base_oid="base-oid")

    with mock.patch.object(hook, "lookup_pr", return_value=summary) as lookup:
        result = ports.lookup_pull_request("git@github.com:owner/repo.git", "feature-x")

    lookup.assert_called_once_with(
        "git@github.com:owner/repo.git", "feature-x", timeout=7.5
    )
    assert result is summary
