"""Composition of one hook invocation's decision-log lifecycle.

The CLI entry point owns argument and configuration handling. This module owns
everything the durable log needs around that work:

- the log is created before standard input is read, so a stalled read still
  leaves a start record;
- the signal guard is installed for the whole run and stays installed while the
  terminal record is written;
- correlation from the hook payload is attached once it is known;
- exactly one terminal record is written, carrying the exit code on the
  ordinary path or the exception this invocation raised.

The exception is passed explicitly by the guard's ``__exit__``, so a caller
that invokes the hook inside its own ``except`` block does not make a handled
error look like this invocation's failure.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import typing as typ
import uuid
from pathlib import Path

from post_turn_quality_stop_hook.config import Config, ConfigError
from post_turn_quality_stop_hook.decision_log import (
    DecisionLog,
    InvocationContext,
    StorageStats,
    make_decision_log,
    settings_from_env,
)
from post_turn_quality_stop_hook.decision_log.adapters import (
    SignalGuard,
    default_jsonl_sink_for,
    signal_name,
    terminal_commit,
)
from post_turn_quality_stop_hook.decision_log.clock import SystemClock
from post_turn_quality_stop_hook.diagnostics import warn

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.decision_log.clock import Clock


@dataclasses.dataclass(slots=True, frozen=True)
class ProcessSnapshot:
    """The process environment, home and working directory, read once.

    Settings resolution happens twice: once before the configuration is known
    and once after it is authoritative. Both reads must describe the same
    process, so the composition edge snapshots ``os.environ``, ``Path.home()``
    and ``Path.cwd()`` once and passes this value to both calls. The start
    directory is resolved from this snapshot rather than from process globals,
    so the payload-free fallback cannot observe a directory the snapshot does
    not describe.

    Attributes
    ----------
    environ
        Process environment captured at the start of the invocation.
    home
        Home directory the environment describes. An unresolvable home is
        left relative, which the write policy refuses as a log location.
    cwd
        Process working directory, or ``None`` when it cannot be read. A
        removed working directory leaves the start-directory fallback empty
        rather than aborting a payload-free run.

    """

    environ: cabc.Mapping[str, str]
    home: Path
    cwd: Path | None

    @classmethod
    def read(cls) -> ProcessSnapshot:
        """Read the process environment, home and working directory once.

        A home directory that cannot be resolved leaves the snapshot's home
        relative, which the write policy refuses as a log location. Logging
        then stays inert rather than changing the hook decision, matching the
        guarantee that a logging failure never affects the run. An unreadable
        working directory is recorded as ``None`` for the same reason.
        """
        try:
            home = Path.home()
        except OSError, RuntimeError:
            home = Path()
        try:
            cwd = Path.cwd()
        except OSError, RuntimeError:
            cwd = None
        return cls(environ=dict(os.environ), home=home, cwd=cwd)


#: Hook-input fields copied into every record of the run.
_CORRELATION_FIELDS = (
    "session_id",
    "transcript_path",
    "hook_event_name",
    "stop_hook_active",
)


def start_decision_log(
    context: InvocationContext,
    started: float,
    *,
    process: ProcessSnapshot,
    clock: Clock | None = None,
) -> DecisionLog | None:
    """Create the decision log used by the rest of the invocation.

    The log is created before standard input, repository discovery, and the
    configuration load, so a stall or a timeout in any of them leaves a start
    record and an installed signal handler. Only environment settings are
    known this early; the configuration's opt-out and retention window are
    applied once it has been read.

    This is the composition root, so it is also where the run's sink is built:
    :func:`default_jsonl_sink_for` binds the real Git queries that keep the log
    out of the decision. A tracked daily file is never touched, and a location
    the uncommitted-changes gate could report is refused, so enabling the log
    cannot change what that gate answers. ``process`` is the only environment,
    home and working-directory source this root reads or passes on, so a value
    the process changes mid-run cannot split one invocation's settings.

    The measured sink and the log share one :class:`StorageStats` collector, so
    the finish record's ``storage`` progress describes the appends and prunes
    the storage unit actually attempted. The process-backed collaborators the
    domain refuses to default are bound here: the system clock, a UUID run
    identifier, the process id, the platform signal-name table, and the signal
    mask around a terminal commit.

    ``clock`` is the time source the caller already read its start timestamp
    from. The log measures its finish against the same clock, so a supplied
    clock reports the real elapsed time instead of subtracting a call it never
    made from a system-clock reading. ``None`` supplies the process clock,
    which is what a caller with no injected time source gets.
    """
    try:
        # The process environment and home are supplied here rather than read
        # inside the resolver, so settings resolution has no hidden global
        # dependency and a test can supply both without patching the process.
        log_settings = settings_from_env(environ=process.environ, home=process.home)
        storage = StorageStats()
        # The start record is not written here: the run installs its signal
        # guard first, and only then calls ``write_start``.
        return make_decision_log(
            log_settings,
            context,
            sink=default_jsonl_sink_for(
                log_settings,
                on_error=warn,
                stats=storage,
                environ=process.environ,
            ),
            clock=clock or SystemClock(),
            run_id_factory=lambda: uuid.uuid4().hex,
            pid=os.getpid(),
            signal_name=signal_name,
            terminal_commit=terminal_commit,
            storage=storage,
            started=started,
            on_error=warn,
        )
    except Exception:  # ruff:ignore[catch-exception-or-base-exception]  # logging must never change the decision.
        warn("could not create the decision log")
        return None


def apply_config_settings(
    decision_log: DecisionLog | None,
    config: Config | ConfigError | str,
    *,
    process: ProcessSnapshot,
) -> None:
    """Apply the log settings only the authoritative configuration supplies.

    The log is created before this read using environment settings alone, so
    the configured retention window and opt-out are resolved here. Pruning now
    keeps a repository's larger window from deleting files that the startup
    default would not have kept.

    Two outcomes skip retention entirely. A failed configuration load has no
    authoritative window or opt-out. A non-repository invocation has no
    configuration file at all, so the user's XDG settings were never read.
    Pruning either with the startup default could delete a valid daily file the
    intended configuration asked the hook to keep, so both leave retention
    alone. The hook still records the block or the quiet stop, and the
    environment settings the log was created with remain in force.
    """
    if decision_log is None:
        return
    if not isinstance(config, Config):
        # A block is recorded by the caller; a non-repository stop writes
        # nothing. Either way nothing here may prune.
        return
    log_settings = settings_from_env(
        config,
        environ=process.environ,
        home=process.home,
    )
    if log_settings.enabled:
        decision_log.retention.apply(log_settings.retention_days)
    else:
        # The configuration opted out after the start record was written.
        # Suppress every later record.
        decision_log.disable()


class DecisionLogRun:
    """Own one invocation's decision log and signal guard.

    A caller enters the run once, uses :meth:`stage` and
    :meth:`set_correlation` while working, and calls :meth:`finish` with the
    exit code on the ordinary path. An exception that propagates out of the
    ``with`` body is recorded here and re-raised: the exception object comes
    from the context manager, not from ``sys.exc_info``, so an outer handled
    exception cannot be mistaken for this invocation's failure.
    """

    def __init__(
        self, decision_log: DecisionLog | None, *, process: ProcessSnapshot
    ) -> None:
        """Store the log the run finalises and its process snapshot."""
        self._log = decision_log
        self._process = process
        self._guard: SignalGuard | None = None
        self._exit_code = 0
        self._finished = False

    @property
    def recorder(self) -> DecisionLog | None:
        """The log a caller passes to the pipeline's invocation seam.

        A configuration opt-out writes its terminal record and suppresses
        every later one, so an opted-out run exposes no recorder. The pipeline
        then selects a ``NullObserver`` and skips the repository queries whose
        results could never be written. The log itself is retained privately
        for the lifecycle's own cleanup.
        """
        if self._log is None or self._log.disabled:
            return None
        return self._log

    def __enter__(self) -> DecisionLogRun:
        """Install the signal guard, then deliver the start record.

        The guard is installed before the start record becomes visible, so a
        signal arriving immediately after startup is handled with the log
        already able to write its terminal record. :meth:`DecisionLog.finish`
        delivers an undelivered start first, so an interruption in this
        interval cannot produce a finish before its start. An interruption
        during installation or start delivery restores the guard before it
        propagates: Python skips ``__exit__`` when ``__enter__`` raises, and a
        caller that catches the interruption must not inherit this run's signal
        dispositions.
        """
        if self._log is not None:
            guard = SignalGuard(self._log.record_signal)
            self._guard = guard
            try:
                # Installation is inside the cleanup boundary: an interruption
                # between installing one handler and the next raises out of
                # ``guard.__enter__`` before the guard is fully installed, and
                # the caller must still get its own dispositions back.
                guard.__enter__()
                self._log.write_start()
            except BaseException:
                # Python does not call ``__exit__`` when ``__enter__`` raises,
                # so an interruption while the guard is installed or the start
                # record is delivered would leave the caller's signal
                # dispositions replaced. Restore them here and let the
                # interruption reach the caller unchanged.
                guard.__exit__(None, None, None)
                self._guard = None
                raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Write the terminal record before restoring the signal handlers."""
        try:
            self._finish(exc)
        finally:
            if self._guard is not None:
                self._guard.__exit__(exc_type, exc, traceback)

    def _finish(self, exc: BaseException | None) -> None:
        """Write the run's single terminal record."""
        if self._log is None or self._finished:
            return
        self._finished = True
        if exc is not None:
            # A message can carry a path, an environment value, or command
            # output, so the log records only the class name.
            self._log.finish(
                decision="error",
                exit_code=1,
                error=type(exc).__name__,
            )
            return
        self._log.finish(exit_code=self._exit_code)

    def stage(self, name: str) -> contextlib.AbstractContextManager[None]:
        """Return a stage recorder, or a no-op when logging is disabled."""
        if self._log is None:
            return contextlib.nullcontext()
        return self._log.stage(name)

    def set_correlation(self, hook_input: cabc.Mapping[str, object]) -> None:
        """Attach the correlation fields the parsed payload supplied."""
        if self._log is not None:
            self._log.set_correlation({
                field: hook_input.get(field) for field in _CORRELATION_FIELDS
            })

    def apply_config(self, config: Config | ConfigError | str) -> None:
        """Apply the configured log opt-out or retention window.

        A value that is not a :class:`Config` means configuration was not
        loaded, so retention is skipped rather than applied from the startup
        default.
        """
        apply_config_settings(self._log, config, process=self._process)

    def mark_block(self, reason: str) -> None:
        """Record that the invocation emitted a block decision."""
        if self._log is not None:
            self._log.mark_block(reason)

    def finish(self, exit_code: int) -> None:
        """Record the exit code the ordinary path is about to return."""
        self._exit_code = exit_code


@contextlib.contextmanager
def decision_log_run(  # ruff:ignore[too-many-parameters]  # each collaborator the caller may bind is a separate seam.
    *,
    start_dir: Path,
    base_ref: str,
    started: float,
    process: ProcessSnapshot | None = None,
    clock: Clock | None = None,
) -> typ.Generator[DecisionLogRun]:
    """Yield the decision-log lifecycle for one invocation.

    ``process`` is the environment, home and working-directory snapshot the
    caller already read. Supplying it lets ``main`` read the process exactly
    once and share it with the rest of the invocation; omitting it reads a
    fresh snapshot, so a direct caller needs no composition. ``clock`` is the
    same time source ``started`` was read from, so the run's duration is
    measured on one clock.
    """
    snapshot = process or ProcessSnapshot.read()
    log = start_decision_log(
        InvocationContext(correlation={}, start_dir=start_dir, base_ref=base_ref),
        started,
        process=snapshot,
        clock=clock,
    )
    with DecisionLogRun(log, process=snapshot) as run:
        yield run
