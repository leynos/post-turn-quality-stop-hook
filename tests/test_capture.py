"""Exercise bounded subprocess capture and its truncation invariant."""

from __future__ import annotations

import itertools
import json
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mutmut_support import MUTMUT_INSTRUMENTED

from post_turn_quality_stop_hook import capture as capture_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

#: Exit status the child in the first capture case returns.
_CHILD_EXIT_STATUS = 3

#: Output budget used by the allocation and drain cases.
_OUTPUT_BUDGET = 12000


def _python(code: str) -> list[str]:
    """Return an argv that runs one Python snippet in a child process."""
    return [sys.executable, "-c", code]


def _chunks(text: str, cuts: list[int]) -> list[str]:
    """Split ``text`` at the supplied positions."""
    positions = sorted({0, len(text), *(min(cut, len(text)) for cut in cuts)})
    return [text[start:end] for start, end in itertools.pairwise(positions)]


def _feed_in_chunks(
    accumulator: capture_mod.BoundedText,
    text: str,
    cuts: list[int],
) -> None:
    """Feed ``text`` through a chain of chunk boundaries."""
    for chunk in _chunks(text, cuts):
        accumulator.feed(chunk)


class TestBoundedText:
    """The accumulator produces exactly the truncation the full text would."""

    @given(
        text=st.text(max_size=2000),
        max_chars=st.integers(min_value=-2, max_value=500),
        cuts=st.lists(st.integers(min_value=0, max_value=2000), max_size=12),
    )
    def test_truncating_the_window_matches_truncating_the_full_text(
        self, text: str, max_chars: int, cuts: list[int]
    ) -> None:
        """Every limit and every chunk split preserves the truncate result."""
        accumulator = capture_mod.BoundedText(max_chars)
        _feed_in_chunks(accumulator, text, cuts)

        assert exec_mod.truncate(accumulator.text, max_chars) == exec_mod.truncate(
            text, max_chars
        ), (
            "the retained window must truncate exactly like the full text, "
            f"limit={max_chars}, window={accumulator.text!r}, full={text!r}"
        )

    def test_a_non_positive_limit_retains_nothing(self) -> None:
        """A zero or negative budget keeps no text but still accepts input."""
        accumulator = capture_mod.BoundedText(0)

        accumulator.feed("output")
        accumulator.feed("more output")

        assert accumulator.text == ""

    def test_text_below_twice_the_limit_is_retained_in_full(self) -> None:
        """A stream that never exceeds twice the budget keeps every character."""
        accumulator = capture_mod.BoundedText(10)
        text = "abcdefghijklmnopqrst"

        accumulator.feed(text)

        assert accumulator.text == text

    def test_overflow_retains_the_first_and_last_window(self) -> None:
        """One character past twice the budget switches to head and tail."""
        accumulator = capture_mod.BoundedText(5)
        text = "abcdefghijklmnopqrstu"

        accumulator.feed(text)

        assert accumulator.text == "abcde" + "qrstu"


