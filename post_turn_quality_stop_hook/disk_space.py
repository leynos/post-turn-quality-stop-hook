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

import contextlib
import dataclasses
import errno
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
#: column zero keeps a traceback's indented source excerpt out.
_STANDALONE_ENOSPC = re.compile(r"^enospc$", re.IGNORECASE)

#: Shapes in which ``ENOSPC`` is the reported error value: introduced by a
#: colon, equals sign, ``errno``, or an opening bracket; wrapped or followed by
#: a colon; or following a write/failure verb. A quoted identifier or a
#: traceback source excerpt matches none of these.
_ENOSPC_REPORT = re.compile(
    r"(?::|=|\(|\berrno\b[^\n]{0,8}?)\s*enospc\b"
    r"|\benospc\b\s*(?:\)|\]|:)"
    r"|\b(?:write|writes|writing|written|failed|failure)\b[^\n]{0,16}?\benospc\b"
    r"|\b(?:error|errors|errno)\b(?:\s+code)?\s+enospc\b",
    re.IGNORECASE,
)

#: Words that mark a line as an error report rather than source code or a
#: bare identifier mention.
_ENOSPC_CONTEXT = re.compile(
    r"\b(?:errno|error|errors|write|writes|writing|written|failed|failure"
    r"|disk|space)\b",
    re.IGNORECASE,
)

#: npm reports the errno as a code: ``npm ERR! code ENOSPC``. The npm prefix
#: is required; a bare ``code ENOSPC`` can be an unrelated diagnostic such as
#: ``unknown rule code ENOSPC``. The shape is self-sufficient because
#: ``npm ERR!`` carries no word from the context list.
_ENOSPC_CODE = re.compile(r"\bnpm ERR!\s*code\s+enospc\b", re.IGNORECASE)

#: Verbs that make a phrase line a live write failure rather than the bare OS
#: error of a failed watch operation. ``OSError: [Errno 28] No space left on
#: device`` has error context but names no write; ``compiler: error writing
#: /repo/target: No space left on device`` does. The phrase itself contains
#: ``space`` and ``disk``, so those words cannot be used here.
_WRITE_CONTEXT = re.compile(
    r"\b(?:write|writes|writing|written|create|creates|creating"
    r"|copied|copying|save|saves|saving|flush|flushes|flushing)\b",
    re.IGNORECASE,
)

#: A report shape can still be an identifier diagnostic, as in ``error:
#: ENOSPC is not defined``. The phrase immediately after the token says so.
_ENOSPC_MENTION = re.compile(
    r"\benospc\b\s*(?:is\s+)?(?:not\s+(?:defined|declared|used)"
    r"|undefined|undeclared)\b",
    re.IGNORECASE,
)

#: A line that states an expected value is evidence about a test, not about
#: the disk. The syntax is restricted so that a path containing ``==`` or a
#: word such as ``expected`` does not suppress a real report.
_EXPECTATION = re.compile(
    r"(?:^|\s)assert(?:ion)?\b"
    r"|\b(?:expected|actual)\s*:"
    r"|\s==\s|\s!=\s",
    re.IGNORECASE,
)

#: Pytest marks the failing source line with a leading ``>``. Like an
#: indented traceback source excerpt, it is code that may quote the phrase.
_SOURCE_EXCERPT = re.compile(r"^\s*>")

#: Linux returns ENOSPC when the inotify watch limit is reached, even with
#: disk space free. That is a different resource and must not allow a stop
#: with advice to free disk space. The limit must be named: a path such as
#: ``/repo/inotify/cache`` in a genuine exhaustion report is not an exclusion.
_WATCH_LIMIT = re.compile(
    r"\bSystem limit for number of file watchers\b"
    r"|\b(?:inotify )?(?:file )?watch(?:er)?s? limit (?:reached|exceeded)\b"
    r"|\binotify_add_watch\b(?:\s*:|\s+(?:failed|error|reached|returned|exceeded)\b)"
    r"|\bmax_user_watches\b",
    re.IGNORECASE,
)

_BINARY_UNITS = ("KiB", "MiB", "GiB", "TiB")

