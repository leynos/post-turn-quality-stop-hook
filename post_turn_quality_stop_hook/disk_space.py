"""Free-space policy for the stop hook.

A stop hook that runs quality gates has nothing to gain from blocking the stop
when the disk is full: no agent action can free space, so every retry fails the
same way. This module owns the pure decision about whether a volume is too full
to work in, the environment rule for locating the temporary directory, and the
classification of a failed command's output as disk exhaustion. Probing is done
through ``shutil.disk_usage`` but never raises: an unreadable volume is
reported, not guessed at.
"""

from __future__ import annotations

import dataclasses
import os
import re
import shutil
import tempfile
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Conservative default free-space floor, in mebibytes. Quality gates that
#: write caches and build output fail well below this, and the value is small
#: enough that a healthy machine never trips it.
DEFAULT_MIN_FREE_MB = 100

_BYTES_PER_KIB = 1024
_BYTES_PER_MIB = _BYTES_PER_KIB * _BYTES_PER_KIB

#: Unambiguous failure text, matched line by line.
_DISK_EXHAUSTION = re.compile(
    r"no space left on device|\bos error 28\b",
    re.IGNORECASE,
)

#: A line that is only the errno name reports a write failure. Requiring
#: column zero keeps a Python traceback's indented source excerpt, which can
#: also be a bare ``ENOSPC``, out of the classification.
_STANDALONE_ENOSPC = re.compile(r"^enospc$", re.IGNORECASE)

#: A line that asserts or compares against the phrase is describing an
#: expected value, not reporting a write failure: ``assert message == "No
#: space left on device"``. The pattern requires assertion or label syntax, so
#: a path such as ``/repo/expected/output`` does not suppress a real report.
_EXPECTATION = re.compile(
    r"(?:^|\s)assert(?:ion)?(?:\s|\()"
    r"|\b(?:expected|actual|wanted?)\s*[:=]"
    r"|==|!=",
    re.IGNORECASE,
)

#: Words that mark a line as an error report rather than source code. A
#: traceback source excerpt such as ``raise RuntimeError(ENOSPC)`` has a
#: report shape but none of these.
_ENOSPC_CONTEXT = re.compile(
    r"\b(?:errno|error|errors|write|writes|writing|written|failed|failure"
    r"|disk|space)\b",
    re.IGNORECASE,
)

#: Shapes in which ``ENOSPC`` is the reported error value rather than an
#: identifier that a diagnostic happens to name: introduced by a colon,
#: equals sign, ``errno``, or an opening bracket; wrapped in brackets or
#: followed by a colon; or following a write/failure verb. An identifier
#: diagnostic such as ``Undefined name ENOSPC`` or ``has no attribute
#: "ENOSPC"`` matches none of these shapes.
_ENOSPC_REPORT = re.compile(
    r"(?::|=|\(|\berrno\b[^\n]{0,8}?)\s*enospc\b"
    r"|\benospc\b\s*(?:\)|\]|:)"
    r"|\b(?:write|writes|writing|written|failed|failure)\b[^\n]{0,16}?\benospc\b",
    re.IGNORECASE,
)

#: A report shape can still be an identifier diagnostic, as in ``error:
#: ENOSPC is not defined``. The phrase immediately after the token says so.
_ENOSPC_MENTION = re.compile(
    r"\benospc\b\s*(?:is\s+)?(?:not\s+(?:defined|declared|used)"
    r"|undefined|undeclared)\b",
    re.IGNORECASE,
)

_BINARY_UNITS = ("KiB", "MiB", "GiB", "TiB")

