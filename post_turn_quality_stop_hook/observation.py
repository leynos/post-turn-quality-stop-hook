"""Report what the pipeline decided through the run's observer.

Gate functions decide; this module reports. Every gate outcome, quality
selection, and fixed operator warning the pipeline emits is routed through one
place, so adding, removing, or reordering a gate cannot change how or when an
event is recorded.

The module depends only on :class:`~post_turn_quality_stop_hook.observer.\
PipelineObserver` and the stop hook's domain types. It holds no policy of its
own: a caller supplies the decision or the fixed text, and the helpers decide
only which channel carries it. :class:`PipelineObserver` is the pipeline's
single telemetry channel; nothing here writes the standard-library logger, so a
test that substitutes an observer sees every event the run reports.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextlib

    from post_turn_quality_stop_hook.driver import BuildDriver
    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.observer import CommandToken, PipelineObserver
    from post_turn_quality_stop_hook.quality_policy import CommandResult
    from post_turn_quality_stop_hook.state import (
        BranchStateGateDecision,
        TargetSelection,
    )

#: Event family for branch-state gate telemetry. The record carries the gate
#: name and outcome that explain a skip or a block.
_BRANCH_STATE_EVENT = "branch_state_gate_{outcome}"


def record_gate_decision(
    observer: PipelineObserver, decision: BranchStateGateDecision
) -> None:
    """Record one gate decision and report its bounded telemetry.

    This is the only place the pipeline writes a gate outcome, so adding,
    removing, or reordering a gate cannot change how or when it is recorded.
    Only a skip or a block is reported as telemetry: a pass needs no operator
    attention, and reporting it would make the telemetry a second decision
    record.
    """
    observer.gate_decided(
        decision.gate, decision.outcome, decision.reason, _error_text(decision.error)
    )
    if decision.outcome in {"skip", "block"}:
        level = "block" if decision.should_block else "skip"
        observer.gate_telemetry(
            _BRANCH_STATE_EVENT.format(outcome=level),
            {
                "gate": decision.gate,
                "outcome": decision.outcome,
                "matched_branch": decision.matched_branch,
                "match_kind": decision.match_kind,
            },
        )
    # A gate that could not answer its Git query still fails open, but it must
    # not do so silently: with logging disabled the error itself is discarded,
    # so the operator gets a fixed, gate-specific warning. Any warning the gate
    # already composed is kept, and the Git diagnostic never reaches it.
    warning = decision.warning
    if warning is None and decision.error is not None:
        warning = (
            f"{decision.gate} gate could not verify its repository state;"
            " continuing without blocking"
        )
    if warning is not None:
        observer.warning(warning)
    if decision.should_block:
        # These gates return their notice rather than rendering one, so the
        # decision is marked here and emitted by the caller.
        observer.blocked(decision.reason or decision.gate)


def record_quality_decision(
    observer: PipelineObserver,
    gate: str,
    outcome: typ.Literal["pass", "skip", "block", "error"],
    reason: str | None,
) -> None:
    """Record the quality gate under quality-specific event names.

    Quality is not a branch-state gate, so its telemetry is named
    ``quality_gate_*``; the branch-state gates keep their own
    ``branch_state_gate_*`` names. Both a skip and a block remain visible.
    """
    observer.gate_decided(gate, outcome, reason, None)
    if outcome in {"skip", "block"}:
        observer.gate_telemetry(
            f"quality_gate_{outcome}",
            {"gate": gate, "outcome": outcome},
        )
    if outcome == "block":
        observer.blocked(reason or gate)


def warn_build_targets_unavailable(
    observer: PipelineObserver, error: HookError
) -> None:
    """Report that build targets could not be enumerated.

    The warning names the failed operation and its fixed phrase, never the
    error's message. Enumeration reads the repository's Makefile or
    ``Netsukefile``, so its message can carry a local path; the warning channel
    is operator-facing, and a path is not needed to act on the warning. The
    operation identifier is a fixed string the adapter chose, so it is safe.
    """
    observer.warning(
        "Could not enumerate build targets "
        f"({error.operation}): the declared targets are unavailable"
    )


def start_command(
    observer: PipelineObserver, kind: str, command: str, targets: list[str]
) -> CommandToken | None:
    """Report that a blocking command is about to start.

    The executable can come from the environment, so a caller passes the
    driver's name in its place and keeps the environment-derived path out of
    the durable record.
    """
    return observer.command_started(kind, command, targets)


def finish_command(
    observer: PipelineObserver, token: CommandToken | None, exit_code: int
) -> None:
    """Report the exit status a command actually returned."""
    observer.command_finished(token, exit_code)


def record_stage_start(
    observer: PipelineObserver, name: str
) -> contextlib.AbstractContextManager[None]:
    """Return the context manager that records one stage's start and duration."""
    return observer.stage(name)


