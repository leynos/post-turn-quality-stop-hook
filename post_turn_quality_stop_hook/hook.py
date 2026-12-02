#!/usr/bin/env python3
"""Claude Code Stop-hook quality gate — CLI entry point.

Reads JSON hook input from stdin, resolves the working directory,
parses environment variables, and delegates to the full quality-gate
pipeline in `post_turn_quality_stop_hook.pipeline`.

Behaviour knobs (env vars):
- ``POST_TURN_ALWAYS_FETCH`` — always fetch ``origin/main``.
- ``POST_TURN_BASE_REF`` — override the base ref for diffing.
- ``POST_TURN_MAX_OUTPUT_CHARS`` — truncate per-command output.
- ``POST_TURN_COMPUSH`` — block if local work is unpublished.
- ``POST_TURN_BUILD_DRIVER`` — select the build driver: ``auto``
  (default), ``netsuke``, or ``make``. When ``netsuke`` is selected
  the hook invokes Netsuke build steps instead of Makefile targets.
- ``POST_TURN_LOG`` — enable or disable the durable decision log.
- ``POST_TURN_LOG_RETENTION_DAYS`` — days of daily log files to keep.

Examples
--------
Run the hook manually with a default environment:

    POST_TURN_ALWAYS_FETCH=1 post-turn-quality-stop-hook < /dev/null

"""

from __future__ import annotations

import dataclasses
import functools
import json
import sys
import typing as typ
from pathlib import Path

import cyclopts
from cyclopts.exceptions import CycloptsError

from post_turn_quality_stop_hook.branch_state_git import GitBranchState
from post_turn_quality_stop_hook.branch_state_port import (
    BranchGatePorts,
    TargetAvailability,
)
from post_turn_quality_stop_hook.config import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MIN_FREE_MB,
    Config,
    ConfigError,
    load_config,
)
from post_turn_quality_stop_hook.decision_log.clock import SystemClock
from post_turn_quality_stop_hook.diagnostics import warn
from post_turn_quality_stop_hook.disk_probe import resolve_temp_dirs
from post_turn_quality_stop_hook.driver import BuildDriver, get_build_targets
from post_turn_quality_stop_hook.fetch_observation import ObserverFetchObserver
from post_turn_quality_stop_hook.git import repo_root
from post_turn_quality_stop_hook.github import lookup_pr
from post_turn_quality_stop_hook.hook_composition import (
    DecisionLogRun,
    ProcessSnapshot,
    decision_log_run,
)
from post_turn_quality_stop_hook.output import (
    emit_blocking_decision,
    emit_system_message,
)
from post_turn_quality_stop_hook.pipeline import run_stop_checks
from post_turn_quality_stop_hook.preparation_git import GitRepositoryPreparation
from post_turn_quality_stop_hook.recording import InvocationLog
from post_turn_quality_stop_hook.repository_facts_git import GitRepositoryFactsSource
from post_turn_quality_stop_hook.repository_git import GitRepositoryOperations
from post_turn_quality_stop_hook.state import BlockingDecision, StopCheckOptions
from post_turn_quality_stop_hook.upstream import GitUpstreamHeadSource

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.decision_log.clock import Clock
    from post_turn_quality_stop_hook.git_facts import GitFacts
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.pull_request import PullRequestSummary
    from post_turn_quality_stop_hook.upstream_port import UpstreamHeadSource


import logging

from post_turn_quality_stop_hook.failure_breaker import (
    CheckOutcome,
    CheckResult,
    ShortCircuit,
    run_with_failure_limit,
)
from post_turn_quality_stop_hook.hook_output import (
    capture_check_result,
    short_circuit_message,
)
from post_turn_quality_stop_hook.streak_store import (
    FileStreakStore,
    directory_streak_id,
    state_root,
)

