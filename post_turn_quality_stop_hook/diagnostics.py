"""Best-effort warnings that must never change the hook's decision.

Every diagnostic the hook emits goes through :func:`warn`. Logging is an
observation aid, so a missing, closed, or broken standard error must cost a
warning at most. The stream itself and the closed-descriptor guard live in
:func:`post_turn_quality_stop_hook.output.emit_operator_notice`, which keeps
the hook's JSON output stream separate from its warnings.
"""

from __future__ import annotations

from post_turn_quality_stop_hook.output import emit_operator_notice


def warn(message: str) -> None:
    """Write a fixed warning to standard error without risking the decision.

    Parameters
    ----------
    message
        Fixed text describing the failure. Callers never pass exception text,
        which could carry filesystem paths or other personal data.

    """
    try:
        emit_operator_notice(f"post-turn-quality-stop-hook: {message}")
    except OSError, ValueError:
        # A closed or broken stream cannot change the decision, and the
        # exception must not escape into the hook's result.
        return
