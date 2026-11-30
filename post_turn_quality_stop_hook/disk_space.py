"""Pure free-space policy for the stop hook.

The values and threshold decision are domain policy: no filesystem access,
environment reads, or output parsing. Probes live in `disk_probe`; output
classification lives in `exhaustion`.
"""

from __future__ import annotations

import dataclasses
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

_BYTES_PER_MIB = 1024 * 1024


@dataclasses.dataclass(slots=True, frozen=True)
class LowSpace:
    """A volume measured below the configured free-space floor.

    Attributes
    ----------
    path
        Probed path that sits on the volume.
    free_bytes
        Free bytes reported for that volume.

    """

    path: Path
    free_bytes: int


@dataclasses.dataclass(slots=True, frozen=True)
class FreeSpacePolicy:
    """The volumes and floor the free-space probe applies.

    Grouping them keeps the preparation boundary to one keyword argument, and
    keeps "no policy" expressible as ``None`` rather than a magic threshold.

    Attributes
    ----------
    min_free_mb
        Free-space floor in mebibytes. Zero disables the probe.
    temp_dirs
        Temporary directories whose volumes must be measured, in probe order.
    build_temp_dir
        The directory named by ``TMPDIR`` for the build, when set. Only this
        value decides whether ``tempfile`` falls back for the build; a
        separate Claude Code scratch directory does not.

    """

    min_free_mb: int
    temp_dirs: tuple[Path, ...] = ()
    build_temp_dir: Path | None = None

    @property
    def is_enabled(self) -> bool:
        """Whether the floor requires a probe."""
        return self.min_free_mb > 0


def min_free_bytes(megabytes: int) -> int:
    """Convert a mebibyte threshold to bytes."""
    return megabytes * _BYTES_PER_MIB