# !/usr/bin/env python3
"""Claude Code Stop-hook quality gate — CLI entry point.
parses environment variables, and delegates to the full quality-gate
pipeline in `post_turn_quality_stop_hook.pipeline`.
Behaviour knobs (env vars):
- ``POST_TURN_ALWAYS_FETCH`` — always fetch ``origin/main``.
- ``POST_TURN_BASE_REF`` — override the base ref for diffing.
- ``POST_TURN_MAX_OUTPUT_CHARS`` — truncate per-command output.
- ``POST_TURN_COMPUSH`` — block if local work is unpublished.
- ``POST_TURN_BUILD_DRIVER`` — select the build driver: ``auto``
  (default), ``netsuke``, or ``make``. When ``netsuke`` is selected
  the hook invokes Netsuke build steps instead of Makefile targets.
- ``POST_TURN_LOG`` — enable or disable the durable decision log.
- ``POST_TURN_LOG_RETENTION_DAYS`` — days of daily log files to keep.
Examples
--------
Run the hook manually with a default environment:
    POST_TURN_ALWAYS_FETCH=1 post-turn-quality-stop-hook < /dev/null
"""
if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.decision_log.clock import Clock
    from post_turn_quality_stop_hook.git_facts import GitFacts
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.pull_request import PullRequestSummary
    from post_turn_quality_stop_hook.upstream_port import UpstreamHeadSource

# The breaker's own warning names an operation and an error type, never a path
# or a message, so the logger is the right channel for it.
logger = logging.getLogger(__name__)


class HookInput(typ.TypedDict, total=False):
    """Typed hook input from Claude Code's stdin JSON."""

    cwd: str
    project_dir: str
    session_id: str
    transcript_path: str
    hook_event_name: str
    stop_hook_active: bool


@dataclasses.dataclass(slots=True, frozen=True)
class CliOptions:
    """Command-line options for the stop hook."""

    config: Path | None = None


TRUTHY_VALUES = {"1", "true", "yes"}


def parse_bool_env(value: str) -> bool:
    """Parse a boolean environment value.

    Parameters
    ----------
    value
        Raw environment value.

    Returns
    -------
    bool
        True when the value is a recognized truthy token.

    """
    return value.strip().lower() in TRUTHY_VALUES


