"""Run the build-target groups one quality selection resolved.

This unit answers *what ran*: it invokes the stage's command runner once per
selected target, code before Markdown, and reports each blocking command
through :mod:`post_turn_quality_stop_hook.observation` with the status the
runner returned. Selection and enumeration live in
:mod:`post_turn_quality_stop_hook.quality_targets`, so a selection can be
exercised without starting a build tool.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook import observation
from post_turn_quality_stop_hook.quality_policy import BuildTargetRequest

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.quality_policy import CommandResult
    from post_turn_quality_stop_hook.quality_stage import QualityStage
    from post_turn_quality_stop_hook.state import TargetSelection


def execute_quality_targets(
    stage: QualityStage, selection: TargetSelection
) -> tuple[CommandResult, ...]:
    """Run each selected target as its own invocation, in category order.

    One invocation per target is deliberate. A grouped make or Netsuke run
    reports a single exit status and one combined output stream, so a marker
    printed by one target could be attributed to another target's genuine
    failure. Running targets separately confines each result's evidence to its
    own invocation, so a marker cannot cross from one target to another. A
    prerequisite's output is still mixed into its target's invocation, so a
    marker within one invocation remains the documented exception. The cost is
    repeated driver startup and any shared prerequisites, paid once per hook
    run.

    Parameters
    ----------
    stage
        Repository, driver, limits, and the injected command runner.
    selection
        Present targets grouped by category.

    Returns
    -------
    tuple[CommandResult, ...]
        One result per selected target, in code-then-Markdown order.

    """
    groups = (
        ("code", selection.code_targets),
        ("markdown", selection.markdown_targets),
    )
    results: list[CommandResult] = []
    for kind, targets in groups:
        for target in targets:
            request = BuildTargetRequest(stage.driver, kind, [target])
            result = _run_build_group(stage, request)
            results.append(result)
            if result.launched:
                # Publish before the next target starts. A signal that
                # interrupts it still leaves this target in the record.
                _publish_run_targets(stage, selection, tuple(results))
    return tuple(results)


def _publish_run_targets(
    stage: QualityStage,
    selection: TargetSelection,
    commands: tuple[CommandResult, ...],
) -> None:
    """Publish the targets whose groups have started so far.

    ``quality_targets_run`` excludes a group whose executable never started,
    so a launch failure contributes no target and the distinction between "did
    not run" and "ran and failed" is preserved. The final full selection is
    published by ``evaluate_changes`` once both groups return.
    """
    if stage.observer is None:
        return
    observation.publish_quality_selection(
        stage.observer,
        observation.quality_observation_fields(
            build_driver=stage.driver.name,
            build_driver_reason=stage.driver.selection_reason,
            targets_requested=selection.targets_requested,
            targets=selection,
            commands=commands,
        ),
    )


def _run_build_group(stage: QualityStage, request: BuildTargetRequest) -> CommandResult:
    """Run one target group, reporting its start and exit status.

    The executable can come from ``POST_TURN_MAKE_BIN`` or
    ``POST_TURN_NETSUKE_BIN``, so the record names the driver in its place and
    keeps the environment-derived path out of the durable log.

    The finish record carries :func:`_recorded_status`, so a group whose
    executable never started is distinguishable from one that started and
    exited with the same number.
    """
    observer = stage.observer
    token = None
    if observer is not None:
        command = f"{request.driver.name} {' '.join(request.targets)}"
        token = observation.start_command(
            observer, request.kind, command, request.targets
        )
    result = stage.run_commands(stage.repo, request, stage.max_out)
    if observer is not None:
        observation.finish_command(observer, token, _recorded_status(result))
    return result


def _recorded_status(result: CommandResult) -> int:
    """Status a command record should carry for one build-group result.

    The domain value decides it: a group whose executable never started has no
    child status, so it reports the shared launch-failure value instead of its
    synthetic one. That keeps "did not run" distinct from "ran and exited with
    the same number" without this unit importing the process adapter.
    """
    return result.recorded_exit_status
