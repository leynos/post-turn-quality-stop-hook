"""One run writes one terminal record, whatever interrupts the commit.

A terminal record is appended and then the delivery flag is published. A
kernel signal delivered to the thread that takes the mask stays pending until
the flag is set. A signal accepted by a *different* thread is different: the
interpreter dispatches that handler on the main thread at a bytecode boundary,
which can fall between the append and the flag write. The log therefore claims
the run before appending, so a re-entrant ``finish`` cannot open a second
terminal record for one invocation.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import typing as typ
from pathlib import Path

import pytest

from post_turn_quality_stop_hook.decision_log import (
    DecisionLog,
    InvocationContext,
)
from post_turn_quality_stop_hook.decision_log.adapters import signal_name
from post_turn_quality_stop_hook.decision_log.clock import SystemClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.decision_log import RecordSink


@contextlib.contextmanager
def _no_mask() -> cabc.Iterator[None]:
    """Hold no signal, so a test sees only the delivery claim at work."""
    yield


class _InterleavingSink:
    """Sink that runs a callback after its first append.

    The callback stands in for a signal handler the interpreter dispatches
    between the append and the delivery-flag write, which is the window the
    regression test targets. Running it from inside ``write`` makes that
    interleaving deterministic instead of timing-dependent.
    """

    def __init__(self, after_first_write: cabc.Callable[[], None]) -> None:
        """Store the callback and start with no records."""
        self._after_first_write = after_first_write
        self.records: list[dict[str, object]] = []
        self._ran = False

    def write(self, record: cabc.Mapping[str, object]) -> None:
        """Keep the record, then run the callback once, on the terminal one.

        The interleaving under test is between appending the terminal record
        and publishing the delivery flag, so the callback must fire from that
        append rather than from the earlier start record.
        """
        self.records.append(dict(record))
        if not self._ran and record["record_type"] == "finish":
            self._ran = True
            self._after_first_write()

    def prune(self, today: object, retention_days: int) -> None:
        """Succeed without pruning, so only the write path is exercised."""
        del today, retention_days


def _log(sink: object) -> DecisionLog:
    """Build a log writing through ``sink`` with a mask that changes nothing."""
    return DecisionLog(
        InvocationContext(
            correlation={}, start_dir=Path("/repo"), base_ref="origin/main"
        ),
        sink=typ.cast("RecordSink", sink),
        clock=SystemClock(),
        run_id_factory=lambda: "run-id",
        pid=os.getpid(),
        signal_name=signal_name,
        terminal_commit=_no_mask,
        on_error=lambda _message: None,
    )


def test_a_reentrant_finish_during_the_commit_writes_one_terminal_record() -> None:
    """A dispatch between the append and the flag cannot add a second record.

    The sink runs ``finish`` again from inside its own append, which is the
    Python-level dispatch a signal accepted by another thread produces. The
    run must still hold exactly one terminal record.
    """
    log: DecisionLog | None = None

    def reenter() -> None:
        """Finish from inside the append, as a dispatched handler would."""
        assert log is not None, "the log must exist before the handler runs"
        log.finish(decision="interrupted", exit_code=143, signal_name="SIGTERM")

    sink = _InterleavingSink(reenter)
    log = _log(sink)
    log.write_start()

    log.finish(exit_code=0)

    terminal = [record for record in sink.records if record["record_type"] == "finish"]
    assert len(terminal) == 1, (
        f"one invocation must hold one terminal record, got {terminal!r}"
    )


def test_a_signal_before_the_record_still_records_an_interruption() -> None:
    """The claim only covers delivery; an earlier signal is still recorded."""
    sink = _InterleavingSink(after_first_write=lambda: None)
    log = _log(sink)
    log.write_start()

    log.record_signal(signal.SIGTERM)
    log.finish(exit_code=0)

    terminal = [record for record in sink.records if record["record_type"] == "finish"]
    assert len(terminal) == 1, (
        f"one invocation must hold one terminal record, got {terminal!r}"
    )
    assert terminal[0]["decision"] == "interrupted", (
        "a signal before the terminal record must be the one recorded, got "
        f"{terminal[0]!r}"
    )


@pytest.mark.skipif(
    not hasattr(signal, "pthread_sigmask"), reason="requires a thread signal mask"
)
def test_sigterm_from_a_worker_thread_during_commit_writes_one_terminal_record(
    tmp_path: Path,
) -> None:
    """A process-directed SIGTERM accepted elsewhere leaves one record.

    A worker thread accepts the signal while the main thread is committing the
    terminal record. The mask is per thread, so it cannot stop that dispatch;
    only claiming the run before the append keeps the record unique.

    The interleaving is forced rather than hoped for. The sink blocks the main
    thread inside the terminal append until the worker has raised its signal,
    so the worker cannot send it before the claim, after the append, or after
    ``finish`` returns: all three would leave the test passing without
    exercising the regression.

    Cleanup order matters as much as the interleaving. The worker is released
    and joined before the handler is restored, so a worker that fails to send
    its signal sends it while the test handler is still installed; restoring
    first would let a late ``SIGTERM`` reach ``SIG_DFL`` and kill the runner.
    The mask is restored to the state saved at the start rather than
    unconditionally unblocked.
    """
    del tmp_path
    original = signal.getsignal(signal.SIGTERM)
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    worker: threading.Thread | None = None
    appended = threading.Event()
    released = threading.Event()
    log: DecisionLog | None = None

    class _CoordinatingSink:
        """Hold the terminal append until the worker's signal is delivered."""

        def __init__(self) -> None:
            """Start with no records."""
            self.records: list[dict[str, object]] = []

        def write(self, record: cabc.Mapping[str, object]) -> None:
            """Signal the worker, then wait inside the append for its signal."""
            if record["record_type"] == "finish":
                appended.set()
                assert released.wait(timeout=5), (
                    "the worker never delivered its signal into the commit"
                )
            self.records.append(dict(record))

        def prune(self, today: object, retention_days: int) -> None:
            """Succeed without pruning."""
            del today, retention_days

    def on_signal(_signum: int, _frame: object) -> None:
        """Record the interruption the way the run's guard does."""
        assert log is not None, "the log must exist before the handler runs"
        log.record_signal(signal.SIGTERM)

    def accept_and_send() -> None:
        """Accept the process-directed signal once the append is under way."""
        try:
            appended.wait(timeout=5)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            # Release the main thread on every path, so a failure here reports
            # an assertion instead of hanging the test.
            released.set()

    try:
        signal.signal(signal.SIGTERM, on_signal)
        sink = _CoordinatingSink()
        log = _log(sink)
        log.write_start()
        worker = threading.Thread(target=accept_and_send, daemon=True)
        worker.start()

        log.finish(exit_code=0)
        assert appended.wait(timeout=5), "the finish record was never appended"
    finally:
        # Release and join before restoring the handler; see the docstring.
        released.set()
        if worker is not None:
            worker.join(timeout=5)
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        signal.signal(signal.SIGTERM, original)

    terminal = [record for record in sink.records if record["record_type"] == "finish"]
    assert len(terminal) == 1, (
        f"one invocation must hold one terminal record, got {terminal!r}"
    )
