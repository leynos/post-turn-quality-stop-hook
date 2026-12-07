"""The quality wrapper's selection, result mapping and argument threading."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest import mock

import pytest
from observer_support import RecordingObserver
from quality_support import REPO, enumerated
from quality_support import command as _command

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as execution_mod
from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError

_QUALITY_DRIVER = driver_mod.BuildDriver(
    "make",
    "/opt/tools/make",
    "Makefile",
    selection_reason="selected by the test",
)

_QUALITY_OPTIONS = state_mod.StopCheckOptions(
    always_fetch=True,
    max_out=4321,
    build_driver="make",
    config=Config(gate_pr_rebase=False),
    min_free_mb=77,
    temp_dirs=(Path("/captured/build"),),
    build_temp_dir=Path("/captured/build-temp"),
    environ={"PATH": "/captured/bin"},
    environment_home=Path("/captured/home"),
)

_QUALITY_STATE = state_mod.HookState(
    base_ref="origin/main",
    base_commit="abc1234",
    changed_files=("src/app.py",),
    untracked_files=("new.py",),
    fetched=True,
)


def _code_selection() -> state_mod.CategorySelection:
    """Return the categories and targets one Python change requests."""
    return quality_mod.select_categories(("src/app.py",))


@dataclasses.dataclass(slots=True)
class _QualityPassRun:
    """One passing quality-wrapper invocation and its recording mocks."""

    result: object
    observer: RecordingObserver
    selection: state_mod.CategorySelection
    stage: quality_mod.QualityStage
    request: execution_mod.BuildTargetRequest
    select_categories: mock.Mock
    select_driver: mock.Mock
    evaluate: mock.Mock
    get_targets: mock.Mock
    run_targets: mock.Mock


def _run_quality_pass() -> _QualityPassRun:
    """Run the wrapper with a passing evaluation and record every boundary."""
    selection = _code_selection()
    evaluation = state_mod.QualityEvaluation(
        categories=selection.categories,
        build_driver=_QUALITY_DRIVER.name,
        targets_requested=selection.targets_requested,
        targets_present=selection.targets_requested,
        commands=(_command(),),
        worktree_may_have_changed=True,
    )
    observer = RecordingObserver()
    request = execution_mod.BuildTargetRequest(_QUALITY_DRIVER, "code", ["lint"])
    with (
        mock.patch.object(
            pipeline_mod, "select_categories", return_value=selection
        ) as select_categories,
        mock.patch.object(
            pipeline_mod,
            "select_build_driver",
            return_value=_QUALITY_DRIVER,
        ) as select_driver,
        mock.patch.object(
            pipeline_mod, "evaluate_changes", return_value=evaluation
        ) as evaluate,
        mock.patch.object(
            pipeline_mod,
            "get_build_targets",
            return_value=enumerated({"check-fmt"}),
        ) as get_targets,
        mock.patch.object(
            pipeline_mod,
            "run_build_targets",
            return_value=_command(),
        ) as run_targets,
    ):
        result = pipeline_mod.run_quality_checks_if_needed(
            _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
        )
        stage = evaluate.call_args.args[0]
        stage.enumerate_targets(REPO, _QUALITY_DRIVER)
        stage.run_commands(REPO, request, _QUALITY_OPTIONS.max_out)
    return _QualityPassRun(
        result=result,
        observer=observer,
        selection=selection,
        stage=stage,
        request=request,
        select_categories=select_categories,
        select_driver=select_driver,
        evaluate=evaluate,
        get_targets=get_targets,
        run_targets=run_targets,
    )


class TestRunQualityChecksIfNeeded:
    """The quality wrapper threads its inputs and maps every result exactly."""

    def test_a_passing_evaluation_returns_the_updated_state(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A passing evaluation returns the state and records the pass."""
        run = _run_quality_pass()

        assert run.result == dataclasses.replace(
            _QUALITY_STATE, worktree_may_have_changed=True
        ), f"expected the updated state, got {run.result!r}"
        run.select_categories.assert_called_once_with(_QUALITY_STATE.changed_files)
        run.select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        run.evaluate.assert_called_once()
        assert run.evaluate.call_args.args[1] is run.selection
        assert run.observer.decisions == [
            ("quality_checks", "pass", "quality checks passed", None)
        ], f"expected one pass decision, got {run.observer.decisions!r}"
        assert run.observer.telemetry == [], (
            f"a pass emits no telemetry, got {run.observer.telemetry!r}"
        )
        captured = capsys.readouterr()
        assert captured.out == "", "the gate must not write standard output"
        assert captured.err == "", "a passing gate is quiet"

    def test_the_stage_threads_the_driver_limits_and_environment(self) -> None:
        """The selected driver, limits and environment reach the stage."""
        run = _run_quality_pass()

        assert isinstance(run.stage, quality_mod.QualityStage)
        assert run.evaluate.call_args.args[0] is run.stage
        assert run.stage.repo == REPO
        assert run.stage.driver == _QUALITY_DRIVER
        assert run.stage.max_out == _QUALITY_OPTIONS.max_out
        assert run.stage.observer is run.observer
        run.get_targets.assert_called_once_with(
            REPO,
            _QUALITY_DRIVER,
            environ=_QUALITY_OPTIONS.environ,
            home=_QUALITY_OPTIONS.environment_home,
        )
        run.run_targets.assert_called_once_with(
            REPO,
            run.request,
            _QUALITY_OPTIONS.max_out,
            environ=_QUALITY_OPTIONS.environ,
            home=_QUALITY_OPTIONS.environment_home,
        )

    def test_a_disabled_gate_records_the_exact_skip(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A disabled gate records the skip without selecting a driver."""
        state = state_mod.HookState(changed_files=("app.py",))
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            config=Config(gate_quality_checks=False),
        )
        observer = RecordingObserver()
        with mock.patch.object(pipeline_mod, "select_build_driver") as select:
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, options, observer=observer
            )

        assert result is None, f"expected no blocking result but got {result!r}"
        select.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "gate disabled by configuration",
                None,
            )
        ], f"expected the disabled-gate decision, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected the skip telemetry, got {observer.telemetry!r}"
        assert capsys.readouterr().out == "", "expected no output"

    def test_no_requested_targets_skips_before_driver_selection(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A file list without quality categories returns quietly."""
        state = state_mod.HookState(changed_files=("README.txt",))
        observer = RecordingObserver()

        with mock.patch.object(pipeline_mod, "select_build_driver") as select_driver:
            result = pipeline_mod.run_quality_checks_if_needed(
                state, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result is None, f"expected no result, got {result!r}"
        select_driver.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no quality targets for changed files",
                None,
            )
        ], f"expected one skip decision, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected one skip telemetry record, got {observer.telemetry!r}"
        assert capsys.readouterr().out == ""

    def test_no_supported_driver_publishes_the_request_and_skips(self) -> None:
        """Automatic selection that finds nothing does not run a stage."""
        observer = RecordingObserver()
        selection = _code_selection()

        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=None
            ) as select_driver,
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result is None, f"expected no result, got {result!r}"
        select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        evaluate.assert_not_called()
        assert observer.selections == [
            {
                "build_driver": "",
                "build_driver_reason": "",
                "targets_requested": list(selection.targets_requested),
                "targets_available": [],
                "targets_available_count": 0,
                "targets_skipped": [],
                "targets_run": [],
            }
        ], f"expected the requested-target publication, got {observer.selections!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no supported build driver available",
                None,
            )
        ], f"expected the driver skip, got {observer.decisions!r}"

    def test_a_driver_selection_error_becomes_a_blocking_report(self) -> None:
        """The selection failure keeps the requested targets and its detail."""
        observer = RecordingObserver()
        selection = _code_selection()
        error = HookError("select_build_driver", "unsupported build driver: foo")

        with (
            mock.patch.object(
                pipeline_mod, "select_build_driver", return_value=error
            ) as select_driver,
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        expected = formatting_mod.quality_failure_decision(
            _QUALITY_STATE,
            state_mod.QualityReport(
                categories=selection.categories,
                targets_requested=selection.targets_requested,
                error=str(error),
            ),
        )
        assert result == expected, f"expected the complete block, got {result!r}"
        select_driver.assert_called_once_with(REPO, _QUALITY_OPTIONS)
        evaluate.assert_not_called()
        assert observer.decisions == [
            (
                "quality_checks",
                "block",
                "could not select build driver",
                None,
            )
        ], f"expected the selection block, got {observer.decisions!r}"
        assert observer.blocks == ["could not select build driver"], (
            f"expected one block marker, got {observer.blocks!r}"
        )

    def test_the_real_selection_names_an_unsupported_driver(self) -> None:
        """The configured driver reaches the real selection policy unchanged."""
        options = dataclasses.replace(_QUALITY_OPTIONS, build_driver="foo")
        observer = RecordingObserver()

        with mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate:
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, options, observer=observer
            )

        assert isinstance(result, state_mod.BlockingDecision), (
            f"expected a blocking decision, got {result!r}"
        )
        assert "Unsupported build driver 'foo'. Use auto, make, netsuke." in (
            result.reason
        ), f"expected the configured driver in the reason, got {result.reason!r}"
        evaluate.assert_not_called()

    def test_an_indeterminate_evaluation_allows_the_stop(self) -> None:
        """Disk exhaustion maps to the notice rather than a block."""
        observer = RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            targets_present=("check-fmt",),
            commands=(
                _command(
                    exit_code=1,
                    cmd="/opt/tools/make check-fmt",
                    kind="code",
                    disk_exhausted=True,
                ),
            ),
            worktree_may_have_changed=True,
        )

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == state_mod.QualityStop(
            notice=formatting_mod.disk_exhaustion_notice(REPO, ("code",))
        ), f"expected the disk-exhaustion stop, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "disk exhausted during the quality checks",
                None,
            )
        ], f"expected the indeterminate skip, got {observer.decisions!r}"
        assert observer.telemetry == [
            ("quality_gate_skip", {"gate": "quality_checks", "outcome": "skip"})
        ], f"expected one skip telemetry record, got {observer.telemetry!r}"

    def test_a_failed_command_maps_to_the_blocking_decision(self) -> None:
        """A real target failure produces the rendered quality block."""
        observer = RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("lint",),
            targets_present=("lint",),
            commands=(
                _command(
                    exit_code=2,
                    cmd="/opt/tools/make lint",
                    kind="code",
                ),
            ),
        )
        report = quality_mod.quality_report(evaluation)
        assert report is not None, "a failed command must produce a report"

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == formatting_mod.quality_failure_decision(
            _QUALITY_STATE, report
        ), f"expected the rendered quality block, got {result!r}"
        assert observer.decisions == [
            ("quality_checks", "block", "quality checks failed", None)
        ], f"expected one block decision, got {observer.decisions!r}"
        assert observer.blocks == ["quality checks failed"], (
            f"expected one block marker, got {observer.blocks!r}"
        )

    def test_an_enumeration_failure_maps_to_the_blocking_decision(self) -> None:
        """A target read failure is reported as an enumeration block."""
        observer = RecordingObserver()
        error = HookError("get_make_targets", "permission denied")
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            error=error,
        )
        report = quality_mod.quality_report(evaluation)
        assert report is not None, "an enumeration failure must produce a report"

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == formatting_mod.quality_failure_decision(
            _QUALITY_STATE, report
        ), f"expected the rendered enumeration block, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "block",
                "could not enumerate build targets",
                None,
            )
        ], f"expected the enumeration block, got {observer.decisions!r}"

    def test_an_empty_run_returns_the_state_and_records_a_skip(self) -> None:
        """A driver that declares none of the requested targets ran nothing."""
        observer = RecordingObserver()
        evaluation = state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_QUALITY_DRIVER.name,
            targets_requested=("check-fmt",),
            targets_skipped=("check-fmt",),
            commands=(),
        )

        with (
            mock.patch.object(
                pipeline_mod,
                "select_build_driver",
                return_value=_QUALITY_DRIVER,
            ),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                _QUALITY_STATE, REPO, _QUALITY_OPTIONS, observer=observer
            )

        assert result == dataclasses.replace(
            _QUALITY_STATE, worktree_may_have_changed=False
        ), f"expected the unchanged state, got {result!r}"
        assert observer.decisions == [
            (
                "quality_checks",
                "skip",
                "no requested target is declared by the build driver",
                None,
            )
        ], f"expected the empty-run skip, got {observer.decisions!r}"