class TestStreamingProperties:
    """Streamed adapters agree with a single call under any chunk split."""

    @given(
        text=st.text(max_size=1000),
        cuts=st.lists(st.integers(min_value=0, max_value=1000), max_size=10),
    )
    def test_ansi_stripping_is_chunk_invariant(
        self, text: str, cuts: list[int]
    ) -> None:
        """The streamed sanitizer equals ``strip_ansi`` of the full text."""
        stripper = capture_mod._AnsiStripper()
        streamed = (
            "".join(stripper.feed(chunk) for chunk in _chunks(text, cuts))
            + stripper.finish()
        )

        assert streamed == capture_mod.strip_ansi(text)

    @given(
        text=st.text(max_size=1000),
        cuts=st.lists(st.integers(min_value=0, max_value=1000), max_size=10),
    )
    def test_newline_translation_is_chunk_invariant(
        self, text: str, cuts: list[int]
    ) -> None:
        """The streamed translator equals one call on the full text."""
        whole = capture_mod._NewlineTranslator()
        expected = whole.feed(text) + whole.finish()

        chunked = capture_mod._NewlineTranslator()
        actual = (
            "".join(chunked.feed(chunk) for chunk in _chunks(text, cuts))
            + chunked.finish()
        )

        assert actual == expected

    @given(
        text=st.integers(min_value=2, max_value=8).map(
            lambda blocks: "a" * (24 * blocks) + "No space left on device"
        ),
        cuts=st.lists(st.integers(min_value=0, max_value=300), max_size=10),
    )
    def test_segments_keep_the_prefix_and_the_budget(
        self, text: str, cuts: list[int]
    ) -> None:
        """Continuations start with the original prefix and stay bounded."""
        limit = 32
        overlap = 8
        context = 4
        segments: list[str] = []
        with (
            mock.patch.object(capture_mod, "_EVIDENCE_LIMIT_CHARS", limit),
            mock.patch.object(capture_mod, "_LINE_OVERLAP_CHARS", overlap),
            mock.patch.object(capture_mod, "_SEGMENT_CONTEXT_CHARS", context),
        ):
            splitter = capture_mod._LineSplitter(segments.append)
            for chunk in _chunks(text, cuts):
                splitter.feed(chunk)
            splitter.finish()

        assert segments, "a later diagnostic must retain a continuation"
        for segment in segments:
            assert len(segment) <= limit + context
            assert segment.startswith(text[:context]), (
                f"continuation lost the prefix: {segment!r}"
            )


class TestAnsiStripper:
    """ANSI sequences split across chunks are stripped without leaking text."""

    def test_a_sequence_split_between_chunks_is_held(self) -> None:
        """The incomplete suffix waits for the chunk that completes it."""
        stripper = capture_mod._AnsiStripper()

        first = stripper.feed("red\x1b[3")
        second = stripper.feed("1mtext\x1b[0m")

        assert first == "red"
        assert second == "text"
        assert stripper.finish() == ""

    def test_a_sequence_at_the_end_is_stripped_at_finish(self) -> None:
        """The held suffix is sanitized when the stream ends."""
        stripper = capture_mod._AnsiStripper()

        assert stripper.feed("text\x1b[0m") == "text"
        assert stripper.finish() == ""

    def test_an_oversized_osc_is_discarded_until_its_bel(self) -> None:
        """An OSC payload over the budget suppresses content, not the stream."""
        stripper = capture_mod._AnsiStripper()

        assert stripper.feed("\x1b]0;title" + "a" * 5000) == ""
        assert stripper.feed("hidden") == ""
        assert stripper.feed("\x07visible") == "visible"

    def test_an_oversized_osc_discards_through_a_split_st(self) -> None:
        """A terminator split across reads still ends the discarded payload."""
        stripper = capture_mod._AnsiStripper()

        assert stripper.feed("\x1b]0;title" + "a" * 5000) == ""
        assert stripper.feed("hidden\x1b") == ""
        assert stripper.feed("\\visible") == "visible"

    def test_plain_text_after_a_complete_escape_is_released(self) -> None:
        """Only an incomplete sequence is held, not the text that follows it.

        Holding everything after the last escape would grow without bound for
        a command that prints one colour code and then megabytes of text.
        """
        stripper = capture_mod._AnsiStripper()

        assert stripper.feed("\x1b[31m") == ""
        released = "".join(
            stripper.feed("x" * capture_mod._READ_SIZE) for _ in range(128)
        )

        assert len(released) == 128 * capture_mod._READ_SIZE, (
            f"expected every plain character to be released, got {len(released)}"
        )
        assert stripper._pending == "", (
            f"expected no held suffix, got {len(stripper._pending)} characters"
        )


