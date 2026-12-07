"""Preparation with the real Git adapter for unusual working directories."""

from __future__ import annotations

import json
import typing as typ

import pytest
from branch_support import gate_ports
from observer_support import no_warnings
from quality_support import (
    UnusedRepositoryFacts,
    UnusedRepositoryOperationsFactory,
    _unused_upstream_source,
)

from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.observer import NullObserver
from post_turn_quality_stop_hook.preparation_git import GitRepositoryPreparation

if typ.TYPE_CHECKING:
    from pathlib import Path

_BASE_REF = "origin/main"


def test_a_deleted_working_directory_is_a_quiet_stop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git cannot start in a deleted directory, so the stop is quiet."""
    start_cwd = tmp_path / "deleted"
    start_cwd.mkdir()
    start_cwd.rmdir()

    outcome = pipeline_mod.prepare_run_stop_checks(
        start_cwd,
        _BASE_REF,
        always_fetch=False,
        config=Config(),
        preparation=GitRepositoryPreparation(NullObserver(no_warnings)),
        repository_operations_for=UnusedRepositoryOperationsFactory(),
    )

    assert outcome == state_mod.PreparationStop(
        state=state_mod.HookState(base_ref=_BASE_REF), notice=None, reason=None
    ), f"expected the quiet stop, got {outcome!r}"

    rc = pipeline_mod.run_stop_checks(
        start_cwd,
        _BASE_REF,
        state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        _unused_upstream_source,
        branch_gate_ports_for=lambda _repo: gate_ports(),
        preparation_for=GitRepositoryPreparation,
        repository_facts_source=UnusedRepositoryFacts(),
        repository_operations_for=UnusedRepositoryOperationsFactory(),
        warn=no_warnings,
    )

    captured = capsys.readouterr()
    assert rc == 0, f"expected the quiet stop to exit 0, got {rc!r}"
    assert captured.out == "", "a quiet stop writes no stdout"
    assert captured.err == "", "a quiet stop writes no stderr"


def test_a_regular_file_working_directory_emits_block_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file cannot be a working directory, so preparation blocks."""
    start_cwd = tmp_path / "not-a-directory"
    start_cwd.write_text("data", encoding="utf-8")

    outcome = pipeline_mod.prepare_run_stop_checks(
        start_cwd,
        _BASE_REF,
        always_fetch=False,
        config=Config(),
        preparation=GitRepositoryPreparation(NullObserver(no_warnings)),
        repository_operations_for=UnusedRepositoryOperationsFactory(),
    )

    assert isinstance(outcome, state_mod.PreparationBlock), (
        f"expected a preparation block, got {outcome!r}"
    )
    assert outcome.error.operation == "repo_root", (
        f"expected the root operation, got {outcome.error.operation!r}"
    )
    assert "Not a directory" in outcome.error.message, (
        f"expected the file diagnostic, got {outcome.error.message!r}"
    )
    assert outcome.repo is None, "the failed root has no repository"

    rc = pipeline_mod.run_stop_checks(
        start_cwd,
        _BASE_REF,
        state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        _unused_upstream_source,
        branch_gate_ports_for=lambda _repo: gate_ports(),
        preparation_for=GitRepositoryPreparation,
        repository_facts_source=UnusedRepositoryFacts(),
        repository_operations_for=UnusedRepositoryOperationsFactory(),
        warn=no_warnings,
    )

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0, f"expected the block to exit 0, got {rc!r}"
    assert payload["decision"] == "block", (
        f"expected a blocking payload, got {payload!r}"
    )
    assert "Post-turn checks failed." in payload["reason"], (
        f"expected the preparation reason, got {payload['reason']!r}"
    )
    assert "Error: " in payload["reason"], (
        f"expected the file diagnostic, got {payload['reason']!r}"
    )
    assert "Not a directory" in payload["reason"], (
        f"expected the file diagnostic in the emitted reason, got {payload['reason']!r}"
    )
    assert f"Diff base: {_BASE_REF} (?)" in payload["reason"], (
        f"expected the unresolved diff base, got {payload['reason']!r}"
    )
