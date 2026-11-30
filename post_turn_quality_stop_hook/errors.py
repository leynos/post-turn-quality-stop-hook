"""Shared fallibility type for stop-hook helpers.

Helpers that make a policy decision report failure with :class:`HookError`
instead of returning ad-hoc tuples. Keeping the type free of package imports
lets every layer depend on it without creating an import cycle.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(slots=True, frozen=True)
class HookError:
    """A failure reported by a policy-bearing hook helper.

    Attributes
    ----------
    operation
        Short identifier for the operation that failed.
    message
        Human-readable failure message.
    disk_exhausted
        Whether the adapter classified the message as disk exhaustion. The
        attribute describes one invocation's captured output, not proof that
        the target itself failed for disk reasons.

    """

    operation: str
    message: str
    disk_exhausted: bool = False

    def __str__(self) -> str:
        """Return the human-readable failure message."""
        return self.message
