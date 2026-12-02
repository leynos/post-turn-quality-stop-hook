"""Classify captured command output as disk exhaustion.

This adapter-side module owns the text heuristics for spotting a full disk and
for excluding inotify watch-limit noise. Domain policy reads explicit flags and
never imports this module.
"""

from __future__ import annotations

import re
import typing as typ

from post_turn_quality_stop_hook.errors import HookError

# Matches ANSI CSI sequences, OSC strings (BEL or ST terminated), DCS/SOS/PM/
# APC strings (ST terminated), and other short ESC sequences such as charset
# designations. Bodies exclude ESC so a match stops at its first terminator
# rather than swallowing visible text up to a later one; BEL terminates only
# OSC, so it may appear inside other control strings.
ANSI_ESCAPE = re.compile(
    r"\x1B(?:"
    r"\[[0-?]*[ -/]*(?:[@-~]|\Z)"  # CSI: colour, cursor, erase
    r"|\][^\x07\x1B]*(?:\x07|\x1B\\|\Z)"  # OSC: title, hyperlink
    r"|[PX^_][^\x1B]*(?:\x1B\\|\Z)"  # DCS, SOS, PM, APC
    r"|[ -/]*[0-~]"  # other ESC sequences, e.g. ESC ( B
    r")"
)

#: The same sequences, but only when fully terminated. Streaming sanitisation
#: uses this to decide whether the text after an escape can be released or
#: must wait for the next chunk. It deliberately has no ``\Z`` alternatives.
ANSI_ESCAPE_COMPLETE = re.compile(
    r"\x1B(?:"
    r"\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC
    r"|[PX^_][^\x1B]*(?:\x1B\\)"  # DCS, SOS, PM, APC
    # A short ESC sequence. The lookahead keeps an incomplete CSI/OSC/DCS
    # introducer from matching here, which would release its parameters as
    # visible text instead of holding the sequence for the next chunk.
    r"|(?![\[\]PX^_])[ -/]*[0-~]"
    r")"
)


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


def is_exhaustion_candidate(line: str) -> bool:
    """Return whether a line may contribute to exhaustion classification.

    Streaming capture discards most output to bound memory, but the
    classification needs every line that could report a full disk or a watch
    limit. This predicate is deliberately wider than the classifier: it keeps
    a candidate for the final pass, which then applies the exact rules
    including the expectation, source-excerpt, recovery, and watch-limit
    exclusions. A line carrying an escape sequence is checked in both its raw
    and ANSI-stripped forms, because an escape inside the phrase splits the
    raw text and the classifier would otherwise never see the stripped one.

    Parameters
    ----------
    line
        One complete output line, without its newline.

    Returns
    -------
    bool
        ``True`` when the line carries a token the classifier can read.

    """
    if _is_candidate_text(line):
        return True
    if "\x1b" in line:
        # The full classifier matches both the raw and the stripped stream.
        # An escape inside the phrase splits the raw match, so retention has
        # to ask the same second question or the line is never classified.
        return _is_candidate_text(strip_ansi(line))
    return False


def _is_candidate_text(text: str) -> bool:
    """Return whether one text view carries a token the classifier can read."""
    folded = text.casefold()
    if "enospc" in folded:
        # Keep every ENOSPC mention for the final classifier, which applies
        # the identifier, expectation, recovery and watch-limit rules. A
        # punctuation-separated report must not be dropped by this filter.
        return True
    if not any(token in folded for token in ("no space left", "os error 28", "watch")):
        # The common case: avoid the remaining regular-expression searches.
        return False
    return any(
        pattern.search(text) is not None for pattern in (_DISK_EXHAUSTION, _WATCH_LIMIT)
    )


def has_expectation_marker(text: str) -> bool:
    """Return whether text contains a line-level expectation marker.

    Streaming capture segments an oversized line and must keep the whole
    line's exclusion state, so it asks this for each fragment plus a small
    overlap rather than only for the copied prefix.
    """
    return _EXPECTATION.search(text) is not None


#: An expectation word that may still be followed by whitespace and a colon.
_PENDING_EXPECTATION = re.compile(r"\b(?:expected|actual)\s*$", re.IGNORECASE)


def pending_expectation_word(text: str) -> bool:
    """Return whether text ends with an expectation word awaiting its colon.

    The classifier allows any amount of whitespace between ``expected`` or
    ``actual`` and ``:``. A streaming scanner can see the word at one chunk
    boundary and the colon many chunks later, so it must remember the word
    instead of losing it with the bounded lookback.
    """
    return _PENDING_EXPECTATION.search(text) is not None


