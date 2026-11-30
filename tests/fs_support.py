"""Test double for the free-space filesystem port."""

from __future__ import annotations

import dataclasses
import types
import typing as typ

from post_turn_quality_stop_hook.disk_probe import DiskUsage, TempDirProbe

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

#: Free space the double reports when no usage callable is supplied.
TESTING_FREE_BYTES = 1024**4


@dataclasses.dataclass(slots=True)
class FakeFilesystem:
    """Replace the real volume measurements and write probes.

    Attributes
    ----------
    usage
        Callable returning an object with a ``free`` attribute, or ``None`` to
        report :data:`TESTING_FREE_BYTES` for every path.
    probe
        Callable returning a :class:`TempDirProbe`, or ``None`` to report a
        clean writable directory for every path.

    """

    usage: cabc.Callable[[Path], DiskUsage] | None = None
    probe: cabc.Callable[[Path], TempDirProbe] | None = None
    default_free: int = TESTING_FREE_BYTES

    def disk_usage(self, path: Path) -> DiskUsage:
        """Return the arranged usage for ``path`` or an ample default."""
        if self.usage is not None:
            return self.usage(path)
        return typ.cast(
            "DiskUsage",
            types.SimpleNamespace(
                total=self.default_free, used=0, free=self.default_free
            ),
        )

    def probe_temp_dir(self, path: Path) -> TempDirProbe:
        """Return the arranged probe for ``path`` or a clean usable result."""
        if self.probe is not None:
            return self.probe(path)
        return TempDirProbe("usable")
