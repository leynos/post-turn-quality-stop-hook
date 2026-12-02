"""Hook output adapter.

The only module that serializes a :class:`BlockingDecision` and writes it to
standard output. Domain and pipeline code produce decisions; this adapter owns
the Claude Code hook payload shape, so a change to that contract is local to
one place.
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
