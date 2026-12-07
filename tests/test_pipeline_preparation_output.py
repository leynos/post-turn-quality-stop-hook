"""The emitted blocking JSON for preparation failures.

These tests drive the real output adapter and parse the payload, so the block
decision, the failure text and the diff base are checked independently of the
formatter that produced the block value.
"""

from __future__ import annotations

import dataclasses
import json
import typing as typ
from unittest import mock

import pytest
from branch_support import gate_ports
from observer_support import no_warnings
from pipeline_test_support import PREPARATION_BASE_REF, PREPARATION_COMMIT
from preparation_support import FakePreparation, preparation_factory
from quality_support import (
    REPO,
    FakeRepositoryOperations,
    UnusedRepositoryFacts,
    UnusedRepositoryOperationsFactory,
    _unused_upstream_source,
    repository_factory,
)

from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from pathlib import Path


@dataclasses.dataclass(slots=True)
class _EmittedFailure:
    """One preparation failure that must reach standard output as JSON."""

    preparation: FakePreparation
    operations: FakeRepositoryOperations
    expected_error: str
    expected_commit: str | None


_EMITTED_FAILURES = [
    _EmittedFailure(
        preparation=FakePreparation(git_present=False),
        operations=FakeRepositoryOperations(),
        expected_error="git not found on PATH",
        expected_commit=None,
    ),
    _EmittedFailure(
        preparation=FakePreparation(
            root=None, root_error=HookError("repo_root", "permission denied")
        ),
        operations=FakeRepositoryOperations(),
        expected_error="permission denied",
        expected_commit=None,
    ),
    _EmittedFailure(
        preparation=FakePreparation(
            root=REPO,
            base_ok=False,
            base_error=HookError("ensure_base_ref", "fetch failed"),
            fetched=True,
        ),
        operations=FakeRepositoryOperations(),
        expected_error="fetch failed",
        expected_commit=None,
    ),
    _EmittedFailure(
        preparation=FakePreparation(
            root=REPO,
            base_commit=None,
            merge_error=HookError("merge_base", "no merge base"),
            fetched=True,
        ),
        operations=FakeRepositoryOperations(),
        expected_error="no merge base",
        expected_commit=None,
    ),
    _EmittedFailure(
        preparation=FakePreparation(
            root=REPO,
            base_commit=PREPARATION_COMMIT,
            fetched=True,
        ),
        operations=FakeRepositoryOperations(
            changed=None, changed_error=HookError("changed_files", "git diff failed")
        ),
        expected_error="git diff failed",
        expected_commit=PREPARATION_COMMIT,
    ),
]

_EMITTED_FAILURE_IDS = [
    "missing-git",
    "unexpected-root-error",
    "base-ref-failure",
    "merge-base-failure",
    "changed-files-failure",
]


@pytest.mark.parametrize("case", _EMITTED_FAILURES, ids=_EMITTED_FAILURE_IDS)
def test_a_preparation_failure_emits_independent_block_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: _EmittedFailure,
) -> None:
    """The emitted payload names the block, error and diff base."""
    outcome = pipeline_mod.prepare_run_stop_checks(
        tmp_path,
        PREPARATION_BASE_REF,
        always_fetch=False,
        config=Config(),
        preparation=case.preparation,
        repository_operations_for=repository_factory(case.operations),
    )
    assert isinstance(outcome, state_mod.PreparationBlock), (
        f"expected a preparation block, got {outcome!r}"
    )

    with mock.patch.object(
        pipeline_mod, "prepare_run_stop_checks", return_value=outcome
    ):
        rc = pipeline_mod.run_stop_checks(
            tmp_path,
            PREPARATION_BASE_REF,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
            _unused_upstream_source,
            branch_gate_ports_for=lambda _repo: gate_ports(),
            preparation_for=preparation_factory(case.preparation),
            repository_facts_source=UnusedRepositoryFacts(),
            repository_operations_for=UnusedRepositoryOperationsFactory(),
            warn=no_warnings,
        )

    captured = capsys.readouterr()
    assert rc == 0, f"expected the hook to allow the stop, got {rc!r}"
    assert captured.err == "", (
        f"a preparation block writes no stderr, got {captured.err!r}"
    )
    payload = json.loads(captured.out)
    assert payload["decision"] == "block", (
        f"expected a blocking payload, got {payload!r}"
    )
    assert f"Error: {case.expected_error}" in payload["reason"], (
        f"expected the failure in the reason, got {payload['reason']!r}"
    )
    commit = case.expected_commit or "?"
    diff_base = f"Diff base: {PREPARATION_BASE_REF} ({commit})"
    assert diff_base in payload["reason"], (
        f"expected {diff_base!r} in the reason, got {payload['reason']!r}"
    )