def _parse_non_negative_int(value: str, default: int) -> int:
    """Parse a non-negative integer, falling back to ``default``."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):  # fmt: skip
        return default
    if parsed < 0:
        return default
    return parsed


def parse_max_output(value: str, default: int = 12000) -> int:
    """Parse the max output character limit.

    Parameters
    ----------
    value
        Raw environment value.
    default
        Fallback value when parsing fails.

    Returns
    -------
    int
        Maximum number of output characters to capture.

    """
    return _parse_non_negative_int(value, default)


def parse_min_free_mb(value: str, default: int = DEFAULT_MIN_FREE_MB) -> int:
    """Parse the free-space floor in mebibytes.

    Parameters
    ----------
    value
        Raw environment value.
    default
        Fallback value when parsing fails.

    Returns
    -------
    int
        Free-space floor. Zero is valid and disables the probe.

    """
    return _parse_non_negative_int(value, default)


def parse_env(
    config: Config | None = None,
    *,
    environ: cabc.Mapping[str, str],
) -> tuple[str, StopCheckOptions]:
    """Read stop-hook configuration from an environment mapping.

    Parameters
    ----------
    config
        Merged configuration file values, or defaults when omitted.
    environ
        Environment mapping to read. The caller supplies the snapshot the
        composition edge read, so configuration never depends on a process
        global a test would have to patch. Temporary-directory candidates are
        read from this mapping too: the snapshot never falls back to process
        state, so it returns no candidate when it names none.

    Returns
    -------
    tuple[str, StopCheckOptions]
        Base ref string and runtime options.

    """
    min_free_mb = parse_min_free_mb(
        environ.get("POST_TURN_MIN_FREE_MB", str(DEFAULT_MIN_FREE_MB))
    )
    # Preserve the value byte for byte: a trailing space is a legal directory
    # character and the directory list keeps it too.
    tmpdir_value = environ.get("TMPDIR", "")
    return environ.get("POST_TURN_BASE_REF", "origin/main"), StopCheckOptions(
        always_fetch=parse_bool_env(environ.get("POST_TURN_ALWAYS_FETCH", "")),
        max_out=parse_max_output(
            environ.get("POST_TURN_MAX_OUTPUT_CHARS", "12000"),
        ),
        config=config or Config(),
        build_driver=environ.get("POST_TURN_BUILD_DRIVER", "auto"),
        netsuke_bin=environ.get("POST_TURN_NETSUKE_BIN", "netsuke"),
        make_bin=environ.get("POST_TURN_MAKE_BIN", "make"),
        min_free_mb=min_free_mb,
        # A zero floor disables the probe, so resolving temporary directories
        # (and probing one for writability) would be wasted work on the entry
        # path.
        temp_dirs=resolve_temp_dirs(environ) if min_free_mb > 0 else (),
        build_temp_dir=Path(tmpdir_value) if tmpdir_value.strip() else None,
        # Driver probes, target enumeration, and build commands all run with
        # this snapshot, so a ``PATH`` the process changes mid-run cannot
        # split what the executable probe found from what a command launches.
        environ=environ,
    )


def parse_hook_input() -> HookInput:
    """Parse JSON hook input from stdin.

    Returns
    -------
    HookInput
        Typed hook input (empty if missing or invalid).

    """
    try:
        hook_input = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):  # fmt: skip
        return HookInput()
    if isinstance(hook_input, dict):
        result: HookInput = {}
        for key in ("cwd", "project_dir", "session_id", "transcript_path"):
            value = hook_input.get(key)
            if isinstance(value, str):
                result[key] = value
        event_name = hook_input.get("hook_event_name")
        if isinstance(event_name, str):
            result["hook_event_name"] = event_name
        stop_hook_active = hook_input.get("stop_hook_active")
        if isinstance(stop_hook_active, bool):
            result["stop_hook_active"] = stop_hook_active
        return result
    return HookInput()


def parse_cli_args(argv: list[str] | None = None) -> CliOptions | ConfigError:
    """Parse command-line options.

    Parameters
    ----------
    argv
        Optional argument vector without the executable name.

    Returns
    -------
    CliOptions | ConfigError
        Parsed command-line options, or an error suitable for hook output.

    """

    def command(*, config: Path | None = None) -> CliOptions:
        """Return the CliOptions carrying the parsed --config path."""
        return CliOptions(config=config)

    app = cyclopts.App(default_command=command)
    try:
        command_func, bound, _ignored = app.parse_args(
            sys.argv[1:] if argv is None else argv,
            exit_on_error=False,
            print_error=False,
        )
    except CycloptsError as exc:
        return ConfigError(f"Invalid command line: {exc}")

    # typ.cast's first argument is inert at runtime, and bound.args is always
    # empty for the keyword-only default command (equivalent mutants).
    return typ.cast(
        "CliOptions",  # pragma: no mutate
        command_func(*bound.args, **bound.kwargs),  # pragma: no mutate
    )


def resolve_start_cwd(hook_input: HookInput, fallback: Path) -> Path:
    """Resolve the start working directory from hook-input.

    The payload's ``cwd`` and ``project_dir`` are read first. When neither is
    present the caller's ``fallback`` is used, which the composition edge
    supplies from the process snapshot it already read. This function
    therefore never consults ``os.environ`` or ``Path.cwd`` itself, so a
    caller can decide both without patching process globals.

    Parameters
    ----------
    hook_input
        Parsed hook input from stdin.
    fallback
        Directory to use when the payload names none. The composition edge
        builds it from ``CLAUDE_PROJECT_DIR`` and the working directory.

    Returns
    -------
    Path
        Absolute path to the working directory.

    """
    cwd = hook_input.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd).resolve()
    project_dir = hook_input.get("project_dir")
    if isinstance(project_dir, str) and project_dir.strip():
        return Path(project_dir).resolve()
    return fallback


def _configured_start_dir(
    environ: typ.Mapping[str, str], *, cwd: Path | None
) -> Path | None:
    """Resolve ``CLAUDE_PROJECT_DIR`` against the snapshot's working directory.

    A relative value is anchored to the working directory the snapshot
    captured, never to the live one. ``Path.resolve`` would consult the live
    working directory, so an embedding process that changes directory while
    the hook waits for its payload could otherwise resolve the same configured
    string to two different directories.
    """
    configured = environ.get("CLAUDE_PROJECT_DIR")
    if not configured:
        return None
    value = Path(configured)
    try:
        if not value.is_absolute() and cwd is not None:
            value = cwd / value
        return value.resolve()
    except OSError:
        return None


def _fallback_start_dir(process: ProcessSnapshot) -> Path:
    """Return the payload-free start directory, or the empty path.

    ``CLAUDE_PROJECT_DIR`` from the snapshot is consulted first, and the
    snapshot's working directory is used only when it is absent: a configured
    project directory is authoritative, so a removed working directory must
    not prevent the hook from using it. An unreadable working directory is
    answered with ``Path()``, because the result is only used when the payload
    names neither ``cwd`` nor ``project_dir``.

    The result is resolved here, from the snapshot alone, so the caller can
    resolve it once and use that one directory for the start record, the
    configuration load, and the pipeline.
    """
    configured = _configured_start_dir(process.environ, cwd=process.cwd)
    if configured is not None:
        return configured
    return process.cwd or Path()


def main(  # ruff:ignore[too-many-locals]  # the snapshot, the clock, the resolved fallback and the breaker's collaborators are distinct inputs.
    *, clock: Clock | None = None
) -> int:
    """Run the stop-hook checks for one Claude Code invocation.

    The hook payload is read from standard input, the process environment,
    home and working directory are snapshotted once, and the configured
    pipeline runs from the resolved start directory. The only injectable input
    is the time source; everything else comes from those inputs.

    Every decision after the working directory is known — including a
    configuration error — passes through the consecutive-failure breaker, so a
    block the agent cannot clear does not trap it in an endless loop. A short
    circuit is still one invocation: it is allowed, recorded, and exits zero.

    Parameters
    ----------
    clock
        Time source used to stamp the run's start time. The process clock is
        supplied when omitted; a test passes one to pin the reading.

    Returns
    -------
    int
        Exit code for the hook.

    """
    # Start the clock before any input or configuration work so the finish
    # record's total duration covers startup. The selected clock is passed on
    # to the log as well, so the run's elapsed time is measured on the same
    # time source the start timestamp was read from.
    selected_clock = clock or SystemClock()
    started = selected_clock.monotonic()
    # Read the process environment and home exactly once. Every later step --
    # the log's location, the base ref, the hook options and the breaker's
    # store -- reads this snapshot, so a value the process changes mid-run
    # cannot split a single invocation's settings in two.
    process = ProcessSnapshot.read()
    # Resolve the payload-free fallback once, before any input is read. The
    # log's context, the CLI-error path and the pipeline all use this one
    # directory, so an embedding process that changes directory while the hook
    # waits cannot split the recorded start directory from the directory the
    # run used.
    fallback_start_dir = _fallback_start_dir(process)
    cli_options = parse_cli_args()
    if isinstance(cli_options, ConfigError):
        # An invalid command line is answered before standard input is read,
        # before repository discovery, and before the configuration load. The
        # payload is printed before the decision-log run opens, because opening
        # it may ask Git whether the daily file is tracked or ignored; the
        # response therefore never waits on those queries.
        return _early_cli_block(cli_options, started, process, clock=selected_clock)

    # The log lifecycle owns creation, the signal guard, correlation and the
    # single terminal record. It is entered before standard input is read, so a
    # stalled or killed read still leaves a start record, and an exception that
    # propagates out of the body is recorded from the context manager rather
    # than from whatever exception an outer caller happens to be handling.
    with decision_log_run(
        start_dir=fallback_start_dir,
        base_ref=_base_ref_from_env(process.environ),
        started=started,
        process=process,
        clock=selected_clock,
    ) as run:
        with run.stage("input"):
            hook_input = parse_hook_input()
        # The fallback is the directory resolved once before standard input
        # was read. Reusing it keeps ``resolve_start_cwd`` a pure function of
        # its inputs and keeps the payload-free directory the run started in.
        start_cwd = resolve_start_cwd(hook_input, fallback_start_dir)
        run.set_correlation(hook_input)

        # Configuration loading discovers the repository and then reads the
        # file, so it can block on either. Recording the stage before it starts
        # keeps a durable log able to name the work an interruption cut short.
        with run.stage("configuration"):
            config = load_runtime_config(
                start_cwd,
                override=cli_options.config,
                environ=process.environ,
                home=process.home,
            )
        run.apply_config(config)

        checks = functools.partial(_run_checks, run, start_cwd, config, process=process)
        limit = (
            config.max_consecutive_failures
            if isinstance(config, Config)
            else DEFAULT_MAX_CONSECUTIVE_FAILURES
        )
        store = _breaker_store(process, start_cwd, limit)
        exit_code = _limited_exit_code(start_cwd, limit, checks, store)
        run.finish(exit_code)
    return exit_code


def _limited_exit_code(
    start_cwd: Path,
    limit: int,
    checks: cabc.Callable[[], int],
    store: FileStreakStore | None,
) -> int:
    """Run the checks under the consecutive-failure breaker, if it is usable.

    A store that could not be opened disables the breaker for this stop rather
    than preventing the checks from running. A short circuit is reported to the
    operator and allowed, because the alternative is an agent trapped in a loop
    it has already failed to clear.
    """
    if store is None:
        return checks()
    result = run_with_failure_limit(
        directory_streak_id(start_cwd),
        limit,
        functools.partial(capture_check_result, checks),
        store,
    )
    if isinstance(result, ShortCircuit):
        emit_system_message(short_circuit_message(result.previous))
        return 0
    return result.exit_code


def _run_checks(
    run: DecisionLogRun,
    start_cwd: Path,
    config: Config | ConfigError | str,
    *,
    process: ProcessSnapshot,
) -> int:
    """Block on an unusable configuration, or run the stop checks.

    The configuration error is one of the outcomes the breaker counts, so it is
    handled here rather than before the checks are wrapped.
    """
    if isinstance(config, ConfigError):
        run.mark_block("invalid command line or configuration")
        emit_blocking_decision(BlockingDecision(reason=str(config)))
        return 0
    # A non-repository run carries the not-loaded marker rather than a Config;
    # the pipeline uses the documented defaults in that case.
    loaded_config = config if isinstance(config, Config) else Config()
    base_ref, options = parse_env(
        config if isinstance(config, Config) else None,
        environ=process.environ,
    )
    options = dataclasses.replace(options, environment_home=process.home)
    return run_stop_checks(
        start_cwd,
        base_ref,
        options,
        _upstream_source_factory(loaded_config),
        branch_gate_ports_for=_branch_gate_ports_factory(
            loaded_config, process=process
        ),
        preparation_for=GitRepositoryPreparation,
        repository_facts_source=GitRepositoryFactsSource(),
        repository_operations_for=GitRepositoryOperations,
        invocation=InvocationLog(recorder=run.recorder),
        warn=warn,
    )


def _branch_gate_ports_factory(
    config: Config, *, process: ProcessSnapshot
) -> cabc.Callable[[Path], BranchGatePorts]:
    """Bind the branch gates' adapters for the repository preparation resolved.

    This is the composition edge: the timeout and the Make driver are read from
    the authoritative configuration here, and the branch-state adapter binds
    the resolved root, so the gate module receives prepared callables and
    imports no adapter.
    """

    def lookup(remote_url: str, branch: str) -> PullRequestSummary | None:
        """Look up the branch's open pull request with the configured timeout."""
        return lookup_pr(remote_url, branch, timeout=config.github_timeout_seconds)

    def enumerate_targets(repo: Path, driver: BuildDriver) -> TargetAvailability:
        """Read the declared targets the rebase hint decides from.

        The invocation snapshot is bound here, so the enumeration and the
        executable probe that selected the driver search the same ``PATH``.
        """
        return get_build_targets(
            repo, driver, environ=process.environ, home=process.home
        ).available

    def ports_for(repo: Path) -> BranchGatePorts:
        """Return the gate ports bound to ``repo``."""
        return BranchGatePorts(
            branch_state=GitBranchState(repo),
            lookup_pull_request=lookup,
            enumerate_build_targets=enumerate_targets,
        )

    return ports_for


