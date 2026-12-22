"""Filesystem probes for the free-space guard.

Every fallible write and measurement lives here, behind explicit results. The
pipeline injects a probe object so tests can replace the real filesystem
without patching module globals.
"""

from __future__ import annotations

import dataclasses
import errno
import os
import shutil
import tempfile
import typing as typ
from pathlib import Path

from post_turn_quality_stop_hook.disk_space import LowSpace

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Directory names the platform tools fall back to when no environment
#: variable names one. CPython's own candidate list, minus the environment
#: entries that the resolver already handles.
_STANDARD_TEMP_DIRS = (
    Path("/tmp"),  # ruff: ignore[hardcoded-temp-file] - probed read-only, never written
    Path("/var/tmp"),  # ruff: ignore[hardcoded-temp-file] - probed read-only, never written
    Path("/usr/tmp"),
)

#: Environment variables naming a temporary directory, in probe order.
_TEMP_DIR_VARIABLES = ("CLAUDE_CODE_TMPDIR", "TMPDIR")


@dataclasses.dataclass(slots=True, frozen=True)
class ProbeError:
    """A volume that could not be measured.

    Attributes
    ----------
    path
        Probed path.
    error
        Failure raised by the probe.

    """

    path: Path
    error: OSError


@dataclasses.dataclass(slots=True, frozen=True)
class SpaceCheck:
    """Result of probing every path that must have free space.

    Attributes
    ----------
    low
        Volumes measured below the floor, in probe order.
    errors
        Probes that failed. A failure is not evidence of a full disk, so a
        caller reports it and carries on.

    """

    low: tuple[LowSpace, ...] = ()
    errors: tuple[ProbeError, ...] = ()


@dataclasses.dataclass(slots=True, frozen=True)
class TempDirProbe:
    """Outcome of the write probe used to judge a temporary directory.

    Attributes
    ----------
    outcome
        ``usable`` when the probe file could be written, ``full`` when the
        filesystem reported ``ENOSPC``, and ``unusable`` for any other
        failure, such as a permission error.
    error
        The failure behind ``full`` or ``unusable``, when one occurred.
    cleanup_error
        A failure while closing or removing the probe file. It is reported
        beside a confirmed ``full`` outcome instead of replacing it.

    """

    outcome: typ.Literal["usable", "full", "unusable"]
    error: OSError | None = None
    cleanup_error: OSError | None = None

    @property
    def errors(self) -> tuple[OSError, ...]:
        """The distinct errors the probe recorded, in field order."""
        return tuple(
            dict.fromkeys(
                error for error in (self.error, self.cleanup_error) if error is not None
            )
        )

    @property
    def selectable(self) -> bool:
        """Whether ``tempfile`` would select the directory as its default.

        ``tempfile`` rejects a candidate when its close or unlink raises, even
        though the write succeeded. The selector therefore continues to the
        next candidate and still measures this one; ``write_succeeded``
        records the observation separately.
        """
        return self.outcome == "usable"

    @property
    def write_succeeded(self) -> bool:
        """Whether the probe's write succeeded, even if cleanup failed."""
        if self.error is not None:
            return False
        return self.outcome != "unusable" or self.cleanup_error is not None


class DiskUsage(typ.Protocol):
    """The free-space fields the policy reads from a volume measurement."""

    @property
    def free(self) -> int:
        """Free bytes on the volume."""
        ...


class TempFilesystem(typ.Protocol):
    """Filesystem operations the free-space guard needs."""

    def disk_usage(self, path: Path) -> DiskUsage:
        """Measure the volume holding ``path``."""
        ...

    def probe_temp_dir(self, path: Path) -> TempDirProbe:
        """Write and remove a probe file in ``path``."""
        ...


class SystemTempFilesystem(TempFilesystem):
    """Real filesystem implementation of :class:`TempFilesystem`."""

    @typ.override
    def disk_usage(self, path: Path) -> DiskUsage:
        """Return ``shutil.disk_usage`` for the volume holding ``path``."""
        return shutil.disk_usage(path)

    @typ.override
    def probe_temp_dir(self, path: Path) -> TempDirProbe:
        """Probe ``path`` with the module's write probe."""
        return probe_temp_dir(path)


@dataclasses.dataclass(slots=True, frozen=True)
class TempDirSelection:
    """Volumes to measure and the probe failures seen while selecting them.

    Attributes
    ----------
    paths
        Full, cleanup-rejected, and effective fallback candidates, in probe
        order.
    errors
        Probe failures collected from every candidate.

    """

    paths: tuple[Path, ...] = ()
    errors: tuple[ProbeError, ...] = ()


