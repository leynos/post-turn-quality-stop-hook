"""Shared fixtures for quality-stage and pipeline tests."""

from __future__ import annotations

import dataclasses
import typing as typ
from pathlib import Path
from unittest import mock

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream as upstream_mod
from post_turn_quality_stop_hook.git_facts import GitFacts

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.errors import HookError

REPO = Path("/fake/repo")


@dataclasses.dataclass(slots=True)
class QualityRun:
    """Captured boundaries from one quality-stage run."""

    rc: int
    run_targets: mock.Mock
    uncommitted: mock.Mock
    unpushed: mock.Mock
    rebase: mock.Mock


GIT_FACTS = GitFacts(
    primary_remote="origin",
    upstream_ref="origin/feature",
    pr_base_local_ref=None,
    local_base_commit=None,
    three_way_merge_is_configured=False,
)


def command(
    kind: str = "code",
    exit_code: int = 0,
    cmd: str = "make lint",
    *,
    disk_exhausted: bool = False,
) -> exec_mod.CommandResult:
    """Build a command result for a quality evaluation."""
    return exec_mod.CommandResult(
        kind=kind,
        cmd=cmd,
        exit_code=exit_code,
        stdout="" if exit_code == 0 else "boom",
        stderr="",
        disk_exhausted=disk_exhausted,
    )


def _unused_upstream_source(
    _repo: Path, _facts: GitFacts | None
) -> upstream_mod.GitUpstreamHeadSource:
    """Build a port that these paths must never consult."""
    return upstream_mod.GitUpstreamHeadSource(
        _repo,
        _facts,
        refresh_upstream=True,
        fetch_timeout_seconds=10.0,
    )


def run_stop_checks_with_quality(
    targets: set[str] | HookError,
    run_results: list[exec_mod.CommandResult]
    | cabc.Callable[[Path, exec_mod.BuildTargetRequest, int], exec_mod.CommandResult],
    *,
    changed_files: list[str] | None = None,
) -> QualityRun:
    """Run stop checks with real quality units and patched boundaries."""
    changed = (
        ["src/app.py", "docs/users-guide.md"]
        if changed_files is None
        else changed_files
    )
    driver = driver_mod.BuildDriver("make", "make", "Makefile")
    passing = pipeline_mod.BranchStateGateDecision(gate="test", outcome="pass")
    target_value = targets
    with (
        mock.patch.object(pipeline_mod, "_is_executable_available", return_value=True),
        mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
        mock.patch.object(pipeline_mod, "collect_git_facts", return_value=GIT_FACTS),
        mock.patch.object(
            pipeline_mod, "ensure_base_ref", return_value=(True, None, False)
        ),
        mock.patch.object(pipeline_mod, "merge_base", return_value=("abc123", None)),
        mock.patch.object(pipeline_mod, "changed_files", return_value=(changed, None)),
        mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
        mock.patch.object(pipeline_mod, "get_build_targets", return_value=target_value),
        mock.patch.object(
            pipeline_mod, "run_build_targets", side_effect=run_results
        ) as run_targets,
        mock.patch.object(
            pipeline_mod,
            "uncommitted_changes_gate",
            return_value=passing,
        ) as uncommitted,
        mock.patch.object(
            pipeline_mod,
            "unpushed_commits_gate",
            return_value=passing,
        ) as unpushed,
        mock.patch.object(pipeline_mod, "pr_rebase_check", return_value=0) as rebase,
    ):
        rc = pipeline_mod.run_stop_checks(
            REPO,
            "origin/main",
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            _unused_upstream_source,
        )
    return QualityRun(
        rc=rc,
        run_targets=run_targets,
        uncommitted=uncommitted,
        unpushed=unpushed,
        rebase=rebase,
    )