def _early_cli_block(  # ruff:ignore[too-many-arguments]  # the error, the clock reading, the snapshot, the payload and the fallback are distinct inputs.
    error: ConfigError,
    started: float,
    process: ProcessSnapshot,
    *,
    hook_input: HookInput | None = None,
    fallback_start_dir: Path | None = None,
    clock: Clock | None = None,
) -> int:
    """Emit an invalid-argument block, counting it toward the breaker.

    The payload is printed and flushed before the decision-log run opens.
    Opening that run can ask Git whether the daily file is tracked or ignored
    when the state directory lies inside a worktree, so printing first keeps
    the invalid-argument response from waiting on any Git query. The run is
    still opened afterwards so the block is recorded like any other decision;
    nothing the record writes can change the payload or the exit code.

    An invalid command line is one of the outcomes the breaker counts, so a
    repeated one is answered with the short-circuit message instead of
    re-blocking forever.
    """
    start_cwd = resolve_start_cwd(
        hook_input if hook_input is not None else HookInput(),
        fallback_start_dir
        if fallback_start_dir is not None
        else _fallback_start_dir(process),
    )
    limit = DEFAULT_MAX_CONSECUTIVE_FAILURES
    store = _breaker_store(process, start_cwd, limit)
    # The breaker decides before anything is printed, because a tripped streak
    # replaces the block with one short-circuit message. The check it counts is
    # this invalid command line itself: the block outcome is already known, and
    # the record of it is written below.
    result = (
        run_with_failure_limit(
            directory_streak_id(start_cwd),
            limit,
            lambda: CheckResult(exit_code=0, outcome=CheckOutcome.BLOCKED),
            store,
        )
        if store is not None
        else None
    )
    short_circuited = isinstance(result, ShortCircuit)
    if short_circuited:
        emit_system_message(short_circuit_message(result.previous))
    else:
        # Printing before the log run opens keeps the response from waiting on
        # the log's Git queries.
        emit_blocking_decision(
            BlockingDecision(reason=str(error)),
            flush=True,
        )
    with decision_log_run(
        start_dir=start_cwd,
        base_ref=_base_ref_from_env(process.environ),
        started=started,
        process=process,
        clock=clock,
    ) as run:
        if hook_input:
            run.set_correlation(hook_input)
        if not short_circuited:
            _record_early_block(run)
        run.finish(0)
    return 0