def mark_blocked(observer: PipelineObserver, reason: str | None) -> None:
    """Record that the invocation emitted a blocking decision."""
    observer.blocked(reason)


def publish_quality_selection(
    observer: PipelineObserver, fields: cabc.Mapping[str, object]
) -> None:
    """Publish the bounded quality facts a record keeps for one evaluation."""
    observer.quality_selected(fields)


def quality_targets_run(commands: tuple[CommandResult, ...]) -> list[str]:
    """Return the present targets whose group actually started its executable.

    Each command runs one target, so attribution is per command rather than
    per group. A child that started and returned 127 itself stays included,
    because its ``launched`` flag is true, while ``run_build_targets`` reports a
    missing executable as not launched. Attributing by group instead would mark
    every target in a group as run as soon as any one of them started, which is
    what a record must not claim.

    A synthetic result names no targets, so it contributes nothing even if a
    caller supplied one with ``launched`` set.
    """
    executed: list[str] = []
    for command in commands:
        if command.launched:
            executed.extend(command.targets)
    return executed


def quality_observation_fields(  # ruff:ignore[too-many-parameters]  # each field is a distinct record input.
    *,
    build_driver: str,
    build_driver_reason: str,
    targets_requested: cabc.Iterable[str],
    targets: TargetSelection | None,
    commands: tuple[CommandResult, ...],
) -> dict[str, object]:
    """Return the bounded quality facts a record keeps for one evaluation.

    The fields are the settings and target names the run selected. No command
    output, path, or environment value reaches them, and ``build_driver_reason``
    is the fixed selection explanation the driver-selection boundary chose.
    Before enumeration succeeds there is no present-target list, so the run
    list is empty rather than claiming targets the run never selected.
    ``build_driver`` is empty when driver selection stopped the gate and no
    driver was chosen.
    """
    return {
        "build_driver": build_driver,
        "build_driver_reason": build_driver_reason,
        "targets_requested": list(targets_requested),
        # Netsuke's generated edges name outputs, and an output can be an
        # absolute path outside the repository. The enumeration is a build
        # input, but the record is a durable file that must not carry one, so
        # only plain target names are recorded and the total is reported as a
        # count. Selection still sees the whole enumeration.
        "targets_available": (
            [] if targets is None else _recordable_targets(targets.targets_available)
        ),
        "targets_available_count": (
            0 if targets is None else len(targets.targets_available)
        ),
        "targets_skipped": ([] if targets is None else list(targets.targets_skipped)),
        "targets_run": ([] if targets is None else quality_targets_run(commands)),
    }


def publish_quality_stage(  # ruff:ignore[too-many-parameters]  # observer, driver and the three snapshot inputs are distinct.
    observer: PipelineObserver,
    driver: BuildDriver,
    *,
    targets_requested: cabc.Iterable[str],
    targets: TargetSelection | None,
    commands: tuple[CommandResult, ...],
) -> None:
    """Publish the bounded facts one quality evaluation settled on.

    The quality stage and its interrupted-run publisher both describe the same
    snapshot, so both go through here. A field added to the snapshot is then
    added once, and the interrupted record and the final record cannot
    disagree about which fields exist.
    """
    publish_quality_selection(
        observer,
        quality_observation_fields(
            build_driver=driver.name,
            build_driver_reason=driver.selection_reason,
            targets_requested=targets_requested,
            targets=targets,
            commands=commands,
        ),
    )


def _recordable_targets(available: cabc.Iterable[str]) -> list[str]:
    """Return the target names a record may keep.

    A target name is recorded only when it is a plain name: no path separator,
    no drive marker, and not absolute. Netsuke enumerates the generated Ninja
    edges, whose outputs are file paths, and one outside the repository would
    otherwise put a local path into every finish record. The count reports the
    full enumeration, so a filtered name is visibly missing rather than
    silently dropped.
    """
    return [
        target
        for target in available
        if target
        and not target.startswith(("/", "\\"))
        and "/" not in target
        and "\\" not in target
        and ":" not in target
    ]


def _error_text(error: HookError | None) -> str | None:
    """Return a failure's text for the observer's bounded error category.

    The recorder reduces any failure to a fixed category, so the command output
    a Git error may carry never reaches the durable record.
    """
    return None if error is None else str(error)
