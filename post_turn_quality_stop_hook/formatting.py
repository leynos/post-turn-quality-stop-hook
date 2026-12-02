"""Blocking-reason rendering for the stop hook.

Formats the human-readable reason carried by a
:class:`~.state.BlockingDecision` from the repository facts and the quality
report. Rendering is pure: this module never writes to a stream. Serializing
and emitting the decision belongs to :mod:`post_turn_quality_stop_hook.output`.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook.quality_policy import (
    MAX_CHANGED_FILES_IN_REASON,
    CommandResult,
)
from post_turn_quality_stop_hook.state import BlockingDecision, QualityReport
from post_turn_quality_stop_hook.templates import render
from post_turn_quality_stop_hook.upstream_label import upstream_label

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from post_turn_quality_stop_hook.disk_space import LowSpace
    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.state import BranchStateGateDecision, HookState
    from post_turn_quality_stop_hook.upstream_port import UpstreamComparison


def _detected_category_labels(categories: cabc.Set[str]) -> list[str]:
    """Return human-readable labels for detected change categories."""
    labels: list[str] = []
    if "code" in categories:
        labels.append("Code")
    if "markdown" in categories:
        labels.append("Markdown")
    return labels


def _format_changed_files(state: HookState) -> list[str]:
    """Format the changed-file section for a blocking reason."""
    base_ref = state.base_ref or "?"
    changed = state.changed_files
    lines = ["", f"Changed files vs {base_ref}: {len(changed)}"]
    lines.extend(f"- {path}" for path in changed[:MAX_CHANGED_FILES_IN_REASON])
    if len(changed) > MAX_CHANGED_FILES_IN_REASON:
        remaining = len(changed) - MAX_CHANGED_FILES_IN_REASON
        lines.append(f"- ... (+{remaining} more)")
    return lines


def _format_target_summary(report: QualityReport) -> list[str]:
    """Format requested, run, and skipped build targets."""
    lines: list[str] = []
    if report.build_driver:
        lines.extend(("", f"Build driver: {report.build_driver}"))
    if report.targets_requested:
        lines.extend((
            "",
            "Requested build targets: " + " ".join(report.targets_requested),
        ))
    if report.targets_present:
        lines.append("Targets present: " + " ".join(report.targets_present))
    if report.targets_run:
        lines.append("Targets run: " + " ".join(report.targets_run))
    if report.targets_skipped:
        lines.append("Targets skipped (missing): " + " ".join(report.targets_skipped))
    return lines


def _format_command_failure(command: CommandResult) -> list[str]:
    """Format one failed command for the blocking reason."""
    cmd = command.cmd
    code = command.exit_code
    combined = "\n".join([x for x in [command.stdout, command.stderr] if x]).strip()
    return [
        "",
        f"Command failed (exit {code}): {cmd}",
        "```",
        combined or "(no output captured)",
        "```",
    ]


def _format_failure_header(state: HookState, error: str | None) -> list[str]:
    """Format the opening lines shared by quality and preparation failures."""
    lines: list[str] = ["Post-turn checks failed."]

    if error:
        lines.extend(("", f"Error: {error}"))

    base_ref = state.base_ref or "?"
    base_commit = state.base_commit or "?"
    lines.extend(("", f"Diff base: {base_ref} ({base_commit})"))
    lines.extend(_format_changed_files(state))
    return lines


def _format_failure_footer() -> list[str]:
    """Format the closing instruction shared by every blocking reason."""
    return [
        "",
        "Fix the failures above. The checks will re-run at the end of the next turn.",
    ]


def format_reason(state: HookState, report: QualityReport) -> str:
    """Format a blocking reason for hook output.

    The function is pure: it reads its two inputs and returns text. Read the
    repository facts from ``state`` and the reporting fields from ``report``.

    Parameters
    ----------
    state
        Domain facts describing the repository state.
    report
        Quality-stage reporting fields.

    Returns
    -------
    str
        Human-readable reason string.

    """
    lines = _format_failure_header(state, report.error)

    detected = _detected_category_labels(report.categories)
    if detected:
        lines.extend(("", "Detected change types: " + ", ".join(detected)))

    lines.extend(_format_target_summary(report))

    failures = [command for command in report.commands if command.exit_code != 0]
    for command in failures:
        lines.extend(_format_command_failure(command))

    lines.extend(_format_failure_footer())
    return "\n".join(lines)


def quality_failure_decision(
    state: HookState, report: QualityReport
) -> BlockingDecision:
    """Build the blocking decision for a failed quality stage.

    Parameters
    ----------
    state
        Domain facts describing the repository state.
    report
        Quality-stage reporting fields, including the failure.

    Returns
    -------
    BlockingDecision
        Decision whose reason is the rendered quality report.

    """
    return BlockingDecision(reason=format_reason(state, report))


def preparation_failure_decision(
    state: HookState, error: HookError
) -> BlockingDecision:
    """Build the blocking decision for a failed preparation step.

    Preparation has its own decision builder so the pipeline does not reach
    into the quality-stage path to render a preparation failure.

    Parameters
    ----------
    state
        Domain facts assembled before the failure.
    error
        Failure that blocked preparation.

    Returns
    -------
    BlockingDecision
        Decision naming the failure, with no quality fields.

    """
    lines = _format_failure_header(state, str(error))
    lines.extend(_format_failure_footer())
    return BlockingDecision(reason="\n".join(lines))


def decision_blocking(
    decision: BranchStateGateDecision,
) -> BlockingDecision | None:
    """Render a branch-gate payload as a blocking decision.

    The gate decides which template and domain facts apply; rendering happens
    at the output boundary, so no gate imports a template engine.

    Parameters
    ----------
    decision
        Gate decision carrying an optional payload.

    Returns
    -------
    BlockingDecision | None
        Rendered decision, or ``None`` when the gate does not block.

    """
    payload = decision.payload
    if payload is None:
        return None
    return BlockingDecision(reason=render(payload.template, **payload.variables))


def unpushed_blocking_decision(
    comparison: UpstreamComparison,
) -> BlockingDecision:
    """Render the blocking decision for a blocked upstream comparison.

    Parameters
    ----------
    comparison
        Refreshed comparison the gate decided to block on.

    Returns
    -------
    BlockingDecision
        Decision naming the upstream the branch must be pushed to.

    """
    return BlockingDecision(
        reason=render("unpushed_required.j2", upstream_ref=upstream_label(comparison))
    )


def _single_line(text: str) -> str:
    """Escape line breaks so a rendered notice stays on one stderr line."""
    return text.replace("\r", "\\r").replace("\n", "\\n")


def low_space_notice(low: cabc.Iterable[LowSpace]) -> str:
    """Render the non-blocking notice for volumes below the free-space floor.

    Parameters
    ----------
    low
        Volumes measured below the floor, in probe order.

    Returns
    -------
    str
        One-line operator notice.

    """
    volumes = ", ".join(
        f"{_single_line(str(space.path))} has {format_bytes(space.free_bytes)} free"
        for space in low
    )
    return f"quality gates skipped: {volumes}; free disk space and re-run"


def disk_exhaustion_notice(repo: Path, groups: cabc.Iterable[str]) -> str:
    """Render the non-blocking notice for an indeterminate quality run.

    Parameters
    ----------
    repo
        Repository whose quality gates could not decide.
    groups
        Target groups whose commands failed with disk exhaustion.

    Returns
    -------
    str
        One-line operator notice naming the affected groups.

    """
    affected = ", ".join(dict.fromkeys(groups))
    cause = (
        f"while running {affected} targets"
        if affected
        else "while reading build targets"
    )
    return (
        f"quality gates skipped: {_single_line(str(repo))} reported disk "
        f"exhaustion {cause} (No space left on device); "
        "free disk space and re-run"
    )


_BYTES_PER_KIB = 1024
_BINARY_UNITS = ("KiB", "MiB", "GiB", "TiB")


def format_bytes(size: int) -> str:
    """Render a byte count in binary units with one decimal place.

    Whole bytes stay whole: ``0 B`` reads better than ``0.0 B``. Sizes above
    the largest listed unit keep that unit, so the number stays readable
    without inventing a unit name.

    Parameters
    ----------
    size
        Byte count to render. Negative values are rendered as a negative
        number of bytes rather than being clamped.

    Returns
    -------
    str
        Human-readable size using binary units.

    """
    if size < _BYTES_PER_KIB:
        return f"{size} B"
    value = float(size)
    for unit in _BINARY_UNITS:
        value /= _BYTES_PER_KIB
        if value < _BYTES_PER_KIB:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} {_BINARY_UNITS[-1]}"