def _absolute_state_home(environ: cabc.Mapping[str, str]) -> bool:
    """Whether ``XDG_STATE_HOME`` names an absolute directory."""
    configured = environ.get("XDG_STATE_HOME", "")
    return bool(configured) and Path(configured).is_absolute()


def _breaker_store(
    process: ProcessSnapshot, start_cwd: Path, limit: int
) -> FileStreakStore | None:
    """Return the breaker's store, or ``None`` when it must stay off.

    The decision log refuses a state directory that a worktree could report,
    because writing there would change the gates' answers. The streak store
    writes to the same state root, so a directory inside the repository being
    checked is refused here for the same reason: a short circuit that dirties
    the worktree would alter the very decision it is meant to leave alone. The
    breaker is then off for that run, which its bookkeeping already treats as
    fail-open, and every block is still reported.
    """
    if limit <= 0:
        return None
    if not process.home.parts and not _absolute_state_home(process.environ):
        # The snapshot records an unresolvable home as the empty path, which is
        # what ``Path.home()`` reports by raising ``RuntimeError``. Joining it
        # into a relative state directory would put the streak inside whatever
        # directory the hook happens to run in, so the breaker stays off.
        logger.warning(
            "failure streak unavailable: operation=locate error=%s",
            RuntimeError.__name__,
        )
        return None
    root = state_root(process.environ, lambda: process.home)
    try:
        repo, _err = repo_root(start_cwd)
    except OSError:
        # Git could not be started. The location cannot be proven safe, and
        # the checks themselves report the missing Git; the breaker stays off.
        return None
    # Compare physical paths: a symbolic link on either side must not hide that
    # the state directory is the repository the gates inspect.
    if repo is not None and root.resolve().is_relative_to(repo.resolve()):
        return None
    return FileStreakStore(root)


