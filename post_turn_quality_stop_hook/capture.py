"""Bounded subprocess output capture.

A build command can print far more than a blocking payload can carry, and
``subprocess.communicate`` buffers all of it before the caller truncates it.
This adapter drains both streams on their own threads and retains only the
window the payload needs, while continuing to read so a chatty child cannot
block on a full pipe.

The retained window preserves the exact result of
:func:`post_turn_quality_stop_hook.execution.truncate`: for every limit and
every full text, truncating the window equals truncating the full text. An
evidence buffer keeps the lines that could classify a full disk, so the
capture limit cannot hide a disk-exhaustion report in the middle of a large
stream. The accumulator itself performs no I/O and is exercised as a pure
value in tests.
"""

from __future__ import annotations

import codecs
import collections
import dataclasses
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import threading
import typing as typ

from post_turn_quality_stop_hook.exhaustion import (
    ANSI_ESCAPE_COMPLETE,
    has_complete_expectation_marker,
    has_expectation_marker,
    is_exhaustion_candidate,
    is_pytest_separator,
    is_source_excerpt,
    is_strong_evidence,
    is_watch_limit_evidence,
    is_write_evidence,
    pending_expectation_word,
    streams_report_exhaustion,
    strip_ansi,
)
from post_turn_quality_stop_hook.process import (
    LaunchedProcess,
    invalid_cwd_result,
    resolve_environment,
    subprocess_env,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

#: Encoding used for captured output. It matches ``process.run`` so a command
#: that runs through either runner decodes the same bytes the same way.
_OUTPUT_ENCODING = "utf-8"

#: Bytes requested from each stream per read. Fixed-size reads let a reader
#: thread drain a pipe without waiting for a line or the child's exit.
_READ_SIZE = 65536

#: Lines retained before and after one candidate line. The classifier reads
#: surrounding lines for traceback state, pytest source blocks, and clauses
#: that explain an errno, so a candidate cannot be judged alone.
_EVIDENCE_WINDOW_BEFORE = 32
_EVIDENCE_WINDOW_AFTER = 8

#: Lines after a pytest marker needed to recognise its ``E `` detail.
_MARKER_LOOKAHEAD_LINES = 3

#: Most evidence text retained per stream. A build that repeats a candidate
#: diagnostic forever must not turn evidence retention into the unbounded
#: allocation the bounded window exists to remove.
_EVIDENCE_LIMIT_CHARS = 1 << 20

#: Characters repeated at the start of each continued segment of one very long
#: line. Without the overlap, a diagnostic straddling a segment boundary would
#: be split between two lines and neither would classify it.
_LINE_OVERLAP_CHARS = 4096

#: Longest unterminated escape sequence held between chunks. A real ANSI
#: sequence is far shorter; a longer unterminated one is treated as text so a
#: malformed stream cannot turn the sanitizer into an unbounded buffer.
_ANSI_PENDING_LIMIT = 4096

#: Prefix characters copied onto each continuation segment of a very long
#: line. The classifier's expectation and source-excerpt rules are line-anchored;
#: without the original prefix, a later segment of an ``assert`` line would no
#: longer be recognised as an expectation.
_SEGMENT_CONTEXT_CHARS = 64

#: Characters retained for expectation-marker lookback. The extra character is
#: the real character before the window: without it, a window that happens to
#: start at ``assert`` would look like a marker at the start of a line and could
#: hide a genuine disk report that precedes it.
_EXPECTATION_LOOKBACK_CHARS = _SEGMENT_CONTEXT_CHARS + 1

#: Most characters a protected strong group may accumulate before it is
#: flushed. A child that repeats a strong report forever must not grow the
#: pending group without bound; the first-and-last window keeps both ends.
_STRONG_GROUP_LIMIT_CHARS = 2 * _EVIDENCE_LIMIT_CHARS


@dataclasses.dataclass(slots=True)
class BoundedText:
    """Keep the window ``truncate`` reads, without keeping the full stream.

    The full text is retained while it is at most ``2 * max_chars``. Beyond
    that, the accumulator keeps the first and last ``max_chars`` characters.
    The concatenation is not the full text, but it produces the same truncated
    result: the head and tail cuts both fall inside the retained regions. A
    non-positive limit retains nothing while later input is still accepted.

    Attributes
    ----------
    max_chars
        Maximum number of characters a truncated result may keep.

    """

    max_chars: int
    _head: str = ""
    _tail: str = ""
    _overflowed: bool = False

    def feed(self, text: str) -> None:
        """Append one decoded chunk.

        Parameters
        ----------
        text
            Decoded text from the child. Empty chunks are ignored.

        """
        if not text or self.max_chars <= 0:
            return
        if self._overflowed:
            # Retain only the new tail; a chunk larger than the budget needs no
            # copy of its prefix at all.
            self._tail = (self._tail + text)[-self.max_chars :]
            return
        combined = self._head + text
        if len(combined) <= 2 * self.max_chars:
            self._head = combined
            return
        self._head = combined[: self.max_chars]
        self._tail = combined[-self.max_chars :]
        self._overflowed = True

    @property
    def text(self) -> str:
        """The retained window.

        Returns
        -------
        str
            The full text while it fits the budget, otherwise the first and
            last ``max_chars`` characters. An empty string for a non-positive
            limit.

        """
        if self.max_chars <= 0:
            return ""
        return self._head + self._tail


class _NewlineTranslator:
    r"""Translate universal newlines exactly as text-mode ``Popen`` does.

    A ``\\r`` at the end of a chunk could begin a ``\\r\\n`` pair in the next
    chunk, so it is held until more text or the end of the stream settles it.
    """

    __slots__ = ("_deferred_carriage_return",)

    def __init__(self) -> None:
        """Start with no deferred carriage return."""
        self._deferred_carriage_return = False

    def feed(self, text: str) -> str:
        """Translate one decoded chunk and return its normalized text."""
        if not text:
            return ""
        if self._deferred_carriage_return:
            text = "\r" + text
            self._deferred_carriage_return = False
        if text.endswith("\r"):
            text = text[:-1]
            self._deferred_carriage_return = True
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def finish(self) -> str:
        """Return the newline a deferred carriage return represents."""
        if not self._deferred_carriage_return:
            return ""
        self._deferred_carriage_return = False
        return "\n"


class _LineWindow:
    """Retain the first and last budgeted characters of a line stream."""

    __slots__ = (
        "_append_count",
        "_head",
        "_head_size",
        "_limit",
        "_tail",
        "_tail_size",
        "_tail_start",
    )

    def __init__(self, limit: int) -> None:
        """Start with empty first and last budgets."""
        self._limit = limit
        self._head: list[str] = []
        self._head_size = 0
        self._tail: collections.deque[str] = collections.deque()
        self._tail_size = 0
        self._tail_start = 0
        self._append_count = 0

    def append(self, line: str) -> None:
        """Retain one line in the first or last budget."""
        if self._head_size < self._limit:
            room = self._limit - self._head_size
            trimmed = line if len(line) + 1 <= room else line[: max(room - 1, 0)]
            self._head.append(trimmed)
            self._head_size += len(trimmed) + 1
        if not self._tail:
            self._tail_start = self._append_count
        self._tail.append(line)
        self._tail_size += len(line) + 1
        self._append_count += 1
        while self._tail_size > self._limit and len(self._tail) > 1:
            removed = self._tail.popleft()
            self._tail_size -= len(removed) + 1
            self._tail_start += 1

    def has_lines(self) -> bool:
        """Return whether any line is retained."""
        return bool(self._head or self._tail)

    def lines(self) -> list[str]:
        """Return every retained line once, in stream order."""
        if not self._tail:
            return list(self._head)
        head_lines = self._head[: self._tail_start]
        return [*head_lines, *self._tail]

    def clear(self) -> None:
        """Forget every retained line."""
        self._head.clear()
        self._head_size = 0
        self._tail.clear()
        self._tail_size = 0
        self._tail_start = 0
        self._append_count = 0


class _LineSplitter:
    """Split streamed text into complete logical lines for evidence.

    A line longer than the evidence budget is retained in overlapping
    segments, but nothing is published until the logical line ends. The whole
    line's exclusion state is therefore known before any segment can become
    evidence: an ``assert`` or source marker after the phrase discards the
    earlier segments instead of letting them classify. A short normal line is
    published once at completion, and a source marker line is published so it
    can still exclude the source lines before it.
    """

    __slots__ = (
        "_at_line_start",
        "_exclusion",
        "_expectation_tail",
        "_partial",
        "_pending_expectation",
        "_prefix",
        "_segmented",
        "_segments",
        "_sink",
        "_size",
    )

    def __init__(self, sink: cabc.Callable[[str], None]) -> None:
        """Store the line sink and start with no partial line."""
        self._sink = sink
        self._partial: list[str] = []
        self._size = 0
        self._prefix = ""
        self._segmented = False
        self._exclusion: str | None = None
        self._expectation_tail = ""
        self._pending_expectation = False
        self._at_line_start = True
        self._segments = _LineWindow(_EVIDENCE_LIMIT_CHARS)

    def feed(self, text: str) -> None:
        """Split one normalized chunk and publish each complete line."""
        start = 0
        length = len(text)
        while start < length:
            newline = text.find("\n", start)
            if newline < 0:
                fragment = text[start:]
                self._scan(fragment)
                self._append_partial(fragment)
                return
            fragment = text[start:newline]
            self._scan(fragment)
            self._finalize_exclusion()
            line = "".join([*self._partial, fragment])
            if self._segmented and self._prefix:
                line = self._prefix + line
            if self._segmented and self._exclusion == "expectation":
                line = "assert " + line
            self._retain_segment(
                line,
                retain_always=not self._segmented or self._exclusion == "source",
            )
            self._publish_line()
            self._reset_line_state()
            start = newline + 1

    def _consume_pending_expectation(self, text: str) -> bool:
        """Resolve an expectation word awaiting whitespace and a colon.

        Returns ``True`` when the caller should stop scanning this chunk: the
        pending state is retained across whitespace, or the marker became an
        expectation.
        """
        if not self._pending_expectation:
            return False
        stripped = text.lstrip()
        if not stripped:
            # Keep the intervening whitespace so a later expectation marker
            # still sees the word boundary it depends on.
            self._expectation_tail = (self._expectation_tail + text)[
                -_EXPECTATION_LOOKBACK_CHARS:
            ]
            return True
        if stripped.startswith(":"):
            self._exclusion = "expectation"
            return True
        self._pending_expectation = False
        return False

    def _scan(self, text: str) -> None:
        """Track line-level exclusion markers as the line streams."""
        if self._exclusion is not None or not text:
            return
        if self._consume_pending_expectation(text):
            return
        combined = self._expectation_tail + text
        if self._at_line_start:
            if is_source_excerpt(combined):
                self._exclusion = "source"
                return
            if combined.strip():
                self._at_line_start = False
        if has_complete_expectation_marker(combined):
            self._exclusion = "expectation"
        elif pending_expectation_word(combined):
            self._pending_expectation = True
        self._expectation_tail = combined[-_EXPECTATION_LOOKBACK_CHARS:]

    def _finalize_exclusion(self) -> None:
        """Accept a boundary-deferred marker now that the line has ended."""
        if self._exclusion is None and has_expectation_marker(self._expectation_tail):
            self._exclusion = "expectation"

    def _retain_segment(self, segment: str, *, retain_always: bool) -> None:
        """Keep a segment unless the line is known to be an expectation."""
        if self._exclusion == "expectation":
            return
        if retain_always:
            self._segments.append(segment)
            return
        if is_exhaustion_candidate(segment) or is_strong_evidence(segment):
            self._segments.append(segment)

    def _append_partial(self, text: str) -> None:
        """Append to the unfinished line, segmenting it over the budget."""
        combined = "".join([*self._partial, text])
        if len(combined) > _EVIDENCE_LIMIT_CHARS and not self._prefix:
            self._prefix = combined[:_SEGMENT_CONTEXT_CHARS]
        first_segment = not self._segmented
        while len(combined) > _EVIDENCE_LIMIT_CHARS:
            segment = combined[:_EVIDENCE_LIMIT_CHARS]
            if not first_segment:
                segment = self._prefix + segment
                if self._exclusion == "expectation":
                    segment = "assert " + segment
            self._retain_segment(segment, retain_always=self._exclusion == "source")
            first_segment = False
            self._segmented = True
            combined = combined[_EVIDENCE_LIMIT_CHARS - _LINE_OVERLAP_CHARS :]
        self._partial = [combined] if combined else []
        self._size = len(combined)

    def _publish_line(self) -> None:
        """Publish the retained segments unless the line is excluded."""
        if self._exclusion == "expectation":
            return
        for segment in self._segments.lines():
            self._sink(segment)

    def finish(self) -> None:
        """Publish a final line that arrived without a newline."""
        if not self._partial:
            return
        self._finalize_exclusion()
        line = "".join(self._partial)
        if self._segmented and self._prefix:
            line = self._prefix + line
        if self._segmented and self._exclusion == "expectation":
            line = "assert " + line
        self._retain_segment(
            line, retain_always=not self._segmented or self._exclusion == "source"
        )
        self._publish_line()
        self._reset_line_state()

    def _reset_line_state(self) -> None:
        """Forget every per-line field after the line is published."""
        self._partial.clear()
        self._size = 0
        self._prefix = ""
        self._segmented = False
        self._exclusion = None
        self._expectation_tail = ""
        self._pending_expectation = False
        self._at_line_start = True
        self._segments.clear()


class _EvidenceBuffer:
    """Retain candidate lines and their surrounding context, bounded.

    A candidate is a line that could contribute to exhaustion classification.
    The lines around it are kept because the classifier reads traceback state,
    pytest source blocks, and adjacent clauses. A candidate that the classifier
    itself accepts as exhaustion or watch-limit evidence goes into a separate
    first-and-last window, so a genuine report near the start of a long stream
    survives a later flood of candidates that expectation rules reject.
    Traceback source lines are skipped as they stream, so a header is never
    needed to exclude them.
    """

    __slots__ = (
        "_context",
        "_in_traceback",
        "_keep_next",
        "_limit",
        "_marker_before",
        "_marker_lines",
        "_pending",
        "_recent",
        "_source_block",
        "_strong",
        "_strong_group",
        "_strong_group_size",
        "_strong_remaining",
        "_watch",
    )

    def __init__(self, limit: int = _EVIDENCE_LIMIT_CHARS) -> None:
        """Start with no retained lines and no traceback state."""
        self._limit = limit
        self._pending: collections.deque[tuple[str, bool]] = collections.deque()
        self._context = _LineWindow(limit)
        self._strong = _LineWindow(limit)
        self._watch = _LineWindow(limit)
        self._source_block = _LineWindow(limit)
        self._recent: collections.deque[str] = collections.deque(maxlen=8)
        self._marker_lines: list[str] | None = None
        self._marker_before: list[str] = []
        self._strong_group: list[str] = []
        self._strong_group_size = 0
        self._strong_remaining = 0
        self._keep_next = 0
        self._in_traceback = False

    def feed(self, line: str) -> None:
        """Accept one complete line, resolving pytest source frames first."""
        self._recent.append(line)
        if self._marker_lines is not None:
            self._marker_lines.append(line)
            if len(self._marker_lines) > _MARKER_LOOKAHEAD_LINES:
                self._resolve_marker()
            return
        if self._source_block.has_lines():
            if line.lstrip().startswith(">"):
                self._marker_before = list(self._recent)[:-1][-6:]
                self._marker_lines = [line]
                return
            if line[:1].isspace():
                self._source_block.append(line)
                return
            self._commit_source_block()
            self._process_line(line)
            return
        if line[:1].isspace():
            self._source_block.append(line)
            return
        self._process_line(line)

    def _commit_source_block(self) -> None:
        """Process held indented lines that no pytest frame excluded."""
        for text in self._source_block.lines():
            self._process_line(text)
        self._source_block.clear()

    def _resolve_marker(self) -> None:
        """Commit or discard a held source block once its frame is known."""
        if self._marker_lines is None:
            return
        lookahead = self._marker_lines[1:4]
        is_frame = any(line.startswith("E ") for line in lookahead) or any(
            is_pytest_separator(line) for line in self._marker_before
        )
        if is_frame:
            self._source_block.clear()
        else:
            self._commit_source_block()
            for line in self._marker_lines:
                self._process_line(line)
        self._marker_lines = None
        self._marker_before = []

    def _skip_traceback_source(self, line: str) -> bool:
        """Return whether the line is traceback source rather than evidence."""
        if "traceback (most recent call last)" in line.casefold():
            self._in_traceback = True
            return True
        if self._in_traceback:
            if line[:1].isspace():
                # An indented line after a traceback header is source code,
                # which may quote the exhaustion phrase without reporting it.
                return True
            self._in_traceback = False
        return False

    def _process_line(self, line: str) -> None:
        """Mark one line's context for retention."""
        if self._skip_traceback_source(line):
            return
        candidate = is_exhaustion_candidate(line)
        watch = candidate and is_watch_limit_evidence(line)
        write = candidate and is_write_evidence(line)
        self._record_strong_context(line, strong=write)
        if write:
            self._start_strong_group(line)
        if watch:
            self._watch.append(line)
        if candidate:
            for index in range(len(self._pending)):
                text, _was_kept = self._pending[index]
                self._pending[index] = (text, True)
            self._keep_next = _EVIDENCE_WINDOW_AFTER
        keep = self._keep_next > 0
        if keep:
            self._keep_next -= 1
        self._pending.append((line, keep))
        self._evict_old_pending()

    def _record_strong_context(self, line: str, *, strong: bool) -> None:
        """Keep the lines after a strong report so source rules can apply."""
        if self._strong_remaining <= 0:
            return
        # The anchored strong line keeps its full text; following context
        # only needs enough to identify a pytest marker or watch limit.
        text = line if strong else line[:_SEGMENT_CONTEXT_CHARS]
        if self._strong_group_size + len(text) + 1 > _STRONG_GROUP_LIMIT_CHARS:
            # A flood of strong lines must not grow the pending group without
            # bound. Flush what is retained; a strong line then starts a new
            # group of its own below.
            self._flush_strong_group()
            return
        self._strong_group.append(text)
        self._strong_group_size += len(text) + 1
        self._strong_remaining -= 1
        if self._strong_remaining == 0:
            self._flush_strong_group()

    def _start_strong_group(self, line: str) -> None:
        """Start or extend a protected group with a strong report line."""
        if self._strong_group:
            # The report is already inside the active group's context; let
            # the group continue and keep the report's own following context.
            self._strong_remaining = _EVIDENCE_WINDOW_AFTER
            return
        # Carry the immediately preceding lines so a pytest separator remains
        # available when the marker line itself has no ``E `` detail. The
        # context is truncated; only marker recognition needs it.
        preceding = [
            text if is_pytest_separator(text) else text[:_SEGMENT_CONTEXT_CHARS]
            for text, _kept in list(self._pending)[-_EVIDENCE_WINDOW_AFTER:]
        ]
        group = [*preceding, line]
        size = sum(len(text) + 1 for text in group)
        if size > _STRONG_GROUP_LIMIT_CHARS:
            group = [line]
            size = len(line) + 1
        self._strong_group = group
        self._strong_group_size = size
        self._strong_remaining = _EVIDENCE_WINDOW_AFTER

    def _flush_strong_group(self) -> None:
        """Move a completed strong group into the protected window."""
        for text in self._strong_group:
            self._strong.append(text)
        self._strong_group.clear()
        self._strong_group_size = 0
        self._strong_remaining = 0

    def _evict_old_pending(self) -> None:
        """Flush lines that have moved past the context window."""
        window = _EVIDENCE_WINDOW_BEFORE + _EVIDENCE_WINDOW_AFTER
        while len(self._pending) > window:
            text, kept = self._pending.popleft()
            if kept:
                self._context.append(text)

    def result(self) -> str:
        """Flush the window and return the retained evidence text."""
        self._resolve_marker()
        self._commit_source_block()
        while self._pending:
            text, kept = self._pending.popleft()
            if kept:
                self._context.append(text)
        self._flush_strong_group()
        lines = [
            *self._watch.lines(),
            *self._strong.lines(),
            *self._context.lines(),
        ]
        if not lines:
            return ""
        return "\n".join(lines) + "\n"


class _AnsiStripper:
    """Strip ANSI sequences from a stream split across arbitrary chunks.

    A sequence can straddle a read boundary, so the suffix from the last
    escape character is held until the next chunk or the end of the stream.
    The output budget therefore applies to the same sanitized text the old
    strip-then-truncate order produced, rather than to escape bytes.
    """

    __slots__ = ("_discarding_osc", "_pending")

    def __init__(self) -> None:
        """Start with no deferred escape sequence or discarded OSC."""
        self._pending = ""
        self._discarding_osc = False

    def feed(self, text: str) -> str:
        """Return the sanitized prefix and hold only an incomplete suffix."""
        if self._discarding_osc:
            visible = self._discard_osc(text)
            if visible is None:
                return ""
            text = visible
        if not text:
            return ""
        buffered = self._pending + text
        matches = list(ANSI_ESCAPE_COMPLETE.finditer(buffered))
        if matches:
            # Everything through the last complete sequence can be released
            # now; only an incomplete sequence after it needs to wait.
            last_end = matches[-1].end()
            prefix = strip_ansi(buffered[:last_end])
            return prefix + self._release_or_hold(buffered[last_end:])
        return self._release_or_hold(buffered)

    def _discard_osc(self, text: str) -> str | None:
        """Discard an oversized OSC payload through its terminator."""
        buffered = self._pending + text
        bel = buffered.find("\x07")
        st = buffered.find("\x1b\\")
        endings = [(index, 1) for index in (bel,) if index >= 0]
        endings.extend((index, 2) for index in (st,) if index >= 0)
        if not endings:
            # Hold a trailing ESC in case the ST terminator spans the next
            # read; every other byte belongs to the discarded payload.
            self._pending = "\x1b" if buffered.endswith("\x1b") else ""
            return None
        index, width = min(endings)
        self._discarding_osc = False
        self._pending = ""
        return buffered[index + width :]

    def _release_or_hold(self, text: str) -> str:
        """Release plain text and hold a bounded incomplete escape suffix."""
        last_escape = text.rfind("\x1b")
        if last_escape >= 0:
            suffix = text[last_escape:]
            if len(suffix) <= _ANSI_PENDING_LIMIT:
                self._pending = suffix
                return strip_ansi(text[:last_escape])
            if suffix.startswith("\x1b]"):
                # An unterminated OSC has outgrown the pending budget. Stop
                # emitting the payload but keep discarding until its
                # terminator so later content is not treated as visible.
                self._discarding_osc = True
                self._pending = ""
                return strip_ansi(text[:last_escape])
        self._pending = ""
        return strip_ansi(text)

    def finish(self) -> str:
        """Return the sanitized held suffix."""
        pending, self._pending = self._pending, ""
        if self._discarding_osc:
            self._discarding_osc = False
            return ""
        return strip_ansi(pending)


class _StreamSink:
    """Feed one stream to its bounded window, evidence buffer and chunk sink."""

    __slots__ = ("_evidence", "_lines", "_on_chunk", "_stripper", "bounded")

    def __init__(
        self,
        max_chars: int,
        on_chunk: cabc.Callable[[str], None] | None = None,
    ) -> None:
        """Create the window, evidence retention and optional chunk callback."""
        self.bounded = BoundedText(max_chars)
        self._evidence = _EvidenceBuffer()
        self._on_chunk = on_chunk
        self._stripper = _AnsiStripper()
        self._lines = _LineSplitter(self._evidence.feed)

    def feed(self, text: str) -> None:
        """Accept one normalized chunk."""
        if self._on_chunk is not None:
            self._on_chunk(text)
        self.bounded.feed(self._stripper.feed(text))
        self._lines.feed(text)

    def close(self) -> str:
        """Finish the final line and return the retained evidence."""
        self.bounded.feed(self._stripper.finish())
        self._lines.finish()
        return self._evidence.result()


class CapturedProcess(LaunchedProcess):
    """A started child's bounded result and exhaustion evidence.

    ``disk_exhausted`` is computed from the evidence the capture retained,
    not only from the displayed window. A marker in the dropped middle of a
    large stream therefore still classifies the failure.
    """

    def __init__(  # ruff:ignore[too-many-parameters]  # mirrors the stdlib result it extends.
        self,
        args: list[str],
        returncode: int,
        stdout: str,
        stderr: str,
        *,
        disk_exhausted: bool,
        launched: bool = True,
    ) -> None:
        """Store the bounded result and its exhaustion classification."""
        super().__init__(
            args,
            returncode,
            stdout,
            stderr,
            launched=launched,
            disk_exhausted=disk_exhausted,
        )


def _feed_decoded(
    decoder: codecs.IncrementalDecoder,
    translator: _NewlineTranslator,
    sink: _StreamSink,
    data: bytes,
) -> None:
    """Decode one chunk and feed the normalized text to the sink."""
    sink.feed(translator.feed(decoder.decode(data)))


def _finish_decoder(
    decoder: codecs.IncrementalDecoder,
    translator: _NewlineTranslator,
    sink: _StreamSink,
) -> None:
    """Flush a decoder's final bytes and feed any text they produce."""
    sink.feed(translator.feed(decoder.decode(b"", final=True)))


def _drain(stream: typ.BinaryIO) -> None:
    """Read and discard the rest of a stream after a decode failure.

    The child must not block on a full pipe merely because the reader can no
    longer interpret its output.
    """
    try:
        while stream.read(_READ_SIZE):
            pass
    except OSError:
        return


def _read_stream(
    stream: typ.BinaryIO,
    sink: _StreamSink,
    *,
    errors: str,
    failures: list[BaseException],
) -> None:
    """Drain one pipe, retaining a bounded window and any decode failure."""
    decoder = typ.cast(
        "codecs.IncrementalDecoder",
        codecs.getincrementaldecoder(_OUTPUT_ENCODING)(errors),
    )
    translator = _NewlineTranslator()
    try:
        while chunk := stream.read(_READ_SIZE):
            _feed_decoded(decoder, translator, sink, chunk)
        _finish_decoder(decoder, translator, sink)
        trailing = translator.finish()
        if trailing:
            sink.feed(trailing)
    except UnicodeDecodeError as exc:
        failures.append(exc)
        _drain(stream)
    except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]  # a reader must report every failure to its caller.
        failures.append(exc)
        _drain(stream)
    finally:
        stream.close()


