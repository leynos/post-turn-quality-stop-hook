"""The quality gate reports each target and command through the log.

The stage runs one invocation per target, so these tests assert the record
shape that contract produces: a selection published before and after the run,
and one command boundary per selected target.
"""

from __future__ import annotations

import contextlib
import typing as typ
from unittest import mock

from observer_support import RecordingObserver as _RecordingObserver
from pipeline_logging_support import (
    QUALITY_SELECTION_PUBLISHES,
    REPO,
    events_of,
    make_driver,
    telemetry_events,
)
from quality_support import command as _command
from quality_support import enumerated

from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError

# ---------------------------------------------------------------------------
# Quality decisions and their telemetry
# ---------------------------------------------------------------------------


class TestQualityRecording:
    """The quality gate records under quality-specific event names."""

    def test_a_quality_skip_is_recorded_under_its_own_event(self) -> None:
        """A quality skip is named ``quality_gate_skip``, not a branch event."""
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_quality_checks=False),
        )

        result = pipeline_mod.run_quality_checks_if_needed(
            state, REPO, options, observer=observer
        )

        assert result is None
        events = telemetry_events(observer)
        assert events == ["quality_gate_skip"], (
            f"expected only the quality event but got {events!r}"
        )
        assert not any(
            str(event).startswith("branch_state_gate_") for event in events
        ), "a quality skip must not be reported as a branch-state gate"
        decisions = events_of(observer, "gate_decided")
        assert decisions == [
            ("quality_checks", "skip", "gate disabled by configuration", None)
        ]

    def test_a_quality_block_is_recorded_and_marked(self) -> None:
        """A failing quality target records a block and marks the run."""
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        driver = make_driver()
        failing = _command(exit_code=1)
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(
                pipeline_mod,
                "get_build_targets",
                return_value=enumerated({"check-fmt", "lint", "typecheck"}),
            ),
            mock.patch.object(pipeline_mod, "run_build_targets", return_value=failing),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.BlockingDecision), (
            f"expected a blocking decision but got {result!r}"
        )
        assert result.decision == "block"
        events = telemetry_events(observer)
        assert events == ["quality_gate_block"], (
            f"expected the quality block event but got {events!r}"
        )
        assert events_of(observer, "blocked") == ["quality checks failed"]

    def test_a_quality_pass_is_recorded_without_telemetry(self) -> None:
        """A pass is recorded as a gate decision but needs no telemetry."""
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=make_driver()
            ),
            mock.patch.object(
                pipeline_mod,
                "get_build_targets",
                return_value=enumerated({"check-fmt", "lint", "typecheck"}),
            ),
            mock.patch.object(
                pipeline_mod, "run_build_targets", return_value=_command()
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.HookState), (
            f"expected the updated state but got {result!r}"
        )
        assert events_of(observer, "telemetry") == []
        assert events_of(observer, "gate_decided") == [
            ("quality_checks", "pass", "quality checks passed", None)
        ]

    def test_disk_exhaustion_is_recorded_as_a_skip(self) -> None:
        """An indeterminate run is not a pass and not a block.

        The stop is allowed because the agent cannot free space for itself, so
        recording "quality checks passed" would claim a verdict the run never
        reached, and recording a block would contradict the allowance.
        """
        observer = _RecordingObserver()
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        exhausted = _command(kind="code", exit_code=1, cmd="lint", disk_exhausted=True)
        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=make_driver()
            ),
            mock.patch.object(
                pipeline_mod, "get_build_targets", return_value=enumerated({"lint"})
            ),
            mock.patch.object(
                pipeline_mod, "run_build_targets", return_value=exhausted
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.QualityStop), (
            "disk exhaustion must allow the stop"
        )
        assert events_of(observer, "gate_decided") == [
            ("quality_checks", "skip", "disk exhausted during the quality checks", None)
        ]

    def test_quality_selection_facts_reach_the_observer(self) -> None:
        """The selection the stage made is published as bounded fields."""
        observer = _RecordingObserver()
        driver = make_driver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=lambda _repo, _driver: enumerated({"check-fmt", "lint"}),
            run_commands=lambda _repo, _request, _max_out: _command(),
            observer=observer,
        )

        quality_mod.evaluate_changes(
            stage, quality_mod.select_categories(("src/app.py",))
        )

        selections = typ.cast(
            "list[dict[str, object]]", events_of(observer, "quality_selected")
        )
        assert len(selections) == QUALITY_SELECTION_PUBLISHES, (
            "the driver and request list are published before enumeration, each"
            " completed target is published before the next starts, and the final"
            f" selection follows, got {selections!r}"
        )
        early = selections[0]
        assert early["build_driver"] == "make"
        assert early["build_driver_reason"] == "selected by configuration", (
            "the fixed selection reason must reach the record"
        )
        assert early["targets_requested"] == ["check-fmt", "lint", "typecheck"]
        assert early["targets_available"] == [], (
            "nothing is available before enumeration has run"
        )
        fields = selections[-1]
        assert fields["build_driver"] == "make"
        assert fields["build_driver_reason"] == "selected by configuration"
        assert fields["targets_requested"] == ["check-fmt", "lint", "typecheck"]
        assert fields["targets_available"] == ["check-fmt", "lint"]
        assert fields["targets_skipped"] == ["typecheck"]

    def _selected(
        self,
        observer: _RecordingObserver,
        *,
        select_driver: object,
        targets: set[str] | HookError | None = None,
    ) -> (
        state_mod.BlockingDecision | state_mod.QualityStop | state_mod.HookState | None
    ):
        """Run the quality gate with prepared driver and target answers."""
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        targets_patch = (
            mock.patch.object(
                pipeline_mod, "get_build_targets", return_value=enumerated(targets)
            )
            if targets is not None
            else contextlib.nullcontext()
        )
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", select_driver),
            targets_patch,
        ):
            return pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

    def test_a_driver_selection_failure_records_the_requested_targets(self) -> None:
        """The request list survives a stop before any target is enumerated."""
        observer = _RecordingObserver()
        error = HookError("select_build_driver", "netsuke not found")

        result = self._selected(observer, select_driver=mock.Mock(return_value=error))

        assert result is not None
        selections = typ.cast(
            "list[dict[str, object]]", events_of(observer, "quality_selected")
        )
        assert len(selections) == 1, (
            f"expected the request list to be published but got {selections!r}"
        )
        assert selections[0]["build_driver"] == "", (
            "no driver was selected, so the field must stay empty"
        )
        assert selections[0]["targets_requested"] == [
            "check-fmt",
            "lint",
            "typecheck",
        ]
        assert selections[0]["targets_available"] == []
        assert selections[0]["targets_skipped"] == []
        assert selections[0]["targets_run"] == []
        assert events_of(observer, "gate_decided") == [
            ("quality_checks", "block", "could not select build driver", None)
        ]

    def test_no_supported_driver_records_the_requested_targets(self) -> None:
        """An auto run that finds no driver still records what was requested."""
        observer = _RecordingObserver()

        result = self._selected(observer, select_driver=mock.Mock(return_value=None))

        assert result is None
        selections = typ.cast(
            "list[dict[str, object]]", events_of(observer, "quality_selected")
        )
        assert len(selections) == 1, (
            f"expected the request list to be published but got {selections!r}"
        )
        assert selections[0]["targets_requested"] == [
            "check-fmt",
            "lint",
            "typecheck",
        ]
        assert selections[0]["targets_run"] == []
        assert events_of(observer, "gate_decided") == [
            ("quality_checks", "skip", "no supported build driver available", None)
        ]

    def test_no_requested_target_ran_is_recorded_as_a_skip(self) -> None:
        """A stop where none of the requested targets ran is not a pass.

        The driver declares a target the change never requested, so no command
        runs. Recording "quality checks passed" would claim checks that never
        executed; the gate is recorded as a skip stating that instead.
        """
        observer = _RecordingObserver()

        result = self._selected(
            observer,
            select_driver=mock.Mock(return_value=make_driver()),
            targets={"release"},
        )

        assert isinstance(result, state_mod.HookState), "no block may be emitted"
        assert events_of(observer, "gate_decided") == [
            (
                "quality_checks",
                "skip",
                "no requested target is declared by the build driver",
                None,
            )
        ], "the fixed pass text must not be used when no command ran"
        assert telemetry_events(observer) == ["quality_gate_skip"]