class TestCapturedRun:  # ruff:ignore[too-many-public-methods]  # one fixture covers the runner's stream, error and classification contracts.
    """Real children exercise the threaded runner and its contracts."""

    def test_captures_both_streams_and_the_exit_status(self, tmp_path: Path) -> None:
        """Standard output and error are captured separately with the status."""
        result = capture_mod.run(
            _python(
                "import sys; "
                "print('to stdout'); "
                "print('to stderr', file=sys.stderr); "
                "sys.exit(3)"
            ),
            tmp_path,
            12000,
        )

        assert result.returncode == _CHILD_EXIT_STATUS, (
            f"expected status {_CHILD_EXIT_STATUS}, got {result.returncode!r}"
        )
        assert "to stdout" in result.stdout, f"got {result.stdout!r}"
        assert "to stderr" in result.stderr, f"got {result.stderr!r}"

    def test_drains_high_output_on_both_streams_without_deadlocking(
        self, tmp_path: Path
    ) -> None:
        """Both pipes are read concurrently, so a full pipe cannot wedge.

        A single-threaded reader could drain stdout to its limit and then wait
        for a child blocked writing stderr. The result also shows the window
        stayed at the configured budget.
        """
        result = capture_mod.run(
            _python(
                "import sys\n"
                "payload = 'x' * 1024\n"
                "for _ in range(2048):\n"
                "    sys.stdout.write(payload)\n"
                "    sys.stderr.write(payload)\n"
            ),
            tmp_path,
            256,
        )

        assert result.returncode == 0, result.stderr
        budget = 256
        assert len(exec_mod.truncate(result.stdout, budget)) == budget, (
            f"expected a full stdout window, got {len(result.stdout)}"
        )
        assert len(exec_mod.truncate(result.stderr, budget)) == budget, (
            f"expected a full stderr window, got {len(result.stderr)}"
        )

    def test_an_invalid_working_directory_uses_the_shared_synthetic_result(
        self, tmp_path: Path
    ) -> None:
        """A missing cwd is a launch failure with empty output, not an escape."""
        missing = tmp_path / "missing"

        result = capture_mod.run(_python("pass"), missing, 12000)

        assert result.returncode == 1
        assert result.stdout == ""
        assert str(missing) in result.stderr
        assert process_mod.command_launched(result) is False, (
            "no child started, so the result must not claim one did"
        )

    def test_a_missing_executable_raises_file_not_found(self, tmp_path: Path) -> None:
        """The executable's absence belongs to the caller's launch handling."""
        with pytest.raises(FileNotFoundError):
            capture_mod.run(
                ["definitely-not-a-real-executable-6d1f"],
                tmp_path,
                12000,
            )

    def test_a_decode_error_is_raised_after_the_child_exits(
        self, tmp_path: Path
    ) -> None:
        """The reader drains, reaps the child, then reports the decode failure.

        Raising from the reader thread would leave the child running and the
        other pipe undrained. The marker proves the child reached its exit
        path before the caller saw the exception.
        """
        marker = tmp_path / "child-exited"

        with pytest.raises(UnicodeDecodeError):
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.buffer.write(b'\\xff\\xfe')\n"
                    "sys.stdout.buffer.flush()\n"
                    f"open({str(marker)!r}, 'w').close()\n"
                ),
                tmp_path,
                12000,
                errors="strict",
            )

        assert marker.exists(), "the child must have exited before the error surfaced"

    def test_a_marker_in_the_dropped_middle_still_classifies(
        self, tmp_path: Path
    ) -> None:
        """Evidence retention reads the whole stream, not only the window."""
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('x' * 20000 + '\\n')\n"
                    "sys.stdout.write('No space left on device\\n')\n"
                    "sys.stdout.write('x' * 20000 + '\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                1000,
            ),
        )

        assert "No space left" not in result.stdout, (
            "the middle of the stream must not survive into the display window"
        )
        assert result.disk_exhausted is True, (
            "the classification must still see the dropped middle"
        )

    def test_an_ansi_split_phrase_in_the_dropped_middle_still_classifies(
        self, tmp_path: Path
    ) -> None:
        """Colour inside the phrase must not make evidence retention miss it.

        The raw line no longer matches the phrase, and the previous classifier
        also matched the ANSI-stripped form. Retention asks the same second
        question before deciding the line is irrelevant.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.buffer.write(b'x' * 20000 + b'\\n')\n"
                    "sys.stdout.buffer.write("
                    "b'\\x1b[31mNo space left\\x1b[0m on device\\n')\n"
                    "sys.stdout.buffer.write(b'x' * 20000 + b'\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                1000,
            ),
        )

        assert "No space left" not in result.stdout, (
            "the coloured phrase must be outside the display window"
        )
        assert result.disk_exhausted is True, (
            "the stripped evidence line must still classify the failure"
        )

    def test_a_pytest_source_block_with_a_separator_is_not_exhaustion(
        self, tmp_path: Path
    ) -> None:
        """The separator bounds the source block, so its phrase is excluded.

        An isolated strong copy of the indented phrase would lose the marker
        line that excludes it. The protected window therefore leaves indented
        lines with their surrounding context.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'________________________ test ________________________\\n')\n"
                    "sys.stdout.write("
                    "'    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.stdout.write('E       AssertionError\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "a pytest source block bounded by a separator is not a disk report"
        )

    def test_a_zero_limit_still_drains_and_classifies(self, tmp_path: Path) -> None:
        """A zero capture budget keeps no text but still reads the evidence."""
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys; "
                    "sys.stdout.write('No space left on device\\n'); "
                    "sys.exit(1)"
                ),
                tmp_path,
                0,
            ),
        )

        assert result.stdout == ""
        assert result.disk_exhausted is True

    def test_pytest_source_context_is_not_exhaustion(self, tmp_path: Path) -> None:
        """Evidence keeps the context that excludes a quoted phrase.

        The candidate line is outside the display window, so discarding its
        neighbouring ``>`` and ``E`` lines would turn a pytest source excerpt
        into a false disk report.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.stdout.write('E       AssertionError\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "a pytest source excerpt quoting the phrase is not disk exhaustion"
        )

    def test_the_output_budget_applies_after_ansi_stripping(
        self, tmp_path: Path
    ) -> None:
        """A short error surrounded by colour still reaches the window.

        The old capture stripped before truncating. Applying the budget to raw
        text would let escape sequences consume the whole window and hide the
        error the base revision reported.
        """
        result = capture_mod.run(
            _python(
                "import sys\n"
                "sys.stdout.buffer.write(b'\\x1b[31m' * 5000)\n"
                "sys.stdout.buffer.write(b'error: boom\\n')\n"
                "sys.stdout.buffer.write(b'\\x1b[0m' * 5000)\n"
                "sys.exit(1)\n"
            ),
            tmp_path,
            100,
        )

        assert "error: boom" in result.stdout, (
            f"the sanitized error must survive the budget, got {result.stdout!r}"
        )

    def test_a_traceback_source_line_deep_in_the_stream_is_not_evidence(
        self, tmp_path: Path
    ) -> None:
        """The streaming classifier skips indented source after a traceback.

        The header can be more than one context window away from the quoted
        phrase, so the scanner tracks traceback state instead of relying on a
        fixed number of preceding lines.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('Traceback (most recent call last):\\n')\n"
                    "for index in range(60):\n"
                    "    sys.stdout.write("
                    "'    line %d: No space left on device\\n' % index)\n"
                    "sys.stdout.write(\"NameError: name 'x' is not defined\\n\")\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is False, (
            "an indented traceback source line is not a disk report"
        )

    def test_evidence_late_in_one_very_long_line_is_retained(
        self, tmp_path: Path
    ) -> None:
        """Segmenting an oversized line must not discard its later evidence.

        The phrase sits after the first evidence-limit characters of a single
        line, where discarding the remainder would lose it.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('x' * (1 << 20))\n"
                    "sys.stdout.write('No space left on device')\n"
                    "sys.stdout.write('x' * (1 << 20))\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is True, (
            "a report after the first evidence segment must still classify"
        )

    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's per-call trampoline makes a 60,000-line flood too slow",
    )
    def test_an_early_report_survives_a_later_candidate_flood(
        self, tmp_path: Path
    ) -> None:
        """Evidence retention keeps the first budget as well as the last.

        Later expectation lines are candidates the classifier rejects. If the
        rolling buffer dropped the early genuine report, the failure would no
        longer be classified as disk exhaustion.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('write failed: No space left on device\\n')\n"
                    "for _ in range(60000):\n"
                    "    sys.stdout.write('assert error: ENOSPC\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is True, (
            "the early write failure must survive the later expectation flood"
        )

    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's per-call trampoline makes a 60,000-line flood too slow",
    )
    def test_an_indented_watch_limit_survives_a_candidate_flood(
        self, tmp_path: Path
    ) -> None:
        """A later indented watch-limit line is retained with its context.

        The early bare disk phrase must be excluded by the watch limit, so the
        protected evidence has to keep the watch line even though the context
        window discards it.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('No space left on device\\n')\n"
                    "for _ in range(60000):\n"
                    "    sys.stdout.write('assert error: ENOSPC\\n')\n"
                    "sys.stdout.write("
                    "'    System limit for number of file watchers reached\\n')\n"
                    "for _ in range(60000):\n"
                    "    sys.stdout.write('assert error: ENOSPC\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is False, (
            "the indented watch limit must suppress the bare disk phrase"
        )

    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's per-call trampoline makes a 60,000-line flood too slow",
    )
    def test_an_indented_genuine_report_survives_a_candidate_flood(
        self, tmp_path: Path
    ) -> None:
        """A real indented write failure is protected after context resolution."""
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "for _ in range(60000):\n"
                    "    sys.stdout.write('assert error: ENOSPC\\n')\n"
                    "sys.stdout.write("
                    "'    write failed: No space left on device\\n')\n"
                    "for _ in range(60000):\n"
                    "    sys.stdout.write('assert error: ENOSPC\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is True, (
            "an indented genuine write failure must still classify"
        )

    def test_a_long_assertion_line_keeps_its_expectation_exclusion(
        self, tmp_path: Path
    ) -> None:
        """Continuation segments retain the line's assertion prefix.

        Without the prefix, the segment holding the phrase would look like a
        real failure instead of a test expectation.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'assert ' + 'x' * (2 << 20) + "
                    "'No space left on device\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is False, (
            "an assertion line remains an expectation across segments"
        )

    def test_a_pytest_separator_without_an_error_detail_still_excludes_source(
        self, tmp_path: Path
    ) -> None:
        """A separator within the preceding context identifies the frame.

        The marker line has no ``E `` detail, so the separator is what makes
        the indented phrase source rather than a report.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'________________________ test ________________________\\n')\n"
                    "sys.stdout.write("
                    "'    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "the separator marks the indented phrase as source context"
        )

    def test_an_error_detail_without_a_separator_still_excludes_source(
        self, tmp_path: Path
    ) -> None:
        """An ``E `` detail alone identifies the pytest frame.

        Without a separator, the error detail is the only signal that the
        quoted phrase is source context rather than a disk report.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.stdout.write('E       AssertionError\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "the error detail marks the indented phrase as source context"
        )

    def test_an_expectation_marker_beyond_the_prefix_still_excludes_the_line(
        self, tmp_path: Path
    ) -> None:
        """A marker anywhere on the line excludes its later segments.

        The marker is beyond the copied prefix, so segmentation must carry
        the line's exclusion state explicitly.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'x' * 128 + ' assert ' + 'y' * (2 << 20) + "
                    "'No space left on device\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is False, (
            "a line containing an expectation marker is excluded as a whole"
        )

    @pytest.mark.timeout(180)
    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's trampoline allocation dominates the measured window",
    )
    def test_repeated_strong_evidence_stays_bounded(self, tmp_path: Path) -> None:
        """A flood of strong reports does not grow the protected group.

        The measurement runs in a fresh interpreter, as in the other
        allocation case, so it cannot disturb a caller's tracing session.
        """
        child_code = (
            "import sys\n"
            "line = 'No space left on device' + 'x' * 4000 + '\\n'\n"
            "for _ in range(5000):\n"
            "    sys.stdout.write(line)\n"
        )
        measurement = f"""
