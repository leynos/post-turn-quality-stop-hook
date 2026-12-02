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
    is_exhaustion_candidate,
    streams_report_exhaustion,
)
from post_turn_quality_stop_hook.process import (
    LaunchedProcess,
    _invalid_cwd_result,
    _resolve_environment,
    _subprocess_env,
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

#: Most evidence text retained per stream. A build that repeats a candidate
#: diagnostic forever must not turn evidence retention into the unbounded
#: allocation the bounded window exists to remove.
_EVIDENCE_LIMIT_CHARS = 1 << 20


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
        """Translate one decoded chunk and return its normalised text."""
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


class _LineSplitter:
    """Split streamed text into complete lines for evidence retention.

    A line longer than the evidence budget is truncated for retention and the
    rest of that line is discarded. This bounds memory even when a child
    prints an adversarial single line, at the cost of losing evidence after
    the first megabyte of that one line.
    """

    __slots__ = ("_discarding", "_partial", "_sink", "_size")

    def __init__(self, sink: cabc.Callable[[str], None]) -> None:
        """Store the line sink and start with no partial line."""
        self._sink = sink
        self._partial: list[str] = []
        self._size = 0
        self._discarding = False

    def feed(self, text: str) -> None:
        """Split one normalised chunk and emit each complete line."""
        while text:
            if self._discarding:
                newline = text.find("\n")
                if newline < 0:
                    return
                self._discarding = False
                text = text[newline + 1 :]
                continue
            newline = text.find("\n")
            if newline < 0:
                self._append_partial(text)
                return
            line = "".join([*self._partial, text[:newline]])
            self._partial.clear()
            self._size = 0
            self._sink(line)
            text = text[newline + 1 :]

    def _append_partial(self, text: str) -> None:
        """Append to the unfinished line, trimming a line over the budget."""
        room = _EVIDENCE_LIMIT_CHARS - self._size
        if len(text) <= room:
            self._partial.append(text)
            self._size += len(text)
            return
        self._partial.append(text[:room])
        line = "".join(self._partial)
        self._partial.clear()
        self._size = 0
        self._sink(line)
        self._discarding = True

    def finish(self) -> None:
        """Emit a final line that arrived without a newline."""
        if not self._partial:
            return
        line = "".join(self._partial)
        self._partial.clear()
        self._size = 0
        self._sink(line)


class _EvidenceBuffer:
    """Retain candidate lines and their surrounding context, bounded.

    A candidate is a line that could contribute to exhaustion classification.
    The lines around it are kept because the classifier reads traceback state,
    pytest source blocks, and adjacent clauses. Once the retained text exceeds
    the budget, oldest lines are dropped, so a child that repeats a candidate
    diagnostic forever still costs a fixed amount of memory.
    """

    __slots__ = ("_keep_next", "_kept", "_limit", "_pending", "_size")

    def __init__(self, limit: int = _EVIDENCE_LIMIT_CHARS) -> None:
        """Start with no retained lines."""
        self._limit = limit
        self._pending: collections.deque[tuple[str, bool]] = collections.deque()
        self._kept: collections.deque[str] = collections.deque()
        self._size = 0
        self._keep_next = 0

    def feed(self, line: str) -> None:
        """Accept one complete line and mark its context for retention."""
        if is_exhaustion_candidate(line):
            for index in range(len(self._pending)):
                text, _was_kept = self._pending[index]
                self._pending[index] = (text, True)
            self._keep_next = _EVIDENCE_WINDOW_AFTER
        keep = self._keep_next > 0
        if keep:
            self._keep_next -= 1
        self._pending.append((line, keep))
        self._evict_old_pending()

    def _evict_old_pending(self) -> None:
        """Flush lines that have moved past the context window."""
        window = _EVIDENCE_WINDOW_BEFORE + _EVIDENCE_WINDOW_AFTER
        while len(self._pending) > window:
            text, kept = self._pending.popleft()
            if kept:
                self._append(text)

    def _append(self, line: str) -> None:
        """Retain one line, dropping the oldest when the budget is exceeded."""
        self._kept.append(line)
        self._size += len(line) + 1
        while self._size > self._limit and len(self._kept) > 1:
            removed = self._kept.popleft()
            self._size -= len(removed) + 1

    def result(self) -> str:
        """Flush the window and return the retained evidence text."""
        while self._pending:
            text, kept = self._pending.popleft()
            if kept:
                self._append(text)
        if not self._kept:
            return ""
        return "\n".join(self._kept) + "\n"


class _StreamSink:
    """Feed one stream to both its bounded window and its evidence buffer."""

    __slots__ = ("_evidence", "_lines", "bounded")

    def __init__(self, max_chars: int) -> None:
        """Create the window and evidence retention for one stream."""
        self.bounded = BoundedText(max_chars)
        self._evidence = _EvidenceBuffer()
        self._lines = _LineSplitter(self._evidence.feed)

    def feed(self, text: str) -> None:
        """Accept one normalised chunk."""
        self.bounded.feed(text)
        self._lines.feed(text)

    def close(self) -> str:
        """Finish the final line and return the retained evidence."""
        self._lines.finish()
        return self._evidence.result()


class CapturedProcess(LaunchedProcess):
    """A started child's bounded result and exhaustion evidence.

    ``disk_exhausted`` is computed from the evidence the capture retained,
    not only from the displayed window. A marker in the dropped middle of a
    large stream therefore still classifies the failure.
    """

    disk_exhausted: bool

    def __init__(  # ruff:ignore[too-many-arguments]  # mirrors the stdlib result it extends.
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
        super().__init__(args, returncode, stdout, stderr, launched=launched)
        self.disk_exhausted = disk_exhausted


def _feed_decoded(
    decoder: codecs.IncrementalDecoder,
    translator: _NewlineTranslator,
    sink: _StreamSink,
    data: bytes,
) -> None:
    """Decode one chunk and feed the normalised text to the sink."""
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
    except Exception as exc:  # ruff:ignore[BLE001]  # a reader must report every failure to its caller.
        failures.append(exc)
        _drain(stream)
    finally:
        stream.close()


def _start_readers(  # ruff:ignore[too-many-arguments]  # two pipes, two sinks, the decode policy and the shared failure list are distinct inputs.
    stdout: typ.BinaryIO,
    stderr: typ.BinaryIO,
    stdout_sink: _StreamSink,
    stderr_sink: _StreamSink,
    *,
    errors: str,
    failures: list[BaseException],
) -> list[threading.Thread]:
    """Start one reader thread per pipe and return the threads."""
    readers = [
        threading.Thread(
            target=_read_stream,
            args=(stdout, stdout_sink),
            kwargs={"errors": errors, "failures": failures},
            name="capture-stdout",
            daemon=True,
        ),
        threading.Thread(
            target=_read_stream,
            args=(stderr, stderr_sink),
            kwargs={"errors": errors, "failures": failures},
            name="capture-stderr",
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    return readers


def run(  # ruff:ignore[too-many-arguments,too-many-locals]  # command, directory, limit, environment and decode policy are distinct inputs; the capture state is local to one run.
    cmd: list[str],
    cwd: Path,
    max_chars: int,
    *,
    unset: typ.Iterable[str] = (),
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
    errors: str = "replace",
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

    Returns
    -------
    subprocess.CompletedProcess[str]
        A :class:`CapturedProcess` for a started child, or the shared
        synthetic result for a working directory that does not exist. The
        standard streams are the retained windows, not the full output.

    """
    resolved_environ, resolved_home = _resolve_environment(environ, home)
    try:
        proc = subprocess.Popen(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: argv is controlled, no shell.
            cmd,
            cwd=str(cwd),
            text=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subprocess_env(unset, environ=resolved_environ, home=resolved_home),
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        invalid_cwd = _invalid_cwd_result(cmd, cwd, exc)
        if invalid_cwd is None:
            raise
        return invalid_cwd

    stdout_sink = _StreamSink(max_chars)
    stderr_sink = _StreamSink(max_chars)
    failures: list[BaseException] = []
    readers = _start_readers(
        typ.cast("typ.BinaryIO", proc.stdout),
        typ.cast("typ.BinaryIO", proc.stderr),
        stdout_sink,
        stderr_sink,
        errors=errors,
        failures=failures,
    )
    for reader in readers:
        reader.join()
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
