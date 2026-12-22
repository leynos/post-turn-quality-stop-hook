"""Orchestrate one invocation's decision log.

The log writes each record through the sink and keeps the stage, gate, and
command facts in a
:class:`~post_turn_quality_stop_hook.decision_log.assembly.RunRecord`. It owns
no record shape of its own, no storage policy, no signal mask, and no retention
schedule: those live in their own units, so record orchestration stays the only
concern here.

The sink is required and supplied by the caller. Only
:mod:`post_turn_quality_stop_hook.decision_log.composition` builds the default
JSONL adapter, so this module imports no Git query and no filesystem adapter.

The time source, run-identifier source, process identifier, signal-name
mapping, and terminal-commit mask are all required collaborators. The
composition root binds the process-backed implementations, so this unit never
reads the clock, the process, or the signal module itself: a test supplies
fixed values and proves the record shape without patching process globals.
"""

from __future__ import annotations

import contextlib
import typing as typ

from post_turn_quality_stop_hook.decision_log.assembly import RunRecord, _bounded
from post_turn_quality_stop_hook.decision_log.bounds import _bounded_value
from post_turn_quality_stop_hook.decision_log.constants import (
    HOOK_VERSION,
    PRODUCER,
    SCHEMA_VERSION,
)
from post_turn_quality_stop_hook.decision_log.schedule import RetentionSchedule
from post_turn_quality_stop_hook.decision_log.stats import StorageStats
from post_turn_quality_stop_hook.decision_log.timing import _elapsed_ms
from post_turn_quality_stop_hook.recording import CommandProgress

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.decision_log.clock import Clock
    from post_turn_quality_stop_hook.decision_log.records import (
        InvocationContext,
        RecordSink,
    )
    from post_turn_quality_stop_hook.decision_log.settings import DecisionLogSettings


