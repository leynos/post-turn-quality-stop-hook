"""Hook output adapter.

The only module that serializes a :class:`BlockingDecision` or a non-blocking
system message and writes it to standard output, and the only module that
writes an operator notice to standard error. Domain and pipeline code produce
values; this adapter owns the Claude Code wire shape, so a change to that
contract is local to one place.
"""

from __future__ import annotations

import json
import sys
import typing as typ

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.state import BlockingDecision


def serialize_blocking_decision(decision: BlockingDecision) -> str:
    """Serialize a blocking decision to the hook's JSON payload.

    Parameters
    ----------
    decision
        Decision to serialize.

    Returns
    -------
    str
        JSON document with ``decision`` before ``reason``.

    """
    payload = {"decision": decision.decision, "reason": decision.reason}
    return json.dumps(payload)


def emit_blocking_decision(
    decision: BlockingDecision,
    *,
    flush: bool = False,
    stream: typ.TextIO | None = None,
) -> int:
    """Write a blocking decision to a stream and return the hook exit code.

    Parameters
    ----------
    decision
        Decision to emit.
    flush
        Whether to flush the stream before returning. The early CLI path
        flushes before it opens the decision-log run, whose Git queries must
        not delay the payload.
    stream
        Stream to write to. ``sys.stdout`` is resolved at call time when this
        is ``None``, so a caller can redirect it after import.

    Returns
    -------
    int
        Exit code for the hook, always ``0``.

    """
    target = sys.stdout if stream is None else stream
    print(serialize_blocking_decision(decision), file=target, flush=flush)
    return 0


def emit_system_message(
    message: str,
    *,
    flush: bool = False,
    stream: typ.TextIO | None = None,
) -> int:
    """Write one non-blocking system message to the hook's stdout stream.

    Parameters
    ----------
    message
        Operator-facing explanation.
    flush
        Whether to flush the stream before returning.
    stream
        Stream to write to. ``sys.stdout`` is resolved at call time when this
        is ``None``.

    Returns
    -------
    int
        Exit code for the hook, always ``0``.

    """
    target = sys.stdout if stream is None else stream
    print(json.dumps({"systemMessage": message}), file=target, flush=flush)
    return 0


def forward_stdout(text: str, *, stream: typ.TextIO | None = None) -> None:
    """Forward already-serialized hook output to standard output.

    The failure breaker captures whatever the checks emit and writes it back
    unchanged. Routing that write through this adapter keeps every standard
    output operation in one module without re-encoding the captured text.

    Parameters
    ----------
    text
        Already-serialized output to forward.
    stream
        Stream to write to. ``sys.stdout`` is resolved at call time when this
        is ``None``.

    """
    target = sys.stdout if stream is None else stream
    target.write(text)


def emit_operator_notice(
    message: str,
    *,
    stream: typ.TextIO | None = None,
) -> None:
    """Write one operator notice to standard error.

    Standard output stays reserved for the hook's JSON contract, so a notice
    that is not a hook decision belongs on standard error.

    Parameters
    ----------
    message
        Operator-facing explanation.
    stream
        Stream to write to. ``sys.stderr`` is resolved at call time when this
        is ``None``.

    """
    target = sys.stderr if stream is None else stream
    if target is None:
        # A process started with file descriptor 2 closed has no standard
        # error. ``print`` with ``file=None`` would write to standard output,
        # which the hook reserves for its JSON payloads.
        return
    print(message, file=target)
