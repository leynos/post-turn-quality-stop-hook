"""Exercise the free-space probe's skip, warning, and ample-space paths."""

from __future__ import annotations

import contextlib
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from preparation_support import FakePreparation
from quality_support import REPO, FakeRepositoryOperations, repository_factory

from post_turn_quality_stop_hook import disk_probe as probe_mod
from post_turn_quality_stop_hook import disk_space as policy_mod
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


@pytest.fixture
def git_preparation() -> FakePreparation:
    """Supply prepared Git answers so preparation reaches the free-space outcome.

    The port is the double the pipeline was refactored to accept, so no module
    attribute is patched. Yields that port so a test can assert that
    preparation continued past the probe by checking the questions it
    answered. Disk behaviour stays local to each test.
    """
    return FakePreparation(root=REPO)


class TestFreeSpaceProbe:
    """Probe outcomes at the preparation boundary."""

    def test_ample_space_proceeds_to_git_facts(
        self, git_preparation: FakePreparation
    ) -> None:
        """A threshold met by both volumes leaves preparation unchanged."""
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=git_preparation,
            repository_operations_for=repository_factory(
                FakeRepositoryOperations(changed=())
            ),
            free_space=policy_mod.FreeSpacePolicy(100, (Path("/scratch/tmp"),)),
        )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        assert git_preparation.calls == [
            "git_available",
            "repository_root",
            "collect_facts",
            "ensure_base_ref",
            "merge_base",
        ], f"expected every preparation question but got {git_preparation.calls!r}"

    @pytest.mark.parametrize(
        "free_space",
        [
            None,
            policy_mod.FreeSpacePolicy(0, (Path("/scratch/tmp"),)),
        ],
        ids=["no-policy", "zero-threshold"],
    )
    def test_probe_is_skipped_without_a_threshold(
        self,
        git_preparation: FakePreparation,
        free_space: policy_mod.FreeSpacePolicy | None,
    ) -> None:
        """Omitting the policy, or setting a zero floor, never probes."""
        probe = mock.Mock()
        with mock.patch.object(probe_mod.shutil, "disk_usage", probe):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=git_preparation,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=free_space,
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        probe.assert_not_called()

    def test_probe_failure_is_logged_and_preparation_continues(
        self,
        git_preparation: FakePreparation,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
    ) -> None:
        """An unreadable volume cannot be judged full, so the hook continues."""
        error = OSError("No such file or directory")
        probe = mock.Mock(side_effect=error)
        with mock.patch.object(probe_mod.shutil, "disk_usage", probe):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=git_preparation,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (tmp_path,), tmp_path),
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