class DecisionLog:
    """Collect structured records for one hook invocation.

    The log writes through the sink it is given and never builds one: the
    JSONL adapter and the Git queries its policy asks are chosen at the
    composition root in :mod:`.composition`, so this unit depends only on the
    storage port. A test substitutes an in-memory sink and the log behaves the
    same way.

    Parameters
    ----------
    context
        Facts identifying and locating the invocation.
    sink
        Persistence adapter every record is delivered to. It is required, so no
        constructor silently decides where a record is stored.
    clock
        Time source. It is required: the composition root binds ``SystemClock``
        and a unit test supplies a fixed clock.
    run_id_factory
        Identifier source. It is required for the same reason: a random UUID is
        a composition choice, not a domain default.
    pid
        Process identifier recorded with every record. It is required, so this
        unit never reads ``os.getpid`` itself.
    signal_name
        Mapping from a signal number to the name a record carries. The
        composition root binds the platform's signal table.
    terminal_commit
        Context manager that masks catchable signals while a terminal record
        and its delivery flag commit. The composition root binds the signal
        mask, so this unit imports no signal module.
    storage
        Telemetry collector the log writes its storage record from. A
        substituted sink keeps its own unless the caller supplies a collector,
        so the log never reads one back from the sink.
    started
        Monotonic timestamp at which the hook process began its work.
    on_error
        Callback for storage failures this log reports itself. It receives
        fixed text with no path and no exception detail. The composition layer
        supplies it, matching the sink and policy, so this class holds no
        warning channel default of its own.

    """

    def __init__(  # ruff:ignore[too-many-parameters]  # each collaborator is a distinct substitution seam.
        self,
        context: InvocationContext,
        *,
        sink: RecordSink,
        clock: Clock,
        run_id_factory: cabc.Callable[[], str],
        pid: int,
        signal_name: cabc.Callable[[int], str],
        terminal_commit: cabc.Callable[[], contextlib.AbstractContextManager[None]],
        storage: StorageStats | None = None,
        started: float | None = None,
        on_error: cabc.Callable[[str], None],
    ) -> None:
        """Prepare to track the run; :meth:`write_start` delivers the record.

        ``started`` is the monotonic timestamp at which the hook process began
        its work. Passing it makes the finish record's total duration include
        startup, which happens before the log exists.
        """
        self._clock = clock
        self._signal_name = signal_name
        self._terminal_commit = terminal_commit
        self._on_error = on_error
        # The collector is an explicit dependency rather than something read
        # back from the sink: a substituted sink need not keep telemetry, and
        # the log must still be able to describe the storage it asked for.
        self._storage = storage or StorageStats()
        self._sink = sink
        self._correlation = {
            key: _bounded_value(value) for key, value in context.correlation.items()
        }
        self._run = RunRecord(
            self._clock,
            started=self._clock.monotonic() if started is None else started,
        )
        self._start_dir = str(context.start_dir)
        self._base_ref = context.base_ref
        self._run_id = run_id_factory()
        self._pid = pid
        self._disabled = False
        # Delivery, not assembly, is what happens once. A signal that arrives
        # after the finish record is built but before it is written calls
        # ``record_signal``; leaving delivery open lets that handler write the
        # interrupted record instead of finding the run already finished.
        self._delivered = False
        # Construction and start-record delivery are separate so the
        # composition root can install the signal guard before the start
        # record becomes visible. Every terminal command delivers the start
        # first, so a finish can never precede its start.
        self._started = False
        # A claim separate from delivery: the start may be claimed while its
        # append is still in flight, and the re-entrant handler needs to tell
        # that interval apart from "already delivered".
        self._start_claimed = False
        self._start_appending = False
        # Retention is a helper the composition edge invokes once the
        # configured window is known; the log only wires it to its sink.
        self.retention = RetentionSchedule(
            self._sink,
            self._clock,
            is_disabled=lambda: self._disabled,
            on_error=on_error,
        )

    @property
    def run_id(self) -> str:
        """Stable identifier shared by every record in this invocation."""
        return self._run_id

    @property
    def disabled(self) -> bool:
        """Whether a later configuration opted out of further records."""
        return self._disabled

    def write_start(self) -> bool:
        """Write the run's ``start`` record exactly once.

        Construction and start delivery are separate so the composition root
        can install the signal guard first and only then make the start record
        visible.

        Returns
        -------
        bool
            Whether the start is on disk. A caller that receives ``False`` is
            itself inside the delivery: a signal accepted by another thread is
            dispatched on this one at a bytecode boundary, and its handler
            called back in while the outer append was in flight. The outer
            append cannot complete once the handler terminates the process, so
            the re-entrant caller writes the start itself and then proceeds.
            That is what keeps a ``finish`` from preceding its ``start``, which
            a claim that merely suppressed the re-entrant write would not.

        """
        if self._started or self._disabled:
            return True
        with self._terminal_commit():
            if self._started:
                return True
            if self._start_claimed and not self._start_appending:
                # This call is the re-entrant one and the outer delivery has
                # not reached the append. The outer call cannot complete once
                # the handler terminates the process, so this one writes the
                # start, and whatever the handler writes next follows it.
                self._append_start()
                return True
            if self._start_claimed:
                # The sink is already receiving the record, so it must not be
                # written twice. If the handler terminates the process here the
                # run is left with a start and no finish, which is the log's
                # documented signature of an interrupted run.
                return False
            self._start_claimed = True
            try:
                self._append_start()
            except BaseException:
                self._start_claimed = False
                raise
            return True

    def _append_start(self) -> None:
        """Append the start record and publish that it is on disk."""
        self._start_appending = True
        try:
            self._write_record({
                "record_type": "start",
                "hook_version": HOOK_VERSION,
                "start_dir": self._start_dir,
                "base_ref": self._base_ref,
            })
        finally:
            self._start_appending = False
            self._started = True

    def disable(self) -> None:
        """Stop writing records after a later configuration opt-out.

        The start record may already exist because it is written before the
        authoritative configuration is loaded. A terminal finish record with
        ``decision = "disabled"`` marks the opt-out, so a missing finish keeps
        its documented meaning of an interrupted run. Every later record is
        suppressed, as the opt-out intends, including storage telemetry: an
        opt-out writes its terminal record and nothing else. A start record
        that has not yet been delivered is written first, so the terminal
        record never precedes it.
        """
        if self._disabled or self._delivered:
            return
        self.write_start()
        self._commit_terminal(self._run.finish(decision="disabled"))
        self._disabled = True

    def set_correlation(self, fields: cabc.Mapping[str, object]) -> None:
        """Add correlation fields once the hook input has been read.

        The ``start`` record is written before standard input is read, so a
        stalled or killed read still leaves evidence that the hook started.
        Correlation that only the payload can supply arrives here, and every
        later record carries it. Each value is bounded first, so an outsized
        payload identifier cannot grow every later record past the ownership
        reader's per-line limit.
        """
        bounded = {key: _bounded_value(value) for key, value in fields.items()}
        self._correlation.update(bounded)
        self._write_progress({"event": "correlation", **bounded})

    def _common(self) -> dict[str, object]:
        """Return fields shared by every record."""
        return {
            "schema_version": SCHEMA_VERSION,
            "producer": PRODUCER,
            "run_id": self._run_id,
            "timestamp": self._clock.wall().isoformat(),
            "pid": self._pid,
            **self._correlation,
        }

    def _commit_terminal(self, record: dict[str, object]) -> None:
        """Append the run's one terminal record, or leave a retry pending.

        A signal accepted by another thread is dispatched on this thread at a
        bytecode boundary, which can fall between an append and a later flag
        write. The delivery is therefore claimed *before* the append, so a
        re-entrant ``finish`` cannot open a second terminal record.

        That order has a second consequence, and it is the one this docstring
        exists to state. A handler that runs after the claim finds delivery
        closed, and its signal then terminates the process; if that happens
        before the append, the run has no ``finish`` record at all. The
        alternative order would record two. Zero is the better failure: a
        ``start`` with no ``finish`` is already the log's documented signature
        of an interrupted run, which is exactly what an interrupted commit is,
        whereas two terminal records would make every reader of the log choose
        between them. The window is a handful of bytecodes and, in this
        program, only reachable when another thread accepts a signal while the
        main thread commits.

        Only an exception escaping :meth:`_write_record` releases the claim.
        A sink failure is caught there and reported through the warning
        channel instead, because a partially written record must not license a
        second attempt: two terminal records would follow.
        """
        with self._terminal_commit():
            if self._delivered:
                # A signal delivered the interrupted record while the storage
                # telemetry was being written; the record assembled before it
                # is stale.
                return
            self._delivered = True
            # The claim is not released when the append raises. Once the write
            # has begun its persistence is uncertain, so a re-entrant
            # ``finish`` must not try again: that could append a second
            # terminal record for one run. Only the "already delivered" answer
            # matters to the caller, and it is preserved either way.
            self._write_record(record)

    def _write_record(self, record: dict[str, object]) -> None:
        """Append one record with a single ``O_APPEND`` write.

        The size bound applies after the common fields are merged. A finish
        record that fits on its own can exceed the writer's limit once the
        envelope is added, and the sink would then drop the very record that
        carries the decision. Bounding the complete record keeps the optional
        sections, rather than the decision, as what is lost.

        ``RecordSink`` is a protocol, so an injected sink can raise anything.
        The guard belongs here rather than at each caller: ``finish`` runs in
        ``hook.main``'s ``finally`` block and the progress calls run inside the
        pipeline, and an escaping failure could replace a decision or a block
        payload that was already determined.
        """
        if self._disabled:
            return
        try:
            self._sink.write(_bounded({**self._common(), **record}))
        except Exception:  # ruff:ignore[catch-exception-or-base-exception]  # logging must never change the decision.
            self._on_error("could not record a decision-log entry")

    def _write_progress(self, fields: dict[str, object]) -> None:
        """Write one progress record."""
        self._write_record({"record_type": "progress", **fields})

    def _write_storage(self) -> None:
        """Write storage telemetry as its own record.

        Telemetry is not part of the finish record: the finish record carries
        the decision, and an operator reading storage behaviour should not have
        to know which terminal record happens to include it. The record is
        omitted when nothing attempted storage, so a log with no writer does
        not claim to have measured one.
        """
        if not self._storage.attempts:
            return
        operations = list(self._storage.snapshot().values())
        self._write_progress({"event": "storage", "operations": operations})

    @contextlib.contextmanager
    def stage(self, name: str) -> cabc.Generator[None]:
        """Record a stage's start and duration."""
        started = self._clock.monotonic()
        self._write_progress({"event": "stage_start", "stage": name})
        try:
            yield
        finally:
            duration = _elapsed_ms(started, self._clock.monotonic())
            self._run.stage_finished(name, duration)
            # A signal can deliver the terminal record while this stage is
            # unwinding: the handler writes ``interrupted`` and the resulting
            # exception runs this block. Progress after a terminal record
            # would leave the log ending in a stage event, so the terminal
            # record stays last. The duration is still kept in the run's own
            # stage facts, which the record carries only if it is written.
            if not (self._delivered or self._disabled):
                self._write_progress({
                    "event": "stage_finish",
                    "stage": name,
                    "duration_ms": duration,
                })

    def command_start(self, kind: str, cmd: str, targets: list[str]) -> CommandProgress:
        """Record that a build command is about to start."""
        progress = CommandProgress(
            kind=kind,
            cmd=cmd,
            targets=list(targets),
            started=self._clock.monotonic(),
        )
        self._write_progress({
            "event": "command_start",
            "command": {
                "kind": progress.kind,
                "cmd": progress.cmd,
                "targets": progress.targets,
            },
        })
        return progress

    def command_finish(
        self,
        progress: CommandProgress,
        exit_code: int,
        detail: cabc.Mapping[str, object] | None = None,
    ) -> None:
        """Record a build command's exit code and duration."""
        command: dict[str, object] = {
            "kind": progress.kind,
            "cmd": progress.cmd,
            "targets": progress.targets,
            "exit_code": int(exit_code),
            "duration_ms": _elapsed_ms(progress.started, self._clock.monotonic()),
        }
        if detail is not None:
            command.update(detail)
        self._run.add_command(command)
        self._write_progress({"event": "command_finish", "command": command})

    def record_gate(
        self,
        gate: str,
        outcome: str,
        reason: str | None = None,
        error: str | None = None,
    ) -> None:
        """Record a gate outcome, its short reason, and any Git failure."""
        self._run.gate(gate, outcome, reason, error)

    def set_repository(self, **fields: object) -> None:
        """Record repository facts collected during preparation."""
        self._run.set_repository(fields)

    def set_quality(self, **fields: object) -> None:
        """Record quality-gate selection facts."""
        self._run.set_quality(fields)

    def mark_block(self, reason: str | None) -> None:
        """Mark the invocation as having emitted a block decision."""
        self._run.block(reason)

    def record_telemetry(self, event: str, fields: cabc.Mapping[str, object]) -> None:
        """Record bounded operator telemetry about one gate decision.

        The values are the bounded fields the orchestrator already chose, so
        the record stays within the documented schema: no command output,
        path, or environment value reaches it.
        """
        self._write_progress({"event": event, **fields})

    def finish(
        self,
        *,
        decision: str | None = None,
        exit_code: int = 0,
        error: str | None = None,
        signal_name: str | None = None,
    ) -> None:
        """Write storage telemetry and the finish record once.

        A terminal record is delivered at most once. The record itself is
        assembled first, then delivered. A signal that arrives before the
        delivery begins re-enters here and writes an ``interrupted`` record,
        which then makes this call return. A signal dispatched from another
        thread while the delivery is already under way cannot open a second
        terminal record, because the delivery claims the run before it
        appends: a signal mask stops kernel delivery only to the thread that
        takes it, so the claim, not the mask, is what makes the record unique.

        :meth:`_commit_terminal` documents the price of claiming first. A
        signal that lands between the claim and the append can leave the run
        with no finish record, which a reader already treats as an interrupted
        run; recording two would be the worse outcome.
        """
        if self._delivered or self._disabled:
            return
        # A terminal record never precedes its start. Delivering the start
        # here covers an interruption that arrives after the signal guard is
        # installed but before the composition root has written the start. A
        # ``False`` answer means this call is that interruption and the start
        # is still being appended by the frame it interrupted; writing the
        # finish now would invert the order, so it waits for the next attempt,
        # which the terminating handler does not make.
        if not self.write_start():
            return
        record = self._run.finish(
            decision=decision,
            exit_code=exit_code,
            error=error,
            signal_name=signal_name,
        )
        self._write_storage()
        self._commit_terminal(record)

    def record_signal(self, signum: int) -> None:
        """Record an interrupted run before the signal is re-raised.

        The signal table is the injected ``signal_name`` collaborator, so this
        unit never imports the signal module. Only the name and the conventional
        ``128 + signum`` status are recorded; no signal state is changed here.
        """
        self.finish(
            decision="interrupted",
            exit_code=128 + signum,
            signal_name=self._signal_name(signum),
        )