def _upstream_source_factory(
    config: Config,
) -> cabc.Callable[[Path, GitFacts | None, PipelineObserver], UpstreamHeadSource]:
    """Bind the upstream settings the port factory reads at call time."""
    return functools.partial(_git_upstream_source, config)


def _git_upstream_source(
    config: Config,
    repo: Path,
    facts: GitFacts | None,
    observer: PipelineObserver,
) -> UpstreamHeadSource:
    """Build the Git upstream port from the configured refresh settings.

    The port receives the run's observer, so the upstream refresh's own
    ``git fetch`` is recorded as a blocking command with its real exit code
    rather than running invisibly behind the gate.
    """
    return GitUpstreamHeadSource(
        repo,
        facts,
        refresh_upstream=config.unpushed_commits_refresh_upstream,
        fetch_timeout_seconds=config.unpushed_commits_fetch_timeout_seconds,
        observer=ObserverFetchObserver(observer),
        on_warning=observer.warning,
    )


def _record_early_block(run: DecisionLogRun) -> None:
    """Record a block decision raised before the pipeline runs.

    The payload has already been printed by :func:`_early_cli_block`. The
    parse error's message may name a configuration path, including an
    environment-provided XDG directory, so the log gets a fixed reason
    instead.
    """
    run.mark_block("invalid command line or configuration")