def _start_readers(  # ruff:ignore[too-many-parameters]  # two pipes, two sinks, the decode policy and the shared failure list are distinct inputs.
    stdout: typ.BinaryIO,
    stderr: typ.BinaryIO,
    stdout_sink: _StreamSink,
    stderr_sink: _StreamSink,
    *,
    errors: str,
    failures: list[BaseException],
    readers: list[threading.Thread],
) -> None:
    """Start one reader thread per pipe, recording each started reader."""
    for stream, sink, name in (
        (stdout, stdout_sink, "capture-stdout"),
        (stderr, stderr_sink, "capture-stderr"),
    ):
        reader = threading.Thread(
            target=_read_stream,
            args=(stream, sink),
            kwargs={"errors": errors, "failures": failures},
            name=name,
            daemon=True,
        )
        reader.start()
        readers.append(reader)


def _drain_with_readers(  # ruff:ignore[too-many-parameters]  # the child, two sinks, the decode policy and the failure list are distinct inputs.
    proc: subprocess.Popen[bytes],
    stdout_sink: _StreamSink,
    stderr_sink: _StreamSink,
    *,
    errors: str,
    failures: list[BaseException],
) -> None:
    """Start a reader per pipe and join both, cleaning up a partial start."""
    readers: list[threading.Thread] = []
    try:
        _start_readers(
            typ.cast("typ.BinaryIO", proc.stdout),
            typ.cast("typ.BinaryIO", proc.stderr),
            stdout_sink,
            stderr_sink,
            errors=errors,
            failures=failures,
            readers=readers,
        )
    except Exception:
        # A reader that did start must be joined after the child is reaped,
        # and a pipe with no reader must be closed so it cannot keep the
        # child alive.
        proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        for reader in readers:
            reader.join()
        raise
    for reader in readers:
        reader.join()