def resolve_temp_dirs(
    environ: cabc.Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return the temporary directories named by the environment.

    This is a pure query: it reads only the supplied mapping and touches no
    filesystem. ``CLAUDE_CODE_TMPDIR`` and ``TMPDIR`` are both returned,
    deduplicated, because a launch may set them to different volumes. Blank
    values are ignored; any other value is kept byte for byte, because a
    trailing space is a legal directory character and the build children
    receive the original value unchanged.

    The build's fallback when a named directory is unusable is decided later,
    with the repository known, by `select_conventional_temp_dirs`.

    Parameters
    ----------
    environ
        Environment mapping to read. Defaults to ``os.environ``.

    Returns
    -------
    tuple[Path, ...]
        Named temporary directories, in probe order. Empty when none is set.

    """
    env = os.environ if environ is None else environ
    values = (env.get(name, "") for name in _TEMP_DIR_VARIABLES)
    return tuple(dict.fromkeys(Path(value) for value in values if value.strip()))


def probe_temp_dir(path: Path) -> TempDirProbe:
    """Write and remove a one-byte probe file to judge a temporary directory.

    This function writes to the filesystem, so it is not a read-only query.
    Creating the file is not enough: a filesystem can allow an empty file and
    fail when data is written. A byte is written before the file is removed,
    mirroring the proof ``tempfile`` itself uses. ``ENOSPC`` is reported as
    ``full``; any other failure is ``unusable`` and carries its error.

    Parameters
    ----------
    path
        Directory to probe.

    Returns
    -------
    TempDirProbe
        The outcome and, when it failed, the error.

    """
    try:
        descriptor, name = tempfile.mkstemp(dir=path)
    except OSError as exc:
        outcome = "full" if exc.errno == errno.ENOSPC else "unusable"
        return TempDirProbe(outcome, exc)
    outcome = "usable"
    error: OSError | None = None
    try:
        os.write(descriptor, b"x")
    except OSError as exc:
        outcome = "full" if exc.errno == errno.ENOSPC else "unusable"
        error = exc
    cleanup_error = _close_and_remove(descriptor, name)
    if error is None and cleanup_error is not None:
        # The probe file could not be removed. The outcome stays ``unusable``
        # so callers do not mistake a dirty probe for a clean one, but the
        # successful write is kept in ``error``'s absence and the cleanup
        # failure has its own field.
        return TempDirProbe("unusable", None, cleanup_error)
    return TempDirProbe(outcome, error, cleanup_error)


def _close_and_remove(descriptor: int, name: str) -> OSError | None:
    """Close and remove a probe file, returning the first cleanup failure."""
    cleanup_error: OSError | None = None
    try:
        os.close(descriptor)
    except OSError as exc:
        cleanup_error = exc
    try:
        Path(name).unlink()
    except OSError as exc:
        # ``tempfile`` rejects a candidate whenever its unlink raises, and a
        # missing probe file is still an unlink failure for that decision.
        if cleanup_error is None:
            cleanup_error = exc
    return cleanup_error


def probe_conventional_temp_dirs(
    base: Path | None = None,
    environ: cabc.Mapping[str, str] | None = None,
    *,
    filesystem: TempFilesystem | None = None,
) -> TempDirSelection:
    """Probe the temporary volumes a build or gate can use.

    A build whose ``TMPDIR`` is unusable falls back in the order ``TEMP``,
    ``TMP``, then the conventional platform directories. The candidates are
    probed by writing a one-byte file, so this function is fallible in the same
    way that decision is. An inaccessible candidate is skipped, because the
    build skips it too. A full candidate is skipped by the build, but a gate
    may still write to it directly, so it is returned as well. The first
    writable candidate is the build's effective fallback and ends the search.
    A candidate whose write succeeded but whose probe file could not be
    cleaned up is rejected by ``tempfile``, so the search continues; the
    candidate is still returned so its volume is measured, and its cleanup
    error is logged.

    Parameters
    ----------
    base
        Build working directory used to resolve relative candidate values.
    environ
        Environment mapping to read. Defaults to ``os.environ``.
    filesystem
        Port used for write probes. Defaults to the real filesystem.

    Returns
    -------
    TempDirSelection
        Full and rejected candidates encountered before the effective
        fallback, followed by that fallback, plus every probe failure. Full
        and rejected candidates alone when no candidate is selectable, and
        empty when no candidate exists.

    """
    env = os.environ if environ is None else environ
    probe_filesystem = filesystem or SystemTempFilesystem()
    named = (
        Path(value)
        for value in (env.get(name, "") for name in ("TEMP", "TMP"))
        if value.strip()
    )
    candidates = tuple(dict.fromkeys((*named, *_STANDARD_TEMP_DIRS)))
    full: list[Path] = []
    rejected: list[Path] = []
    errors: list[ProbeError] = []
    for path in candidates:
        candidate = path if path.is_absolute() or base is None else base / path
        if not candidate.is_dir():
            continue
        probe = probe_filesystem.probe_temp_dir(candidate)
        errors.extend(ProbeError(candidate, error) for error in probe.errors)
        if probe.selectable:
            return TempDirSelection((*full, *rejected, candidate), tuple(errors))
        if probe.outcome == "full":
            full.append(candidate)
        elif probe.write_succeeded:
            # ``tempfile`` rejects a directory whose cleanup failed, but a gate
            # may still write there, so its volume is measured too.
            rejected.append(candidate)
    return TempDirSelection((*full, *rejected), tuple(errors))


def check_free_space(
    paths: cabc.Iterable[Path],
    *,
    minimum_bytes: int,
    filesystem: TempFilesystem | None = None,
) -> SpaceCheck:
    """Measure each path's volume and report those below the floor.

    Repeated paths are probed once, so the same volume is never reported
    twice. A probe failure is collected rather than raised: the caller cannot
    conclude the disk is full from a path it could not read.

    Parameters
    ----------
    paths
        Paths to measure, in reporting order.
    minimum_bytes
        Strict free-space floor. A volume with exactly this much free space is
        not low.
    filesystem
        Port used for volume measurements. Defaults to the real filesystem.

    Returns
    -------
    SpaceCheck
        Low volumes and probe failures.

    """
    usage_filesystem = filesystem or SystemTempFilesystem()
    low: list[LowSpace] = []
    errors: list[ProbeError] = []
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        try:
            free = usage_filesystem.disk_usage(path).free
        except OSError as exc:
            errors.append(ProbeError(path=path, error=exc))
            continue
        if free < minimum_bytes:
            low.append(LowSpace(path=path, free_bytes=free))
    return SpaceCheck(low=tuple(low), errors=tuple(errors))