def _base_ref_from_env(environ: typ.Mapping[str, str]) -> str:
    """Return the configured base ref from an environment snapshot."""
    return environ.get("POST_TURN_BASE_REF", "origin/main")


#: Result of a configuration load that found no repository to read from.
#: It is distinct from a ``Config`` so a caller cannot mistake "nothing was
#: loaded" for "the loaded configuration happens to use the defaults". The
#: distinction matters for retention: pruning with the startup default could
#: delete a daily file the user's XDG configuration asked the hook to keep.
CONFIG_NOT_LOADED = "no repository configuration was loaded"

#: The two outcomes of :func:`load_runtime_config` other than a ``Config``.
ConfigurationUnavailable = typ.Literal["no repository configuration was loaded"]


def load_runtime_config(
    start_cwd: Path,
    *,
    override: Path | None = None,
    environ: cabc.Mapping[str, str],
    home: Path,
) -> Config | ConfigError | ConfigurationUnavailable:
    """Load repository config when ``start_cwd`` is inside a Git worktree.

    ``environ`` and ``home`` are the snapshot the invocation read before it
    waited for standard input. Passing them keeps configuration discovery on
    the values captured at startup, so a process environment that changes
    mid-run cannot select a different XDG file than the one the log used.

    Outside a repository there is no configuration to merge, so the result is
    :data:`CONFIG_NOT_LOADED` rather than a default ``Config``. A caller can
    then tell "no configuration was loaded" from "the loaded configuration
    uses the defaults", which is what keeps an unrelated XDG file in force
    when a non-repository invocation must not prune with the startup default.
    """
    repo, _err = repo_root(start_cwd)
    if repo is None:
        return CONFIG_NOT_LOADED
    try:
        return load_config(repo, override=override, environ=environ, home=home)
    except ConfigError as exc:
        return exc


if __name__ == "__main__":
    raise SystemExit(main())