def make_decision_log(  # ruff:ignore[too-many-parameters]  # each collaborator is a distinct substitution seam.
    settings: DecisionLogSettings,
    context: InvocationContext,
    *,
    sink: RecordSink,
    clock: Clock,
    run_id_factory: cabc.Callable[[], str],
    pid: int,
    signal_name: cabc.Callable[[int], str],
    terminal_commit: cabc.Callable[[], contextlib.AbstractContextManager[None]],
    storage: StorageStats | None = None,
    started: float | None = None,
    on_error: cabc.Callable[[str], None],
) -> DecisionLog | None:
    """Create a decision log unless logging is disabled.

    The sink is supplied by the caller rather than built here. The composition
    root is the only place that knows where a record is stored and which Git
    queries its policy asks, so this factory takes that adapter as an argument
    and returns ``None`` without touching it when logging is switched off.

    The clock, run-identifier source, process identifier, signal-name mapping
    and terminal-commit mask are required for the same reason: each is a
    process-facing choice the composition root makes, so no decision-log unit
    carries a process-backed default of its own. ``on_error`` follows the same
    rule and names the run's warning channel once.
    """
    if not settings.enabled:
        return None
    return DecisionLog(
        context,
        sink=sink,
        clock=clock,
        run_id_factory=run_id_factory,
        pid=pid,
        signal_name=signal_name,
        terminal_commit=terminal_commit,
        storage=storage,
        started=started,
        on_error=on_error,
    )
