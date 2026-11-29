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
import errno
import logging
import os
import re
import shutil
import tempfile
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

logger = logging.getLogger(__name__)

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

#: A line that explicitly says a prerequisite recovered from a failure is
#: reporting a handled condition, not the cause of the exit status. Only a
#: separate later clause that reports its own write failure is evidence; a
#: write word inside the recovered condition (``recovered from write
#: failure``) still describes the handled condition.
_RECOVERY = re.compile(
    r"\brecover(?:ed|ing|s)?\s+(?:from|after)\b",
    re.IGNORECASE,
)

#: A sentence or semicolon break that can start a later failure clause.
_CLAUSE_BREAK = re.compile(r"[.;]\s+")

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
    r"|\bmax_user_watches\b[^\n]{0,20}?\b(?:reached|exceeded)\b",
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


def select_conventional_temp_dirs(
    base: Path | None = None,
    environ: cabc.Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return the temporary volumes a build or gate can use.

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

    Returns
    -------
    tuple[Path, ...]
        Full and rejected candidates encountered before the effective
        fallback, followed by that fallback. Full and rejected candidates
        alone when no candidate is selectable, and empty when no candidate
        exists.

    """
    env = os.environ if environ is None else environ
    named = (
        Path(value)
        for value in (env.get(name, "") for name in ("TEMP", "TMP"))
        if value.strip()
    )
    candidates = tuple(dict.fromkeys((*named, *_STANDARD_TEMP_DIRS)))
    full: list[Path] = []
    rejected: list[Path] = []
    for path in candidates:
        candidate = path if path.is_absolute() or base is None else base / path
        if not candidate.is_dir():
            continue
        probe = probe_temp_dir(candidate)
        _report_probe_errors(candidate, probe)
        if probe.selectable:
            return (*full, *rejected, candidate)
        if probe.outcome == "full":
            full.append(candidate)
        elif probe.write_succeeded:
            # ``tempfile`` rejects a directory whose cleanup failed, but a gate
            # may still write there, so its volume is measured too.
            rejected.append(candidate)
    return (*full, *rejected)


def _report_probe_errors(candidate: Path, probe: TempDirProbe) -> None:
    """Log every error a temporary-directory probe recorded."""
    for error in probe.errors:
        logger.warning("Could not probe temporary directory %s: %s", candidate, error)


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
    that an npm errno line is disk exhaustion. Source excerpts, expectation
    lines, and recovery messages are skipped, so a test quoting the watch-limit
    phrase cannot suppress a genuine disk report on another stream.

    Parameters
    ----------
    *texts
        Captured streams to scan, including raw and ANSI-stripped forms.

    Returns
    -------
    bool
        ``True`` when any text reports the watch limit.

    """
    return any(
        _reports_watch_limit(line)
        for text in texts
        for line in _evidence_lines(text.splitlines(), include_recovery=True)
    )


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

    Parameters
    ----------
    text
        One captured command stream to classify.
    has_watch_limit
        Watch-limit evidence correlated by the caller across every stream and
        its ANSI-stripped form, or ``None`` to scan ``text`` alone. A caller
        that owns several streams should pass one shared result, so a report
        split across streams is still excluded.

    Returns
    -------
    bool
        ``True`` when the text reports disk exhaustion.

    """
    if has_watch_limit is None:
        has_watch_limit = shows_watch_limit(text)
    for line in _evidence_lines(text.splitlines()):
        if _line_reports_exhaustion(line, has_watch_limit=has_watch_limit):
            return True
    return False


def _pytest_source_lines(lines: list[str]) -> frozenset[int]:
    """Return the indices of unmarked pytest source-context lines.

    Pytest prints a block of source lines before the ``>``-marked failing
    line. Those lines are code and may quote an exhaustion phrase, so they are
    not evidence. A bare ``>`` line in arbitrary tool output is not a pytest
    frame, so the block is recognised by a preceding test separator or a
    following ``E `` error-detail line. The walk stops at the first
    non-indented line.
    """
    marked: set[int] = set()
    for index, line in enumerate(lines):
        if not line.lstrip().startswith(">"):
            continue
        if not _is_pytest_frame(lines, index):
            continue
        marked.add(index)
        previous = index - 1
        while previous >= 0 and lines[previous][:1].isspace():
            marked.add(previous)
            previous -= 1
    return frozenset(marked)


def _is_pytest_frame(lines: list[str], index: int) -> bool:
    """Return whether the ``>`` line at ``index`` belongs to a pytest frame."""
    if any(line.startswith("E ") for line in lines[index + 1 : index + 4]):
        return True
    return any(
        re.fullmatch(r"_{3,}.*_{3,}", line.strip()) is not None
        for line in lines[max(0, index - 6) : index]
    )


def _is_excluded(line: str) -> bool:
    """Return whether a line is a source excerpt or expectation."""
    return (
        _SOURCE_EXCERPT.match(line) is not None or _EXPECTATION.search(line) is not None
    )


def _evidence_segments(line: str) -> typ.Iterator[tuple[str, ...]]:
    """Yield clause groups outside recovered conditions."""
    clauses: list[str] = []
    for clause in _CLAUSE_BREAK.split(line):
        match = _RECOVERY.search(clause)
        if match is None:
            clauses.append(clause)
            continue
        before = clause[: match.start()]
        if before.strip():
            clauses.append(before)
        if clauses:
            yield tuple(clauses)
        clauses = []
    if clauses:
        yield tuple(clauses)


def _is_scannable(line: str, *, include_recovery: bool) -> bool:
    """Return whether a line may contribute the requested evidence."""
    if include_recovery:
        return not (_SOURCE_EXCERPT.match(line) or _EXPECTATION.search(line))
    return not _is_excluded(line)


def _evidence_lines(
    lines: list[str], *, include_recovery: bool = False
) -> typ.Iterator[str]:
    """Yield lines that can report a failure, skipping source and quotations.

    ``include_recovery`` keeps a handled recovery line so its later clauses
    can still report a watch failure, while disk evidence is always skipped
    for such a line.
    """
    source_context = _pytest_source_lines(lines)
    in_traceback = False
    for index, line in enumerate(lines):
        if index in source_context:
            continue
        if "traceback (most recent call last)" in line.casefold():
            in_traceback = True
            continue
        if in_traceback:
            if line[:1].isspace():
                continue
            in_traceback = False
        if not _is_scannable(line, include_recovery=include_recovery):
            continue
        yield line


def _reports_watch_limit(line: str) -> bool:
    """Return whether a clause outside a recovered condition reports a limit."""
    for clause in _CLAUSE_BREAK.split(line):
        match = _RECOVERY.search(clause)
        candidate = clause if match is None else clause[: match.start()]
        if _WATCH_LIMIT.search(candidate) is not None:
            return True
    return False


def _has_enospc_report(clause: str) -> bool:
    """Return whether a clause reports ENOSPC without an identifier mention."""
    return (
        _ENOSPC_REPORT.search(clause) is not None
        and _ENOSPC_MENTION.search(clause) is None
    )


def _clause_reports_exhaustion(
    clauses: tuple[str, ...], *, has_watch_limit: bool
) -> bool:
    """Return whether one clause group reports disk exhaustion."""
    segment = " ".join(clauses)
    if not segment.strip():
        return False
    if _STANDALONE_ENOSPC.match(segment):
        return not has_watch_limit
    if _DISK_EXHAUSTION.search(segment):
        if not has_watch_limit:
            return True
        # Beside a watch limit, the phrase's own clause must report the write;
        # an independent ENOSPC write report elsewhere still counts.
        phrase_in_write_clause = any(
            _WATCH_LIMIT.search(clause) is None
            and _DISK_EXHAUSTION.search(clause) is not None
            and _WRITE_CONTEXT.search(clause) is not None
            for clause in clauses
        )
        return phrase_in_write_clause or _watch_side_report(clauses)
    if has_watch_limit:
        # A report inside the watch clause is the watch's errno. Outside it,
        # the report needs its write context in the same or preceding clause;
        # a write verb elsewhere in the segment does not explain it.
        return _watch_side_report(clauses)
    return _segment_code_report(segment)


def _preceding_write(clauses: tuple[str, ...], index: int) -> bool:
    """Return whether the clause before ``index`` reports a disk write."""
    if not index:
        return False
    previous = clauses[index - 1]
    return (
        _WATCH_LIMIT.search(previous) is None
        and _WRITE_CONTEXT.search(previous) is not None
    )


def _watch_side_report(clauses: tuple[str, ...]) -> bool:
    """Return whether a clause outside the watch report needs its write."""
    for index, clause in enumerate(clauses):
        if _WATCH_LIMIT.search(clause) or not _has_enospc_report(clause):
            continue
        if _WRITE_CONTEXT.search(clause) is not None:
            return True
        if _preceding_write(clauses, index):
            return True
    return False


def _segment_code_report(segment: str) -> bool:
    """Return whether a segment reports ENOSPC as an error value."""
    if _ENOSPC_CODE.search(segment) and _ENOSPC_MENTION.search(segment) is None:
        return True
    return _has_enospc_report(segment) and _ENOSPC_CONTEXT.search(segment) is not None


def _line_reports_exhaustion(line: str, *, has_watch_limit: bool) -> bool:
    """Return whether one output line reports disk exhaustion."""
    if _SOURCE_EXCERPT.match(line) or _EXPECTATION.search(line):
        return False
    return any(
        _clause_reports_exhaustion(segment, has_watch_limit=has_watch_limit)
        for segment in _evidence_segments(line)
    )


def format_bytes(size: int) -> str:
    """Render a byte count in binary units with one decimal place.

    Whole bytes stay whole: ``0 B`` reads better than ``0.0 B``. Sizes above
    the largest listed unit keep that unit, so the number stays readable
    without inventing a unit name.

    Parameters
    ----------
    size
        Byte count to render. Negative values are rendered as a negative
        number of bytes rather than being clamped.

    Returns
    -------
    str
        Human-readable size using binary units.

    """
    if size < _BYTES_PER_KIB:
        return f"{size} B"
    value = float(size)
    for unit in _BINARY_UNITS:
        value /= _BYTES_PER_KIB
        if value < _BYTES_PER_KIB:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} {_BINARY_UNITS[-1]}"
