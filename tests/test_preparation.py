"""Exercise repository preparation outcomes independent of disk policy."""

from __future__ import annotations

import contextlib
import json
import typing as typ

import pytest
from branch_support import gate_ports
from observer_support import no_warnings as _no_warnings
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
    import collections.abc as cabc
    from pathlib import Path


def _enter_patchers(
    patches: cabc.Iterable[contextlib.AbstractContextManager[object]],
) -> contextlib.ExitStack:
    """Enter every patcher and return the owning stack."""
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        return stack.pop_all()


class TestPreparationOutcomes:
    """Preparation blocks and stops that do not depend on free space."""

    def test_missing_working_directory_returns_stop(self, tmp_path: Path) -> None:
        """A missing working directory is a quiet non-repository stop."""
        start_cwd = tmp_path / "missing"
        preparation_port = FakePreparation(
            root=None, root_error=HookError("repo_root", "No such file or directory")
        )
        preparation = pipeline_mod.prepare_run_stop_checks(
            start_cwd,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=preparation_port,
            repository_operations_for=UnusedRepositoryOperationsFactory(),
        )

        match preparation:
            case state_mod.PreparationStop():
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert preparation.notice is None, (
            f"expected a quiet stop but got {preparation.notice!r}"
        )

    def test_non_repository_directory_returns_stop(self, tmp_path: Path) -> None:
        """Git's not-a-repository diagnostic is also a quiet stop."""
        preparation_port = FakePreparation(
            root=None, root_error=HookError("repo_root", "fatal: not a git repository")
        )
        preparation = pipeline_mod.prepare_run_stop_checks(
            tmp_path,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=preparation_port,
            repository_operations_for=UnusedRepositoryOperationsFactory(),
        )

        match preparation:
            case state_mod.PreparationStop():
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert preparation.notice is None, (
            f"expected a quiet stop but got {preparation.notice!r}"
        )

    def test_missing_git_blocks_with_a_hook_error(self) -> None:
        """A missing Git executable is reported as a blocking hook error."""
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=FakePreparation(git_present=False),
            repository_operations_for=UnusedRepositoryOperationsFactory(),
        )

        match preparation:
            case state_mod.PreparationBlock():
                pass
            case _:
                pytest.fail(f"expected a block outcome but got {preparation!r}")
        assert preparation.error.operation == "prepare_run_stop_checks", (
            f"expected the prepare operation but got {preparation.error.operation!r}"
        )
        assert str(preparation.error) == "git not found on PATH", (
            f"expected the missing-git message but got {str(preparation.error)!r}"
        )
        assert preparation.blocking.decision == "block", (
            f"expected a blocking decision but got {preparation.blocking!r}"
        )
        assert "Error: git not found on PATH" in preparation.blocking.reason, (
            f"expected the missing-git message in the decision but got "
            f"{preparation.blocking.reason!r}"
        )

    def test_changed_files_failure_keeps_merge_base_reporting(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A changed-file failure retains prepared facts in the block report."""
        options = state_mod.StopCheckOptions(always_fetch=True, max_out=12000)
        preparation_port = FakePreparation(root=REPO, fetched=True)
        operations = FakeRepositoryOperations(
            changed=None, changed_error=HookError("changed_files", "git diff failed")
        )
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=options.always_fetch,
            config=options.config,
            preparation=preparation_port,
            repository_operations_for=repository_factory(operations),
        )

        match preparation:
            case state_mod.PreparationBlock():
                pass
            case _:
                pytest.fail(f"expected a block outcome but got {preparation!r}")
        assert preparation.error.operation == "changed_files", (
            f"expected the changed_files operation but got "
            f"{preparation.error.operation!r}"
        )
        assert preparation.repo == REPO, (
            f"expected the resolved repository but got {preparation.repo!r}"
        )
        assert str(preparation.error) == "git diff failed", (
            f"expected the diff failure message but got {str(preparation.error)!r}"
        )
        assert preparation.state.base_commit == "abc123", (
            f"expected the merge base to be retained but got "
            f"{preparation.state.base_commit!r}"
        )
        assert preparation.state.fetched is True, (
            f"expected the fetch fact to be retained but got "
            f"{preparation.state.fetched!r}"
        )
        assert "Error: git diff failed" in preparation.blocking.reason, (
            f"expected the diff failure in the decision but got "
            f"{preparation.blocking.reason!r}"
        )

        rc = pipeline_mod.run_stop_checks(
            REPO,
            "origin/main",
            options,
            _unused_upstream_source,
            branch_gate_ports_for=lambda _repo: gate_ports(),
            preparation_for=preparation_factory(preparation_port),
            repository_facts_source=UnusedRepositoryFacts(),
            repository_operations_for=repository_factory(operations),
            warn=_no_warnings,
        )

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "Diff base: origin/main (abc123)" in payload["reason"], (
            f"expected the retained merge base in the reason but got "
            f"{payload['reason']!r}"
        )
        assert "Error: git diff failed" in payload["reason"], (
            f"expected the diff failure in the reason but got {payload['reason']!r}"
        )

    def test_base_ref_failure_blocks_without_running_commands(self) -> None:
        """A failed base-ref fetch blocks and records the fetch state."""
        preparation_port = FakePreparation(
            root=REPO,
            base_ok=False,
            base_error=HookError("ensure_base_ref", "fetch failed"),
        )
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=preparation_port,
            repository_operations_for=UnusedRepositoryOperationsFactory(),
        )

        match preparation:
            case state_mod.PreparationBlock():
                pass
            case _:
                pytest.fail(f"expected a block outcome but got {preparation!r}")
        assert preparation.error.operation == "ensure_base_ref", (
            f"expected ensure_base_ref but got {preparation.error.operation!r}"
        )
        assert str(preparation.error) == "fetch failed", (
            f"expected the fetch failure but got {str(preparation.error)!r}"
        )
        assert "Error: fetch failed" in preparation.blocking.reason, (
            f"expected the fetch failure in the decision but got "
            f"{preparation.blocking.reason!r}"
        )
        assert preparation.state.fetched is False, (
            f"expected no completed fetch but got {preparation.state.fetched!r}"
        )
        assert preparation.repo == REPO, (
            f"expected the resolved repository but got {preparation.repo!r}"
        )
        assert "merge_base" not in preparation_port.calls, (
            "a failed base-ref check must stop before the merge base is read,"
            f" but the port answered {preparation_port.calls!r}"
        )

    def test_merge_base_failure_retains_the_fetch_fact(self) -> None:
        """A merge-base failure blocks before enumeration and keeps fetch state."""
        preparation_port = FakePreparation(
            root=REPO,
            fetched=True,
            base_commit=None,
            merge_error=HookError("merge_base", "no merge base"),
        )
        operations = FakeRepositoryOperations()
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=preparation_port,
            repository_operations_for=repository_factory(operations),
        )

        match preparation:
            case state_mod.PreparationBlock():
                pass
            case _:
                pytest.fail(f"expected a block outcome but got {preparation!r}")
        assert preparation.error.operation == "merge_base", (
            f"expected merge_base but got {preparation.error.operation!r}"
        )
        assert str(preparation.error) == "no merge base", (
            f"expected the merge-base failure but got {str(preparation.error)!r}"
        )
        assert preparation.state.fetched is True, (
            f"expected the completed fetch to be retained but got "
            f"{preparation.state.fetched!r}"
        )
        assert operations.calls == [], (
            "a merge-base failure must stop before changed paths are read,"
            f" but the port answered {operations.calls!r}"
        )
