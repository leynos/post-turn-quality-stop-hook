"""Exercise repository preparation outcomes independent of disk policy."""

from __future__ import annotations

import contextlib
import json
import typing as typ
from unittest import mock

import pytest
from quality_support import GIT_FACTS, REPO, _unused_upstream_source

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
        with (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(
                pipeline_mod,
                "repo_root",
                return_value=(
                    None,
                    HookError("repo_root", "No such file or directory"),
                ),
            ),
        ):
            preparation = pipeline_mod.prepare_run_stop_checks(
                start_cwd,
                "origin/main",
                always_fetch=False,
                config=Config(),
            )

        match preparation:
            case state_mod.PreparationStop():
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert preparation.state.error is None, (
            f"expected no reported error but got {preparation.state.error!r}"
        )

    def test_non_repository_directory_returns_stop(self, tmp_path: Path) -> None:
        """Git's not-a-repository diagnostic is also a quiet stop."""
        with (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(
                pipeline_mod,
                "repo_root",
                return_value=(
                    None,
                    HookError("repo_root", "fatal: not a git repository"),
                ),
            ),
        ):
            preparation = pipeline_mod.prepare_run_stop_checks(
                tmp_path,
                "origin/main",
                always_fetch=False,
                config=Config(),
            )

        match preparation:
            case state_mod.PreparationStop():
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert preparation.state.error is None, (
            f"expected no reported error but got {preparation.state.error!r}"
        )

    def test_missing_git_blocks_with_a_hook_error(self) -> None:
        """A missing Git executable is reported as a blocking hook error."""
        with mock.patch.object(
            pipeline_mod, "_is_executable_available", return_value=False
        ):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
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
        assert preparation.state.ok is False, (
            f"expected an unsuccessful snapshot but got {preparation.state.ok!r}"
        )
        assert preparation.state.error == "git not found on PATH", (
            f"expected the missing-git message in the snapshot but got "
            f"{preparation.state.error!r}"
        )

    def test_changed_files_failure_keeps_merge_base_reporting(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A changed-file failure retains prepared facts in the block report."""
        options = state_mod.StopCheckOptions(always_fetch=True, max_out=12000)
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, True)
            ),
            mock.patch.object(
                pipeline_mod, "merge_base", return_value=("abc123", None)
            ),
            mock.patch.object(
                pipeline_mod,
                "changed_files",
                return_value=(None, HookError("changed_files", "git diff failed")),
            ),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=options.always_fetch,
                config=options.config,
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
        assert preparation.state.ok is False, (
            f"expected an unsuccessful snapshot but got {preparation.state.ok!r}"
        )

        with _enter_patchers(patches):
            rc = pipeline_mod.run_stop_checks(
                REPO, "origin/main", options, _unused_upstream_source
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
        merge_base = mock.Mock()
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod,
                "ensure_base_ref",
                return_value=(
                    False,
                    HookError("ensure_base_ref", "fetch failed"),
                    False,
                ),
            ),
            mock.patch.object(pipeline_mod, "merge_base", merge_base),
        )

        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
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
        assert preparation.state.ok is False, (
            f"expected an unsuccessful snapshot but got {preparation.state.ok!r}"
        )
        assert preparation.state.fetched is False, (
            f"expected no completed fetch but got {preparation.state.fetched!r}"
        )
        assert preparation.repo == REPO, (
            f"expected the resolved repository but got {preparation.repo!r}"
        )
        merge_base.assert_not_called()

    def test_merge_base_failure_retains_the_fetch_fact(self) -> None:
        """A merge-base failure blocks before enumeration and keeps fetch state."""
        changed_files = mock.Mock()
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, True)
            ),
            mock.patch.object(
                pipeline_mod,
                "merge_base",
                return_value=(None, HookError("merge_base", "no merge base")),
            ),
            mock.patch.object(pipeline_mod, "changed_files", changed_files),
        )

        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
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
        changed_files.assert_not_called()