def has_complete_expectation_marker(text: str) -> bool:
    """Return whether text holds an expectation marker safe to accept now.

    A match that touches the end of the chunk is accepted unless it is the
    bare ``assert`` or ``assertion`` word, which the next chunk could extend
    into a longer identifier. The ``expected``/``actual`` colon form and the
    ``==``/``!=`` forms are complete even at the boundary.
    """
    for match in _EXPECTATION.finditer(text):
        if match.end() < len(text):
            return True
        token = match.group(0).rstrip().casefold()
        if not token.endswith(("assert", "assertion")):
            return True
    return False


def is_source_excerpt(text: str) -> bool:
    """Return whether text starts with a pytest source-excerpt marker."""
    return _SOURCE_EXCERPT.match(text) is not None


def is_pytest_separator(text: str) -> bool:
    """Return whether text is a pytest frame separator line.

    The separator brackets arbitrary test names between runs of underscores,
    so a retained copy must keep both ends rather than a fixed prefix.
    """
    return re.fullmatch(r"_{3,}.*_{3,}", text.strip()) is not None


def is_strong_evidence(line: str) -> bool:
    """Return whether the classifier accepts this line on its own.

    A line with an escape sequence can split the raw phrase, so the stripped
    form is asked as well. This decides only whether to give the line a
    protected first-and-last budget; the final classification still applies
    every expectation, source, and watch-limit rule.
    """
    if shows_disk_exhaustion(line) or shows_watch_limit(line):
        return True
    if "\x1b" not in line:
        return False
    stripped = strip_ansi(line)
    return shows_disk_exhaustion(stripped) or shows_watch_limit(stripped)


def is_watch_limit_evidence(line: str) -> bool:
    """Return whether the line reports a watch limit in raw or stripped form."""
    if shows_watch_limit(line):
        return True
    if "\x1b" in line:
        return shows_watch_limit(strip_ansi(line))
    return False


def is_write_evidence(line: str) -> bool:
    """Return whether the line reports disk exhaustion in raw or stripped form."""
    if shows_disk_exhaustion(line):
        return True
    if "\x1b" in line:
        return shows_disk_exhaustion(strip_ansi(line))
    return False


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


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from captured command output.

    ``NO_COLOR`` only asks a tool to avoid colour; a recipe can still emit
    escapes. Stripping at capture keeps the blocking reason readable and stops
    escape bytes from consuming the output budget.

    Parameters
    ----------
    text
        Captured standard output or standard error.

    Returns
    -------
    str
        Text with CSI, OSC, DCS/SOS/PM/APC, and short ESC sequences removed.

    """
    return ANSI_ESCAPE.sub("", text)


def classified_error(
    operation: str,
    message: str,
    *,
    stdout: str = "",
    stderr: str = "",
) -> HookError:
    """Build a hook error with its disk-exhaustion flag already set.

    Captured streams are classified with the same raw/stripped and
    cross-stream rules as a build target. A message-only error, such as a
    missing executable, is classified on its own text.
    """
    exhausted = (
        streams_report_exhaustion(stdout, stderr)
        if stdout or stderr
        else shows_disk_exhaustion(message)
    )
    return HookError(operation, message, disk_exhausted=exhausted)


def streams_report_exhaustion(stdout: str, stderr: str) -> bool:
    """Return whether the captured streams report disk exhaustion.

    Both the raw and the stripped text are matched, for opposite reasons. The
    raw match catches evidence that stripping would remove, such as text
    inside an OSC payload. The stripped match catches an escape sequence
    written *inside* the phrase, which splits it so the raw text no longer
    matches. Neither transformation is applied before matching, so the
    capture limit cannot hide the evidence either.

    Watch-limit evidence is gathered across both streams and both forms before
    either is classified. A wrapper can split the errno from its reason across
    streams or colour the reason, and the errno line must not be accepted
    before that reason is seen.
    """
    normalized_stdout = strip_ansi(stdout)
    normalized_stderr = strip_ansi(stderr)
    has_watch_limit = shows_watch_limit(
        stdout, stderr, normalized_stdout, normalized_stderr
    )
    return any(
        shows_disk_exhaustion(text, has_watch_limit=has_watch_limit)
        for text in (stdout, stderr, normalized_stdout, normalized_stderr)
    )