#: Environment variables that can name the temporary directory, in probe order.
#: Both are probed because a launch may set them to different volumes.
_TEMP_DIR_VARIABLES = ("CLAUDE_CODE_TMPDIR", "TMPDIR")

#: Directory names the platform tools fall back to when no environment
#: variable names one. CPython's own candidate list, minus the environment
#: entries that the resolver already handles.
_STANDARD_TEMP_DIRS = (
    Path("/tmp"),  # noqa: S108 - probed read-only, never written
    Path("/var/tmp"),  # noqa: S108 - probed read-only, never written
    Path("/usr/tmp"),
)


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
    # ``tempfile.gettempdir`` honours TMPDIR. When TMPDIR is unset, the build
    # children use the platform default (or their own fallback), which must be
    # measured even when CLAUDE_CODE_TMPDIR names a usable directory. When
    # TMPDIR is absolute and usable, only the named directories are relevant.
    # A relative TMPDIR cannot be judged before the repository is known; it is
    # anchored and probed later, and the caller adds the platform fallback if
    # the anchored directory turns out to be unusable.
    tmpdir_raw = env.get("TMPDIR", "")
    if tmpdir_raw.strip():
        # Probe the value as given: a trailing space is a legal directory
        # character, and stripping it here would judge a different directory.
        tmpdir = Path(tmpdir_raw)
        if not tmpdir.is_absolute():
            return dirs
        if tmpdir.is_dir() and _probe_temp_dir(tmpdir) == "usable":
            return dirs
    return tuple(dict.fromkeys((*dirs, *_platform_temp_dirs())))


def conventional_temp_dirs() -> tuple[Path, ...]:
    """Return the conventional fallback the build process would select.

    This is the fallback a build reaches after its relative ``TMPDIR`` is
    unusable in the repository. ``tempfile.gettempdir`` cannot answer for that
    process: it would resolve the relative value against the hook's working
    directory, which may be a different, usable directory.

    Directories are considered in order. An inaccessible directory is skipped,
    because the build would skip it too. A usable directory is the fallback.
    A full directory is returned as well: a tool writing to it directly still
    fails, and the full volume must not go unnoticed.
    """
    for path in _STANDARD_TEMP_DIRS:
        if not path.is_dir():
            continue
        outcome = _probe_temp_dir(path)
        if outcome == "unusable":
            continue
        return (path,)
    return ()


def needs_platform_fallback(paths: cabc.Iterable[Path]) -> bool:
    """Return whether a named temporary path is unusable.

    A path that is missing or not writable makes ``tempfile`` fall back to a
    platform candidate, so the caller measures that candidate as well.
    """
    return any(not path.is_dir() or _probe_temp_dir(path) != "usable" for path in paths)


def _platform_temp_dirs() -> tuple[Path, ...]:
    """Return the platform temporary directories that are actually relevant.

    ``tempfile.gettempdir`` is the directory the process will use, but it
    proves a candidate by writing a file: a full ``/tmp`` makes it return a
    writable fallback such as ``/var/tmp``, while a tool that writes to
    ``/tmp`` directly would never be covered. The selected directory and the
    first existing conventional directory are therefore both measured. Other
    conventional directories are not: an unused ``/var/tmp`` on a separate
    volume must not skip the gates when the selected directory has space.
    Non-existent paths are skipped so the probe does not log a failure for
    each one.
    """
    selected: Path | None = None
    with contextlib.suppress(OSError):
        selected = Path(tempfile.gettempdir())
    conventional = _conventional_temp_dir(selected)
    return tuple(
        dict.fromkeys(path for path in (selected, conventional) if path is not None)
    )


def _conventional_temp_dir(selected: Path | None) -> Path | None:
    """Return the conventional directory only when it is relevant.

    The first existing conventional directory is relevant when it is the
    selected directory, when it is full (``tempfile`` then chose a writable
    fallback while a tool that writes to the conventional path still fails),
    or when no selection was possible and the directory is usable. A directory
    that is merely inaccessible — for example one the process may not write to
    for permission reasons — is not a disk-space problem, and including its
    free-space reading could skip the gates although no tool writes there.
    """
    for path in _STANDARD_TEMP_DIRS:
        if not path.is_dir():
            continue
        if selected is not None and path == selected:
            return path
        outcome = _probe_temp_dir(path)
        if outcome == "full":
            return path
        if selected is not None:
            # A healthy directory was selected, so an unused fallback must not
            # be measured.
            return None
        if outcome == "usable":
            return path
        # No directory could be selected and this candidate is inaccessible:
        # check the next one, because a later candidate may be full.
    return None


