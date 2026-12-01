"""The decision log records each quality command boundary.

The quality stage runs one build invocation per selected target, so the record
carries a start and a finish for each target. These tests assert that shape and
that a command whose executable never started is recorded with the shared
launch-failure status rather than its synthetic one.
"""

from __future__ import annotations

import typing as typ

import pytest
from observer_support import RecordingObserver as _RecordingObserver
from pipeline_logging_support import (
    REPO,
    events_of,
    make_driver,
    netsuke_driver,
)
from quality_support import command as _command
from quality_support import enumerated

from post_turn_quality_stop_hook import launch_status as launch_status_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook.errors import HookError


class TestCommandRecording:
    """Each started command gets its own start and finish record."""

    def test_each_command_is_recorded_with_its_own_status(self) -> None:
        """A started command gets a finish record carrying its exit status."""
        observer = _RecordingObserver()
        driver = make_driver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt", "lint"}),
            run_commands=lambda _repo, _request, _max_out: _command(exit_code=1),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        starts = events_of(observer, "command_started")
        finishes = events_of(observer, "command_finished")
        # Each target is its own invocation, so two commands start and two
        # finish, one per selected target, in code order.
        assert starts == [
            ("code", "make check-fmt", ("check-fmt",)),
            ("code", "make lint", ("lint",)),
        ], f"expected one started command per target but got {starts!r}"
        assert finishes == [("code", 1), ("code", 1)], (
            f"expected one finish record per target but got {finishes!r}"
        )

    def test_make_enumeration_records_no_command(self) -> None:
        """Parsing a Makefile runs nothing, so it records no command."""
        observer = _RecordingObserver()
        driver = make_driver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt"}),
            run_commands=lambda _repo, _request, _max_out: _command(),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        starts = typ.cast(
            "list[tuple[str, str, object]]", events_of(observer, "command_started")
        )
        assert [start[0] for start in starts] == ["code"], (
            "only the build group is a command; the Makefile read is not"
        )

    def test_netsuke_enumeration_is_recorded(self) -> None:
        """Netsuke generation is a blocking command, so it is recorded."""
        observer = _RecordingObserver()
        driver = netsuke_driver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt"}),
            run_commands=lambda _repo, _request, _max_out: _command(),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        starts = [
            typ.cast("tuple[str, str, object]", start)
            for start in events_of(observer, "command_started")
        ]
        assert starts[0][:2] == ("targets", "netsuke generate"), (
            f"expected a recorded generation command but got {starts!r}"
        )

    def test_a_failing_netsuke_generation_records_its_real_exit_status(self) -> None:
        """The generation record carries the child's status, not a synthetic one.

        ``netsuke generate`` can fail for its own reasons, and the record is
        what an operator reads afterwards. Reporting a fixed ``1`` would
        describe neither a child that exited ``3`` nor a launch that never
        produced a status at all.
        """
        observer = _RecordingObserver()
        driver = netsuke_driver()
        failure = HookError("get_netsuke_targets", "generate failed")
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated(failure, exit_status=3),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "no build group may run after an enumeration failure"
            ),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        assert events_of(observer, "command_finished") == [("targets", 3)], (
            "the recorded status must be the one netsuke generate returned"
        )

    def test_a_launch_failure_records_the_launch_failure_status(self) -> None:
        """A generation that never started has no child status to record."""
        observer = _RecordingObserver()
        driver = netsuke_driver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated(
                HookError("get_netsuke_targets", "netsuke not found on PATH"),
                launched=False,
            ),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "no build group may run when netsuke cannot start"
            ),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        assert events_of(observer, "command_finished") == [
            ("targets", launch_status_mod.LAUNCH_FAILURE_STATUS)
        ], "a launch failure must be distinguishable from a status the child returned"

    def test_a_build_group_that_never_started_records_the_launch_failure(
        self,
    ) -> None:
        """A group whose executable never ran has no child status to record."""
        observer = _RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=make_driver(),
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt"}),
            run_commands=lambda _repo, _request, _max_out: _command(
                exit_code=127, launched=False
            ),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        assert events_of(observer, "command_finished") == [
            ("code", launch_status_mod.LAUNCH_FAILURE_STATUS)
        ], "a group that never started must not be recorded as a child status"

    def test_a_started_build_group_keeps_its_own_status(self) -> None:
        """A child that started and exited 127 keeps that status."""
        observer = _RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=make_driver(),
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt"}),
            run_commands=lambda _repo, _request, _max_out: _command(
                exit_code=127, launched=True
            ),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        assert events_of(observer, "command_finished") == [("code", 127)], (
            "a launched child's own status must be preserved"
        )