def run(  # ruff:ignore[too-many-parameters]  # command, directory, limit, environment and decode policy are distinct inputs.
    cmd: list[str],
    cwd: Path,
    max_chars: int,
    *,
    unset: typ.Iterable[str] = (),
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
    errors: str = "replace",
    on_stdout_chunk: cabc.Callable[[str], None] | None = None,
) -> CapturedProcess | LaunchedProcess:
    """Run a command with bounded output and return its retained streams.

    Both pipes are drained on their own threads, so a child that fills one
    stream while the other has data cannot deadlock. The returned status is
    the child's real status. An invalid working directory is reported with the
    shared synthetic result; a missing executable raises as it does from
    ``process.run`` so the caller keeps its own launch-failure handling.

    Parameters
    ----------
    cmd
        Command and arguments to run.
    cwd
        Working directory for the child.
    max_chars
        Maximum number of characters a truncated stream may keep.
    unset
        Names removed from the child environment for this command only.
    environ
        Environment snapshot the child receives. ``None`` resolves the live
        process environment at this boundary.
    home
        Home directory tool directories are resolved under. ``None`` uses the
        home the resolved environment names.
    errors
        Decode error policy. Production uses ``"replace"``, matching
        ``process.run``; a test passes ``"strict"`` to exercise the failure
        path.
    on_stdout_chunk
        Optional sink for every normalized standard-output chunk. It runs on
        the reader thread before the chunk reaches the window and evidence
        buffer, so a streaming parser can consume the full manifest without
        treating an oversized line's segments as complete lines. ``None``
        discards the text after evidence retention.

    Returns
    -------
    subprocess.CompletedProcess[str]
        A :class:`CapturedProcess` for a started child, or the shared
        synthetic result for a working directory that does not exist. The
        standard streams are the retained windows, not the full output.

    Notes
    -----
    Build targets run without a timeout here, matching the ``process.run``
    call this path previously used; a hung build behaves as it did before.
    Timed commands such as Git fetches keep ``process.run``'s process-group
    supervision. A timed bounded runner would have to share that supervision.
    The environment builder and invalid-working-directory result are the same
    helpers ``process.run`` uses.

    """
    resolved_environ, resolved_home = resolve_environment(environ, home)
    try:
        proc = subprocess.Popen(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: argv is controlled, no shell.
            cmd,
            cwd=str(cwd),
            text=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=subprocess_env(unset, environ=resolved_environ, home=resolved_home),
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        invalid_cwd = invalid_cwd_result(cmd, cwd, exc)
        if invalid_cwd is None:
            raise
        return invalid_cwd

    stdout_sink = _StreamSink(max_chars, on_stdout_chunk)
    stderr_sink = _StreamSink(max_chars)
    failures: list[BaseException] = []
    _drain_with_readers(
        proc, stdout_sink, stderr_sink, errors=errors, failures=failures
    )
    returncode = proc.wait()
    if failures:
        # The readers drained and the child was reaped first, so a decode
        # error cannot leave a live process or an undrained pipe behind.
        raise failures[0]
    evidence_stdout = stdout_sink.close()
    evidence_stderr = stderr_sink.close()
    return CapturedProcess(
        args=cmd,
        returncode=returncode,
        stdout=stdout_sink.bounded.text,
        stderr=stderr_sink.bounded.text,
        disk_exhausted=streams_report_exhaustion(evidence_stdout, evidence_stderr),
    )