#: Outcome of the executable probe used for a conventional temporary
#: directory: writable, full, or unusable for another reason.
ProbeOutcome = typ.Literal["usable", "full", "unusable"]


def _probe_temp_dir(path: Path) -> ProbeOutcome:
    """Return whether a probe file can be written in ``path``.

    Creating the file is not enough: a filesystem can allow an empty file and
    fail when data is written. A byte is written before the file is removed,
    mirroring the proof ``tempfile`` itself uses. A failure other than
    ``ENOSPC`` (for example a permission error) is not a disk-space signal.
    """
    try:
        descriptor, name = tempfile.mkstemp(dir=path)
    except OSError as exc:
        return "full" if exc.errno == errno.ENOSPC else "unusable"
    try:
        os.write(descriptor, b"x")
    except OSError as exc:
        return "full" if exc.errno == errno.ENOSPC else "unusable"
    finally:
        os.close(descriptor)
        Path(name).unlink()
    return "usable"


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


def shows_watch_limit(*texts: str) -> bool:
    """Return whether any supplied text reports the inotify watch limit.

    The classifier accepts an optional result so a caller can correlate all of
    a command's streams, including their ANSI-stripped forms, before deciding
    that an npm errno line is disk exhaustion.
    """
    return any(_WATCH_LIMIT.search(text) for text in texts)


def shows_disk_exhaustion(text: str, *, has_watch_limit: bool | None = None) -> bool:
    """Return whether captured output reports a full disk.

    The output is judged line by line with a fixed number of searches per
    line. Expectation lines and inotify watch-limit reports are rejected first;
    they mention the errno without a disk write failing. ``ENOSPC`` then needs
    a report shape, an error/write/disk word, and no identifier-mention phrase.

    Indented lines inside a Python traceback are source excerpts and caret
    markers, not reports, so they are skipped. The traceback's final exception
    line is not indented and is still judged, which keeps a genuine
    ``OSError: [Errno 28] ...`` report.

    A watch-limit report can be split over two lines, with the errno on the
    first and the reason on the second. When a watch limit is present, an
    errno-only line is attributed to it. An unambiguous phrase still counts if
    the line carries its own error or write context, which distinguishes a
    genuine write failure from the bare ``No space left on device`` line that
    is a watch operation's errno.
    """
    lines = text.splitlines()
    if has_watch_limit is None:
        has_watch_limit = shows_watch_limit(text)
    in_traceback = False
    for line in lines:
        if "traceback (most recent call last)" in line.casefold():
            in_traceback = True
            continue
        if in_traceback:
            if line[:1].isspace():
                continue
            in_traceback = False
        if _line_reports_exhaustion(line, has_watch_limit=has_watch_limit):
            return True
    return False


def _is_non_evidence(line: str) -> bool:
    """Return whether a line is a source excerpt, expectation, or watch limit."""
    if _SOURCE_EXCERPT.match(line):
        return True
    if _EXPECTATION.search(line):
        return True
    return _WATCH_LIMIT.search(line) is not None


def _line_reports_exhaustion(line: str, *, has_watch_limit: bool) -> bool:
    """Return whether one output line reports disk exhaustion."""
    if _STANDALONE_ENOSPC.match(line):
        return not has_watch_limit
    if _is_non_evidence(line):
        return False
    if _DISK_EXHAUSTION.search(line):
        return not has_watch_limit or _WRITE_CONTEXT.search(line) is not None
    if has_watch_limit:
        return False
    if _ENOSPC_CODE.search(line) and _ENOSPC_MENTION.search(line) is None:
        return True
    return (
        _ENOSPC_REPORT.search(line) is not None
        and _ENOSPC_CONTEXT.search(line) is not None
        and _ENOSPC_MENTION.search(line) is None
    )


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
