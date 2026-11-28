"""Exercise the free-space probe's skip, warning, and ample-space paths."""

from __future__ import annotations

import contextlib
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from quality_support import GIT_FACTS, REPO

from post_turn_quality_stop_hook import disk_space as disk_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config

if typ.TYPE_CHECKING:
    import collections.abc as cabc

TESTING_FREE_BYTES = 1024**4


def _usage(free: int) -> types.SimpleNamespace:
    """Build the part of ``shutil.disk_usage``'s result the policy reads."""
    return types.SimpleNamespace(total=free, used=0, free=free)


def _enter_patchers(
    patches: cabc.Iterable[contextlib.AbstractContextManager[object]],
) -> contextlib.ExitStack:
    """Enter every patcher and return the owning stack."""
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        return stack.pop_all()


class TestFreeSpaceProbe:
    """Probe outcomes at the preparation boundary."""

    def test_ample_space_proceeds_to_git_facts(self) -> None:
        """A threshold met by both volumes leaves preparation unchanged."""
        collect = mock.Mock(return_value=GIT_FACTS)
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(pipeline_mod, "collect_git_facts", collect),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, False)
            ),
            mock.patch.object(
                pipeline_mod, "merge_base", return_value=("abc123", None)
            ),
            mock.patch.object(pipeline_mod, "changed_files", return_value=((), None)),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                free_space=disk_mod.FreeSpacePolicy(100, (Path("/scratch/tmp"),)),
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        collect.assert_called_once()

    @pytest.mark.parametrize(
        "free_space",
        [
            None,
            disk_mod.FreeSpacePolicy(0, (Path("/scratch/tmp"),)),
        ],
        ids=["no-policy", "zero-threshold"],
    )
    def test_probe_is_skipped_without_a_threshold(
        self, free_space: disk_mod.FreeSpacePolicy | None
    ) -> None:
        """Omitting the policy, or setting a zero floor, never probes."""
        probe = mock.Mock()
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(disk_mod.shutil, "disk_usage", probe),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, False)
            ),
            mock.patch.object(
                pipeline_mod, "merge_base", return_value=("abc123", None)
            ),
            mock.patch.object(pipeline_mod, "changed_files", return_value=((), None)),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                free_space=free_space,
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        probe.assert_not_called()

    def test_probe_failure_is_logged_and_preparation_continues(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        """An unreadable volume cannot be judged full, so the hook continues."""
        error = OSError("No such file or directory")
        probe = mock.Mock(side_effect=error)
        patches = (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(disk_mod.shutil, "disk_usage", probe),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, False)
            ),
            mock.patch.object(
                pipeline_mod, "merge_base", return_value=("abc123", None)
            ),
            mock.patch.object(pipeline_mod, "changed_files", return_value=((), None)),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                free_space=disk_mod.FreeSpacePolicy(100, (tmp_path,), tmp_path),
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        records = [r for r in caplog.records if r.name == pipeline_mod.__name__]
        messages = [r.getMessage() for r in records]
        assert messages == [
            f"Could not read free space for {REPO}: {error}",
            f"Could not read free space for {tmp_path}: {error}",
        ], f"expected one warning per unreadable volume but got {messages!r}"