#: Environment variables that can name the temporary directory, in probe order.
#: Both are probed because a launch may set them to different volumes.
_TEMP_DIR_VARIABLES = ("CLAUDE_CODE_TMPDIR", "TMPDIR")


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

    """

    min_free_mb: int
    temp_dirs: tuple[Path, ...] = ()

    @property
    def is_enabled(self) -> bool:
        """Whether the floor requires a probe."""
        return self.min_free_mb > 0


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


def resolve_temp_dirs(
    environ: cabc.Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return every temporary volume the build targets may write to.

    Two variables can name the temporary directory, and a launch may set both
    to different volumes: ``CLAUDE_CODE_TMPDIR`` is Claude Code's own scratch
    directory, while the build subprocesses inherit ``TMPDIR`` unchanged and
    the tools they run read ``TMPDIR``. Measuring only one of them would let a
    full volume go unnoticed, so both are returned, deduplicated, in probe
    order. Blank values are ignored rather than becoming a relative path.

    A process read also includes the platform default, because a launch that
    sets only ``CLAUDE_CODE_TMPDIR`` still leaves its children writing to the
    platform directory. ``tempfile.gettempdir`` proves a candidate by writing
    to it, which raises once no directory is usable — a full disk is exactly
    when that happens — so a failed resolution yields no candidate rather than
    an exception that would cost the whole guard. An injected mapping never
    reads process state, so its result depends only on the values supplied.

    Parameters
    ----------
    environ
        Environment mapping to read. Defaults to ``os.environ``.

    Returns
    -------
    tuple[Path, ...]
        Distinct temporary directories to measure, in probe order. Empty when
        every candidate is unknown.

    """
    env = os.environ if environ is None else environ
    named = (
        Path(value)
        for value in (env.get(name, "") for name in _TEMP_DIR_VARIABLES)
        # Blank values fall through; any other value is kept byte for byte,
        # because a trailing space is a legal directory character and the
        # build children receive the original value unchanged.
        if value.strip()
    )
    dirs = tuple(dict.fromkeys(named))
    if environ is not None:
        return dirs
    return tuple(dict.fromkeys((*dirs, *_platform_temp_dir())))


def _platform_temp_dir() -> tuple[Path, ...]:
    """Return the platform default temporary directory, or no candidates."""
    try:
        return (Path(tempfile.gettempdir()),)
    except OSError:
        return ()


def min_free_bytes(megabytes: int) -> int:
    """Convert a mebibyte threshold to bytes."""
    return megabytes * _BYTES_PER_MIB


def check_free_space(paths: cabc.Iterable[Path], *, minimum_bytes: int) -> SpaceCheck:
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

    Returns
    -------
    SpaceCheck
        Low volumes and probe failures.

    """
    low: list[LowSpace] = []
    errors: list[ProbeError] = []
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        try:
            free = shutil.disk_usage(path).free
        except OSError as exc:
            errors.append(ProbeError(path=path, error=exc))
            continue
        if free < minimum_bytes:
            low.append(LowSpace(path=path, free_bytes=free))
    return SpaceCheck(low=tuple(low), errors=tuple(errors))


def shows_disk_exhaustion(text: str) -> bool:
    """Return whether captured output reports a full disk.

    The output is judged line by line, with at most four searches per line,
    so a long or blank-heavy stream cannot make the scan quadratic. A line
    that asserts or compares against the phrase is an expectation, not
    evidence, and keeps its ordinary failure authority.
    """
    return any(_line_reports_exhaustion(line) for line in text.splitlines())


def _line_reports_exhaustion(line: str) -> bool:
    """Return whether one output line reports disk exhaustion.

    Expectations are rejected first: a line that states what a failure should
    look like is evidence about the test, not about the disk. ``ENOSPC`` then
    needs both a report shape and an error, write, or disk word, which keeps
    source code such as ``raise RuntimeError(ENOSPC)`` out.
    """
    if _STANDALONE_ENOSPC.match(line):
        return True
    if _EXPECTATION.search(line):
        return False
    if _DISK_EXHAUSTION.search(line):
        return True
    if not _ENOSPC_REPORT.search(line):
        return False
    if not _ENOSPC_CONTEXT.search(line):
        return False
    return not _ENOSPC_MENTION.search(line)


def format_bytes(size: int) -> str:
    """Render a byte count in binary units with one decimal place.

    Whole bytes stay whole: ``0 B`` reads better than ``0.0 B``. Sizes above
    the largest listed unit keep that unit, so the number stays readable
    without inventing a unit name.
    """
    if size < _BYTES_PER_KIB:
        return f"{size} B"
    value = float(size)
    for unit in _BINARY_UNITS:
        value /= _BYTES_PER_KIB
        if value < _BYTES_PER_KIB:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} {_BINARY_UNITS[-1]}"
