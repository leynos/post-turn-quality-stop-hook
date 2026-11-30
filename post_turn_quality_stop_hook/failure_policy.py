"""Pure classification of quality failures for the blocking decision.

This is domain policy: it chooses whether a recorded failure set blocks the
stop or is indeterminate because the disk is exhausted. It performs no
filesystem or process work; the command results arrive already classified by
the execution adapter.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.errors import HookError


class CommandFailure(typ.Protocol):
    """Structural view of one recorded command failure.

    The members are read-only properties so a frozen command result satisfies
    the protocol without requiring writable attributes.
    """

    @property
    def exit_code(self) -> int:
        """Process exit code."""
        ...

    @property
    def disk_exhausted(self) -> bool:
        """Whether the adapter classified the failure as disk exhaustion."""
        ...


def failures[CommandT: CommandFailure](
    commands: cabc.Iterable[CommandT], error: HookError | None
) -> tuple[CommandT | HookError, ...]:
    """Return the error and every non-zero command.

    A failed group is one unit: the code and Markdown groups run as separate
    commands, so a mixed failure means at least one failure is not disk
    exhaustion.
    """
    recorded: tuple[CommandT | HookError, ...] = tuple(
        command for command in commands if command.exit_code != 0
    )
    if error is None:
        return recorded
    return (error, *recorded)


def reports_disk_exhaustion(failure: CommandFailure | HookError) -> bool:
    """Return whether one recorded failure reports disk exhaustion.

    Every failure carries the adapter's classification. Command results set
    the flag from the full captured streams before truncation; enumeration
    errors set it from their captured streams, or from the message when no
    streams were captured.
    """
    return failure.disk_exhausted


def _all_exhausted(
    recorded: cabc.Iterable[CommandFailure | HookError],
) -> bool:
    """Return whether a collected failure snapshot is non-empty and exhausted."""
    snapshot = tuple(recorded)
    return bool(snapshot) and all(
        reports_disk_exhaustion(failure) for failure in snapshot
    )


def is_indeterminate[CommandT: CommandFailure](
    commands: cabc.Iterable[CommandT], error: HookError | None
) -> bool:
    """Return whether every recorded failure reports disk exhaustion."""
    return _all_exhausted(failures(commands, error))


def is_blocked[CommandT: CommandFailure](
    commands: cabc.Iterable[CommandT], error: HookError | None
) -> bool:
    """Return whether the evaluation must block the hook.

    The failures are collected once, so a caller may pass an iterator.
    """
    recorded = failures(commands, error)
    return bool(recorded) and not _all_exhausted(recorded)