import json
import sys
import tracemalloc

from post_turn_quality_stop_hook import capture

child = {child_code!r}
tracemalloc.start()
result = capture.run([sys.executable, "-c", child], {str(tmp_path)!r}, 100)
if result.returncode != 0 or "No space left on device" not in result.stdout:
    raise SystemExit("strong-evidence flood did not complete")
_current, peak = tracemalloc.get_traced_memory()
print(json.dumps({{"returncode": result.returncode, "peak": peak}}))
"""
        completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
            [sys.executable, "-c", measurement],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,  # allocation is measured, not latency
        )

        assert completed.returncode == 0, completed.stderr
        observed = typ.cast("dict[str, object]", json.loads(completed.stdout))
        allocation_ceiling = 14 * 1024 * 1024
        peak = typ.cast("int", observed["peak"])
        assert peak < allocation_ceiling, (
            "a flood of strong evidence must stay bounded, but peak allocation "
            f"was {peak} bytes"
        )

    def test_an_expectation_marker_after_the_phrase_excludes_the_whole_line(
        self, tmp_path: Path
    ) -> None:
        """A marker later on the line still discards the earlier segment.

        The line is not published until it ends, so the phrase cannot become
        evidence before the expectation is seen.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write("
                    "'No space left on device ' + 'x' * (2 << 20) + "
                    "' assert expected\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                100,
            ),
        )

        assert result.disk_exhausted is False, (
            "the whole line is an expectation, wherever the marker appears"
        )

    def test_a_long_pytest_separator_still_excludes_source(
        self, tmp_path: Path
    ) -> None:
        """The retained separator keeps both runs of underscores.

        A fixed prefix would lose the trailing underscores the frame rule
        needs, so the protected context keeps separator lines whole.
        """
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('___' + 'a' * 80 + '___\\n')\n"
                    "sys.stdout.write("
                    "'    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "the long separator still marks the frame"
        )

    def test_a_pytest_separator_is_published_once_with_intervening_source(
        self, tmp_path: Path
    ) -> None:
        """Duplicating the separator would move it outside the frame lookback."""
        result = typ.cast(
            "capture_mod.CapturedProcess",
            capture_mod.run(
                _python(
                    "import sys\n"
                    "sys.stdout.write('___' + 'a' * 40 + '___\\n')\n"
                    "sys.stdout.write('    ordinary source one\\n')\n"
                    "sys.stdout.write('    ordinary source two\\n')\n"
                    "sys.stdout.write("
                    "'    message = \"No space left on device\"\\n')\n"
                    "sys.stdout.write('>       assert message\\n')\n"
                    "sys.exit(1)\n"
                ),
                tmp_path,
                10,
            ),
        )

        assert result.disk_exhausted is False, (
            "the separator must appear once within the frame lookback"
        )

    def test_an_expectation_word_before_long_whitespace_is_remembered(
        self,
    ) -> None:
        """``expected`` and its colon may be separated by many chunks."""
        sink = capture_mod._StreamSink(100)

        sink.feed("No space left on device " + "x" * (2 << 20) + " expected")
        sink.feed(" " * 128)
        sink.feed(":\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the pending expectation word must survive the whitespace"
        )

    def test_a_completed_expectation_at_a_chunk_boundary_is_excluded(
        self,
    ) -> None:
        """The ``expected ... :`` form is complete at the chunk boundary."""
        sink = capture_mod._StreamSink(100)

        sink.feed("No space left on device " + "x" * (2 << 20))
        sink.feed(" expected" + " " * 128 + ":")
        sink.feed("\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the completed colon form must not be deferred away"
        )

    def test_an_assertion_after_a_pending_expectation_is_excluded(self) -> None:
        """Skipped whitespace must still precede a later assertion marker."""
        sink = capture_mod._StreamSink(100)

        sink.feed("No space left on device " + "x" * (2 << 20) + " expected")
        sink.feed(" " * 128)
        sink.feed("assert value\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the whitespace keeps the assertion marker visible"
        )

    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's per-call trampoline makes a 50,000-line flood too slow",
    )
    def test_a_watch_flood_does_not_evict_a_write_report(self) -> None:
        """Watch-limit evidence has its own window, separate from writes."""
        sink = capture_mod._StreamSink(100)
        watch = "System limit for number of file watchers reached"

        for _ in range(25000):
            sink.feed(watch + "\n")
        sink.feed("write failed: No space left on device\n")
        for _ in range(25000):
            sink.feed(watch + "\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is True, (
            "the watch flood must not evict the explicit write failure"
        )

    def test_a_mixed_case_assertion_word_split_across_chunks(self) -> None:
        """``Assert`` followed by ``ionError`` is not an expectation."""
        sink = capture_mod._StreamSink(100)

        sink.feed("write failed: No space left on device Assert")
        sink.feed("ionError\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is True, (
            "the complete line is a disk report, not an expectation"
        )

    def test_a_complete_mixed_case_assertion_marker_is_excluded(self) -> None:
        """A mixed-case complete assertion marker still excludes the line."""
        sink = capture_mod._StreamSink(100)

        sink.feed("write failed: No space left on device Assertion\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the complete assertion marker must still be excluded"
        )

    def test_a_deep_pytest_source_block_still_excludes_the_phrase(self) -> None:
        """The marker can be more than eight lines after the quoted source."""
        sink = capture_mod._StreamSink(100)
        lines = [
            "___ test ___",
            *[f"    value{index} = 0" for index in range(12)],
            '    message = "No space left on device"',
            ">       assert False",
            "E       AssertionError",
        ]

        for line in lines:
            sink.feed(line + "\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the frame marker must still exclude the deep source block"
        )

    def test_an_indented_pytest_marker_still_excludes_a_deep_block(self) -> None:
        """The marker may itself carry leading indentation."""
        sink = capture_mod._StreamSink(100)
        lines = [
            "___ test ___",
            *[f"    value{index} = 0" for index in range(12)],
            '    message = "No space left on device"',
            "    >       assert False",
            "E       AssertionError",
        ]

        for line in lines:
            sink.feed(line + "\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "an indented marker must still exclude the deep source block"
        )

    def test_a_deep_frame_excludes_a_phrase_before_its_source(self) -> None:
        """The quoted phrase may precede the source lines and the marker."""
        sink = capture_mod._StreamSink(100)
        lines = [
            "___ test ___",
            '    message = "No space left on device"',
            *[f"    value{index} = 0" for index in range(12)],
            "    >       assert False",
            "E       AssertionError",
        ]

        for line in lines:
            sink.feed(line + "\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the frame must exclude a phrase that precedes its deep source"
        )

    def test_a_non_frame_marker_does_not_hide_indented_evidence(self) -> None:
        """A lone ``>`` line without frame evidence leaves the report alone."""
        sink = capture_mod._StreamSink(100)

        sink.feed("    write failed: No space left on device\n")
        sink.feed("> cleanup\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is True, (
            "the indented report is not excluded by a bare marker"
        )

    def test_a_source_marker_split_across_chunks_is_recognized(self) -> None:
        """Leading indentation and ``>`` may arrive in different chunks."""
        sink = capture_mod._StreamSink(100)

        sink.feed('___ test ___\n    message = "No space left on device"\n    ')
        sink.feed(">       assert message\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is False, (
            "the marker must exclude the source line after the split"
        )

    def test_a_chunk_boundary_does_not_create_an_expectation(self) -> None:
        """``assert`` followed by ``ionError`` in the next chunk is one word."""
        segments: list[str] = []
        splitter = capture_mod._LineSplitter(segments.append)

        splitter.feed("write failed: No space left on device assert")
        splitter.feed("ionError\n")
        splitter.finish()

        assert any("No space left on device" in segment for segment in segments), (
            f"the line must be published, got {segments!r}"
        )

    def test_a_lookback_boundary_does_not_create_an_expectation(self) -> None:
        """A window that starts at ``assert`` is not an assertion marker."""
        sink = capture_mod._StreamSink(100)
        prefix = "write failed: No space left on device x"
        suffix = "x" * 57

        sink.feed(prefix)
        sink.feed("assert ")
        sink.feed(suffix)
        sink.feed("\n")
        evidence = sink.close()

        assert capture_mod.streams_report_exhaustion(evidence, "") is True, (
            "a lookback boundary inside a word must not hide the disk report"
        )

    def test_every_stdout_chunk_reaches_the_streaming_sink(
        self, tmp_path: Path
    ) -> None:
        """A parser callback sees the normalized text as the child writes it."""
        collected: list[str] = []

        capture_mod.run(
            _python(
                "import sys; "
                "print('build check-fmt: phony'); "
                "print('build lint: phony')"
            ),
            tmp_path,
            100,
            on_stdout_chunk=collected.append,
        )

        assert "".join(collected) == ("build check-fmt: phony\nbuild lint: phony\n"), (
            f"expected every chunk, got {collected!r}"
        )

    def test_newlines_are_translated_like_text_mode(self, tmp_path: Path) -> None:
        """Carriage-return forms become the newlines text mode would produce."""
        result = capture_mod.run(
            _python(
                "import sys; "
                "sys.stdout.buffer.write(b'a\\r\\nb\\rc\\n'); "
                "sys.stdout.buffer.flush()"
            ),
            tmp_path,
            12000,
        )

        assert result.stdout == "a\nb\nc\n", f"got {result.stdout!r}"

    @pytest.mark.timeout(180)
    @pytest.mark.skipif(
        MUTMUT_INSTRUMENTED,
        reason="mutmut's trampoline allocation dominates the measured window",
    )
    def test_peak_allocation_stays_far_below_the_streamed_output(
        self, tmp_path: Path
    ) -> None:
        """Twenty megabytes of output costs a bounded window, not the stream.

        The measurement runs in a fresh interpreter, so it cannot disturb a
        tracing session the test runner or another fixture already started.
        The traced process only runs the capture itself; the twenty-megabyte
        stream comes from a child of that process.
        """
        child_code = (
            "import sys\n"
            "line = 'x' * 1023 + '\\n'\n"
            "for _ in range(20480):\n"
            "    sys.stdout.write(line)\n"
        )
        measurement = f"""
import json
import sys
import tracemalloc

from post_turn_quality_stop_hook import capture

child = {child_code!r}
tracemalloc.start()
result = capture.run([sys.executable, "-c", child], {str(tmp_path)!r}, 12000)
_current, peak = tracemalloc.get_traced_memory()
print(json.dumps({{
    "returncode": result.returncode,
    "stdout": result.stdout,
    "peak": peak,
}}))
"""
        completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
            [sys.executable, "-c", measurement],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,  # allocation is measured, not latency
        )

        assert completed.returncode == 0, completed.stderr
        observed = typ.cast("dict[str, object]", json.loads(completed.stdout))
        assert observed["returncode"] == 0, observed
        window = exec_mod.truncate(typ.cast("str", observed["stdout"]), _OUTPUT_BUDGET)
        assert len(window) == _OUTPUT_BUDGET, (
            f"expected the configured window, got {len(window)}"
        )
        allocation_ceiling = 8 * 1024 * 1024
        peak = typ.cast("int", observed["peak"])
        assert peak < allocation_ceiling, (
            "capture must not retain the streamed output in memory, but peak "
            f"allocation was {peak} bytes"
        )


class TestEvidenceCandidate:
    """The coarse evidence filter keeps every token the classifier can read."""

    @pytest.mark.parametrize(
        "line",
        [
            "No space left on device",
            "write failed: ENOSPC",
            "npm ERR! code ENOSPC",
            "error: os error 28",
            "System limit for number of file watchers reached",
            "\x1b[31mNo space left\x1b[0m on device",
            "write failed: \x1b[31mENOSPC\x1b[0m",
        ],
    )
    def test_diagnostic_lines_are_candidates(self, line: str) -> None:
        """Each exhaustion and watch-limit shape survives the filter."""
        assert capture_mod.is_exhaustion_candidate(line) is True

    def test_punctuation_separated_enospc_is_a_candidate(self) -> None:
        """The final classifier decides; the filter keeps every ENOSPC line."""
        assert (
            capture_mod.is_exhaustion_candidate(
                "write failed; the reported error was ENOSPC."
            )
            is True
        )

    def test_unrelated_output_is_not_a_candidate(self) -> None:
        """An ordinary line costs one cheap substring scan, not a regex pass."""
        assert capture_mod.is_exhaustion_candidate("compiling module 17 of 20") is False
