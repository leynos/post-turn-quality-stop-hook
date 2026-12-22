"""Stop-hook orchestration pipeline.

Coordinates repository preparation, change detection, build-driver
selection, target execution, and the final pass/block decision. The pieces it
composes are separate units:

- :mod:`post_turn_quality_stop_hook.branch_gates` decides the branch-state and
  pull-request rebase gates, returning values rather than printing;
- :mod:`post_turn_quality_stop_hook.quality` composes target selection and
  command execution from its ports;
- :mod:`post_turn_quality_stop_hook.formatting` renders the blocking reasons;
- :mod:`post_turn_quality_stop_hook.output` serializes and writes the decision;
- :mod:`post_turn_quality_stop_hook.observation` speaks the observer protocol.

This module owns the run's order and its stage boundaries. ``run_stop_checks``
is the single emission point: preparation, quality and branch gates return
decisions, and the first one is written once through the output adapter. Entry
points: ``prepare_run_stop_checks`` and ``run_stop_checks``.

Every decision-relevant event — a gate outcome, the quality selection, the
commands a stage runs, a fixed operator warning, and whether the run blocked —
is reported through the run's :class:`~.observer.PipelineObserver`. The
observer is built once at the ``run_stop_checks`` boundary from the optional
decision-log recorder, so no gate holds the log itself. Every function that
reports takes an observer, with no silent no-op default: a caller that does not
care about observation passes a ``NullObserver`` explicitly, with the same
warning channel the composition root binds.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import typing as typ

from post_turn_quality_stop_hook import formatting, observation, output
from post_turn_quality_stop_hook.branch_gates import (
    PrRebaseDecision,
    pr_rebase_decision,
    refresh_upstream_head,
    uncommitted_changes_gate,
    unpushed_commits_gate,
)
from post_turn_quality_stop_hook.disk_probe import (
    SystemTempFilesystem,
    TempFilesystem,
    check_free_space,
    probe_conventional_temp_dirs,
)
from post_turn_quality_stop_hook.disk_space import (
    FreeSpacePolicy,
    min_free_bytes,
)
from post_turn_quality_stop_hook.driver import (
    BuildDriver,
    get_build_targets,
    select_build_driver,
)
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.execution import run_build_targets
from post_turn_quality_stop_hook.fetch_observation import ObserverFetchObserver
from post_turn_quality_stop_hook.formatting import (
    disk_exhaustion_notice,
    low_space_notice,
    preparation_failure_decision,
    quality_failure_decision,
)
from post_turn_quality_stop_hook.observer import observer_for
from post_turn_quality_stop_hook.quality import (
    QualityStage,
    evaluate_changes,
    quality_report,
    select_categories,
)
from post_turn_quality_stop_hook.recording import InvocationLog
from post_turn_quality_stop_hook.repository_facts import observe_repository_facts
from post_turn_quality_stop_hook.state import (
    BlockingDecision,
    BranchStateGateDecision,
    CategorySelection,
    GitFacts,
    HookState,
    PreparationBlock,
    PreparationReady,
    PreparationStop,
    QualityEvaluation,
    QualityReport,
    QualityStop,
    StopCheckOptions,
)
from post_turn_quality_stop_hook.upstream_port import UpstreamComparison

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from post_turn_quality_stop_hook.branch_state_port import BranchGatePorts
    from post_turn_quality_stop_hook.compush import compush_check as compush_check
    from post_turn_quality_stop_hook.config import Config
    from post_turn_quality_stop_hook.driver import TargetEnumeration
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.preparation_port import (
        RepositoryPreparation,
        RepositoryPreparationFactory,
    )
    from post_turn_quality_stop_hook.quality_policy import (
        BuildTargetRequest,
        CommandResult,
    )
    from post_turn_quality_stop_hook.repository_facts import RepositoryFactsSource
    from post_turn_quality_stop_hook.repository_port import (
        RepositoryOperations,
        RepositoryOperationsFactory,
    )
    from post_turn_quality_stop_hook.upstream_port import UpstreamHeadSource

    #: Writes one fixed, output-free diagnostic for the operator. The entry
    #: point binds the standard-error writer, so neither observer reaches a
    #: stream itself.
    Warn = cabc.Callable[[str], None]

#: Free-space probe outcomes are operator diagnostics, not gate decisions, so
#: they go through the standard-library logger the free-space guard uses.
#: Nothing logged here changes a decision, an exit code, or standard output.
logger = logging.getLogger(__name__)

# The gate decisions a caller may import for their own reporting.
__all__ = [
    "BranchStateGateDecision",
    # A star-import received this helper before it moved to ``compush``, so it
    # stays listed. ``__getattr__`` below resolves it lazily; listing it keeps
    # the historical ``from post_turn_quality_stop_hook.pipeline import *``
    # surface without an eager Git adapter import.
    "compush_check",
    "pr_rebase_gate",
    "prepare_run_stop_checks",
    "refresh_upstream_head",
    "run_branch_state_gates",
    "run_quality_checks_if_needed",
    "run_stop_checks",
    "uncommitted_changes_gate",
    "unpushed_commits_gate",
]


def __getattr__(name: str) -> object:
    """Resolve the legacy ``compush_check`` helper on first use.

    The helper is three direct Git queries, so it lives in
    :mod:`.compush` rather than here: this module decides the gate order and
    must not import the Git adapter. A lazy re-export keeps the historical
    ``post_turn_quality_stop_hook.pipeline.compush_check`` path importable
    without that import.
    """
    if name == "compush_check":
        from post_turn_quality_stop_hook.compush import (
            compush_check as legacy_compush_check,
        )

        return legacy_compush_check
    message = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(message)


def _blocked_preparation(
    state: HookState,
    error: HookError,
    *,
    reason: str,
    repo: Path | None = None,
) -> PreparationBlock:
    """Return a blocking preparation outcome for an immutable snapshot.

    ``reason`` is the fixed decision-log explanation; the failure's message is
    rendered into the blocking decision but never recorded.
    """
    return PreparationBlock(
        state=state,
        error=error,
        blocking=preparation_failure_decision(state, error),
        repo=repo,
        reason=reason,
    )


def _missing_repository(error: HookError | None) -> bool:
    """Return whether Git reported that the directory is not a repository."""
    return error is not None and "not a git repository" in error.message.casefold()


def _prepare_repository(
    state: HookState, start_cwd: Path, preparation: RepositoryPreparation
) -> Path | PreparationStop | PreparationBlock:
    """Resolve the repository root or a quiet stop/block outcome."""
    repo, err = preparation.repository_root(start_cwd)
    if repo is not None:
        return repo
    if not start_cwd.exists() or _missing_repository(err):
        return PreparationStop(state=state)
    return _blocked_preparation(
        state,
        err or HookError("repo_root", "not a git repository"),
        reason="could not resolve repository root",
    )


def prepare_run_stop_checks(  # ruff:ignore[too-many-parameters,too-many-locals,too-many-return-statements]  # start directory, base ref, fetch policy, config, ports and the free-space policy are distinct inputs, and each guard returns its own outcome.
    start_cwd: Path,
    base_ref: str,
    *,
    always_fetch: bool,
    config: Config,
    preparation: RepositoryPreparation,
    repository_operations_for: RepositoryOperationsFactory,
    free_space: FreeSpacePolicy | None = None,
    filesystem: TempFilesystem | None = None,
) -> PreparationReady | PreparationStop | PreparationBlock:
    """Prepare repository state for ``run_stop_checks``.

    Parameters
    ----------
    start_cwd
        Working directory for git operations.
    base_ref
        Base git ref used for comparisons.
    always_fetch
        Whether to always fetch the base ref.
    config
        Merged hook configuration used for primary remote resolution.
    preparation
        Repository questions preparation asks. The Git adapter arrives from
        the entry point, bound to the run's observer, so this module probes no
        executable and imports no Git helper and a test supplies prepared
        answers. The base-ref fetch it runs is reported through the observer
        the adapter was built with.
    repository_operations_for
        Builds the repository-operations port for the resolved root. The entry
        point supplies the Git adapter, so this module asks which paths
        changed without importing Git and a test supplies prepared paths.
    free_space
        Free-space policy for the repository and temporary volumes, or
        ``None`` to skip the probe. The probe runs once the repository is
        known, because a relative temporary directory is anchored to it.
    filesystem
        Port used for volume measurements and write probes. Defaults to the
        real filesystem.

    Returns
    -------
    PreparationReady | PreparationStop | PreparationBlock
        ``PreparationReady`` with the reporting snapshot and repository root,
        ``PreparationStop`` for a quiet non-repository exit or a free-space
        short-circuit, or ``PreparationBlock`` with the failure.

    """
    state = HookState(base_ref=base_ref)

    if not preparation.git_available():
        return _blocked_preparation(
            state,
            HookError("prepare_run_stop_checks", "git not found on PATH"),
            reason="git not found on PATH",
        )

    match _prepare_repository(state, start_cwd, preparation):
        case PreparationStop() | PreparationBlock() as outcome:
            return outcome
        case repo:
            pass

    low_space = _free_space_stop(
        repo, state, free_space, filesystem or SystemTempFilesystem()
    )
    if low_space is not None:
        return low_space

    facts = preparation.collect_facts(repo, config)
    state = dataclasses.replace(state, git_facts=facts)
    ok, err, fetched = preparation.ensure_base_ref(
        repo,
        base_ref,
        always_fetch=always_fetch,
        primary_remote=facts.primary_remote or "origin",
    )
    state = dataclasses.replace(state, fetched=fetched)
    if not ok:
        return _blocked_preparation(
            state,
            err or HookError("ensure_base_ref", "base ref unavailable"),
            reason="could not ensure base ref",
            repo=repo,
        )

    base_commit, err = preparation.merge_base(repo, base_ref)
    if base_commit is None:
        return _blocked_preparation(
            state,
            err or HookError("merge_base", "merge base unavailable"),
            reason="could not find merge base",
            repo=repo,
        )
    state = dataclasses.replace(state, base_commit=base_commit)

    operations = repository_operations_for(repo)
    paths, err = operations.changed_paths_since(base_commit)
    if paths is None:
        return _blocked_preparation(
            state,
            err or HookError("changed_files", "changed files unavailable"),
            reason="could not list changed files",
            repo=repo,
        )
    # Keep the untracked subset with the union. The uncommitted gate may
    # answer its untracked question from it, but only while no build recipe
    # has had a chance to change the worktree.
    state = dataclasses.replace(
        state,
        changed_files=paths.changed,
        untracked_files=paths.untracked,
    )

    return PreparationReady(state=state, repo=repo)


def _anchored_temp_dirs(repo: Path, temp_dirs: tuple[Path, ...]) -> tuple[Path, ...]:
    """Resolve relative temporary paths against the build working directory.

    ``parse_env`` cannot do this: it runs before the repository is known, and
    resolving a relative ``TMPDIR`` against the launcher's directory would
    measure a volume the build commands, which run in the repository, never
    write to. Absolute paths pass through unchanged.
    """
    return tuple(path if path.is_absolute() else repo / path for path in temp_dirs)


def _free_space_stop(
    repo: Path,
    state: HookState,
    free_space: FreeSpacePolicy | None,
    filesystem: TempFilesystem,
) -> PreparationStop | None:
    """Stop before the gates when a volume they need is nearly full.

    A probe that fails is logged and treated as unknown rather than low: a
    missing directory must not silently allow a stop. The prompt is
    deliberately placed before Git facts and target selection, so a full disk
    costs one probe rather than a fetch and a failed build.
    """
    if free_space is None or not free_space.is_enabled:
        return None
    temp_dirs = _anchored_temp_dirs(repo, free_space.temp_dirs)
    paths = [repo, *temp_dirs]
    # A relative TMPDIR was anchored here rather than at parse time. If the
    # anchored build directory is missing or unwritable, the build falls back
    # to a conventional directory, so that volume is measured too. TMPDIR
    # unset means the build uses the platform default, which is that same
    # conventional fallback. Only TMPDIR decides this: a missing Claude Code
    # scratch directory is not a reason to probe an unrelated volume.
    build_temp = (
        None
        if free_space.build_temp_dir is None
        else _anchored_temp_dirs(repo, (free_space.build_temp_dir,))[0]
    )
    build_probe = None if build_temp is None else filesystem.probe_temp_dir(build_temp)
    if build_probe is not None:
        for probe_error in build_probe.errors:
            logger.warning(
                "Could not probe temporary directory %s: %s",
                build_temp,
                probe_error,
            )
    # ``tempfile`` rejects a directory whose probe cleanup failed even though
    # the write succeeded, so the build falls back in that case too.
    if build_probe is None or not build_probe.selectable:
        selection = probe_conventional_temp_dirs(base=repo, filesystem=filesystem)
        for probe_error in selection.errors:
            logger.warning(
                "Could not probe temporary directory %s: %s",
                probe_error.path,
                probe_error.error,
            )
        paths.extend(selection.paths)
    space = check_free_space(
        tuple(dict.fromkeys(paths)),
        minimum_bytes=min_free_bytes(free_space.min_free_mb),
        filesystem=filesystem,
    )
    for probe_error in space.errors:
        logger.warning(
            "Could not read free space for %s: %s",
            probe_error.path,
            probe_error.error,
        )
    if not space.low:
        return None
    return PreparationStop(
        state=state,
        notice=low_space_notice(space.low),
        reason="free space below the configured floor",
    )


def pr_rebase_gate(  # ruff:ignore[too-many-parameters]  # state, options, observer and gate ports are distinct inputs.
    repo: Path,
    state: HookState,
    options: StopCheckOptions,
    *,
    observer: PipelineObserver,
    ports: BranchGatePorts,
) -> BlockingDecision | None:
    """Decide the stop when the open pull request base is ahead of this branch.

    The decision comes from :func:`~.branch_gates.pr_rebase_decision`; this
    function reports the outcome through the observer and returns the rendered
    decision. It is also where the gate's zero-argument target reader is bound,
    so the gate never imports the driver adapter.

    Parameters
    ----------
    repo
        Repository path the target reader is bound to. The gate's own questions
        go through the ports, which the composition root bound to the same
        root.
    state
        Domain facts containing collected Git facts.
    options
        Runtime options and configuration used for PR lookup.
    observer
        Receives the gate's outcome. It is required, so a caller cannot drop
        the outcome this gate is the only reporter of. The base fetch is
        reported through the branch-state adapter, which the entry point bound
        to this same observer.
    ports
        Gate adapters the composition root bound: the branch-state questions,
        the pull-request lookup with its timeout, and the target reader.

    Returns
    -------
    BlockingDecision | None
        Rendered decision when the gate blocks, otherwise ``None``. Emission
        belongs to ``run_stop_checks``.

    """
    outcome: PrRebaseDecision = pr_rebase_decision(
        state,
        options,
        branch_state=ports.branch_state,
        lookup_pr=ports.lookup_pull_request,
        enumerate_targets=functools.partial(
            ports.enumerate_build_targets,
            repo,
            BuildDriver("make", options.make_bin, "Makefile"),
        ),
        fetch_observer=ObserverFetchObserver(observer),
    )
    if outcome.target_error is not None:
        observation.warn_build_targets_unavailable(observer, outcome.target_error)
    observation.record_gate_decision(observer, outcome.decision)
    return formatting.decision_blocking(outcome.decision)


def _enumerating_with_environment(
    environ: cabc.Mapping[str, str] | None,
    home: Path | None,
) -> cabc.Callable[[Path, BuildDriver], TargetEnumeration]:
    """Bind the environment snapshot to the target-enumeration port.

    The stage calls its ports positionally, so the snapshot cannot be passed
    through the call. Binding it here keeps that contract and still makes an
    enumeration that launches ``netsuke generate`` use the environment the
    invocation read.
    """

    def bound(repo: Path, driver: BuildDriver) -> TargetEnumeration:
        """Enumerate with the invocation's environment."""
        return get_build_targets(repo, driver, environ=environ, home=home)

    return bound


def _running_with_environment(
    environ: cabc.Mapping[str, str] | None,
    home: Path | None,
) -> cabc.Callable[[Path, BuildTargetRequest, int], CommandResult]:
    """Bind the environment snapshot to the build-execution port.

    The wrapped callable keeps the stage's three-positional-argument contract
    while every build command runs with the environment the invocation read,
    so the launch and the driver probe that selected it agree.
    """

    def bound(repo: Path, request: BuildTargetRequest, max_out: int) -> CommandResult:
        """Run one target with the invocation's environment."""
        return run_build_targets(repo, request, max_out, environ=environ, home=home)

    return bound


def _failed_groups(evaluation: QualityEvaluation) -> tuple[str, ...]:
    """Return the distinct target groups whose commands failed."""
    groups: list[str] = []
    for command in evaluation.commands:
        if command.exit_code != 0 and command.kind not in groups:
            groups.append(command.kind)
    return tuple(groups)


def run_quality_checks_if_needed(  # ruff:ignore[too-many-return-statements]  # each outcome returns at its branch.
    state: HookState,
    repo: Path,
    options: StopCheckOptions,
    *,
    observer: PipelineObserver,
) -> BlockingDecision | QualityStop | HookState | None:
    """Run quality checks when changed files select build targets.

    The quality report is created here so the stage can populate it as it
    resolves categories, selects a driver, and runs target groups.

    Parameters
    ----------
    state
        Domain facts whose changed files drive the checks.
    repo
        Repository path.
    options
        Runtime options used for driver selection and command output capture.
    observer
        Receives the quality gate's decision, the selection facts, and the
        commands the stage runs. It is required, so no caller silently drops
        the gate outcome; a caller that does not observe passes a
        ``NullObserver``.

    Returns
    -------
    BlockingDecision | QualityStop | HookState | None
        A blocking decision when checks fail or a driver cannot be selected, a
        ``QualityStop`` when every failure reports disk exhaustion (the stop
        must be allowed), an updated ``HookState`` when checks ran and passed,
        or ``None`` when the gate is disabled or no checks ran. The updated
        state carries whether the worktree may have changed. Emission belongs
        to ``run_stop_checks``.

    """
    if not options.config.gate_quality_checks:
        observation.record_quality_decision(
            observer, "quality_checks", "skip", "gate disabled by configuration"
        )
        return None

    selection = select_categories(state.changed_files)
    if not selection.targets_requested:
        observation.record_quality_decision(
            observer, "quality_checks", "skip", "no quality targets for changed files"
        )
        return None

    match select_build_driver(repo, options):
        case HookError() as error:
            _publish_requested_targets(observer, selection)
            observation.record_quality_decision(
                observer, "quality_checks", "block", "could not select build driver"
            )
            # The error names the requested driver, which comes from the
            # environment, so the response keeps the detail while the record
            # keeps the fixed reason above.
            return quality_failure_decision(
                state,
                QualityReport(
                    categories=selection.categories,
                    targets_requested=selection.targets_requested,
                    error=str(error),
                ),
            )
        case None:
            _publish_requested_targets(observer, selection)
            observation.record_quality_decision(
                observer,
                "quality_checks",
                "skip",
                "no supported build driver available",
            )
            return None
        case driver:
            # Both ports are bound to the invocation's environment snapshot,
            # so enumeration and execution see the same ``PATH`` the driver
            # probe saw, even if the process environment changes mid-run.
            stage = QualityStage(
                repo=repo,
                driver=driver,
                max_out=options.max_out,
                enumerate_targets=_enumerating_with_environment(
                    options.environ, options.environment_home
                ),
                run_commands=_running_with_environment(
                    options.environ, options.environment_home
                ),
                observer=observer,
            )
            evaluation = evaluate_changes(stage, selection)
            if evaluation.indeterminate:
                # Disk exhaustion is not a verdict on the change: the stop is
                # allowed with a notice instead of re-prompting the agent,
                # which cannot free space for itself.
                _record_quality_outcome(observer, evaluation)
                return QualityStop(
                    notice=disk_exhaustion_notice(repo, _failed_groups(evaluation))
                )
            _record_quality_outcome(observer, evaluation)
            blocked = quality_report(evaluation)
            if blocked is not None:
                return quality_failure_decision(state, blocked)
            return dataclasses.replace(
                state,
                worktree_may_have_changed=evaluation.worktree_may_have_changed,
            )


def _publish_requested_targets(
    observer: PipelineObserver, selection: CategorySelection
) -> None:
    """Publish the request list when driver selection stops the gate.

    Driver selection can fail or find no supported driver before any target is
    enumerated. The request list is still known, so it is published without a
    selected driver or enumerated targets; otherwise the record cannot
    distinguish "targets were requested but could not run" from "no targets
    were requested".
    """
    observation.publish_quality_selection(
        observer,
        observation.quality_observation_fields(
            build_driver="",
            build_driver_reason="",
            targets_requested=selection.targets_requested,
            targets=None,
            commands=(),
        ),
    )


def _record_quality_outcome(
    observer: PipelineObserver, evaluation: QualityEvaluation
) -> None:
    """Record the quality gate outcome one evaluation settled on.

    A passed gate is recorded only when a requested target actually ran. When
    enumeration succeeded but the driver declares none of the requested
    targets, no command ran, so the gate is recorded as a skip stating that.
    The fixed "quality checks passed" text would otherwise claim checks that
    never executed. Blocking decisions and output are unaffected.

    An indeterminate evaluation is recorded as a skip before anything else:
    disk exhaustion is not a verdict on the change, so neither a ``block`` nor
    a ``pass`` would describe what happened. The stop is allowed with a
    notice, and the record must say why rather than claim a gate that never
    reached a verdict.
    """
    if evaluation.indeterminate:
        observation.record_quality_decision(
            observer,
            "quality_checks",
            "skip",
            "disk exhausted during the quality checks",
        )
        return
    if evaluation.error is not None:
        observation.record_quality_decision(
            observer,
            "quality_checks",
            "block",
            "could not enumerate build targets",
        )
        return
    if evaluation.blocked:
        observation.record_quality_decision(
            observer,
            "quality_checks",
            "block",
            "quality checks failed",
        )
        return
    if not evaluation.commands:
        observation.record_quality_decision(
            observer,
            "quality_checks",
            "skip",
            "no requested target is declared by the build driver",
        )
        return
    observation.record_quality_decision(
        observer, "quality_checks", "pass", "quality checks passed"
    )


def run_branch_state_gates(  # ruff:ignore[too-many-parameters]  # repo, state, options, the upstream port, the repository port, the gate ports and the observer are distinct inputs.
    repo: Path,
    state: HookState,
    options: StopCheckOptions,
    upstream_source: UpstreamHeadSource,
    *,
    observer: PipelineObserver,
    ports: BranchGatePorts,
    repository: RepositoryOperations,
    untracked: tuple[str, ...] | None = None,
) -> BlockingDecision | None:
    """Run branch-state gates in precedence order.

    Parameters
    ----------
    repo
        Repository path.
    state
        Domain facts containing collected Git facts.
    options
        Runtime options and configuration for gate evaluation.
    upstream_source
        Refreshed-upstream port the unpushed gate decides from.
    observer
        Receives each gate's stage boundary and decision, and is passed to the
        final gate so its own outcome and base fetch are recorded too. It is
        required, so no caller silently drops a gate outcome.
    ports
        Gate adapters the composition root bound.
    repository
        Repository operations bound to ``repo``, which the uncommitted gate
        asks its branch and dirtiness questions.
    untracked
        Untracked paths discovered during preparation. They are supplied only
        when no command has run since that could have changed the worktree,
        so the uncommitted gate can answer its untracked question without
        another Git query. ``None`` asks the live worktree.

    Returns
    -------
    BlockingDecision | None
        The first blocking decision, or ``None`` when every gate passes or
        skips. Emission belongs to ``run_stop_checks``.

    Notes
    -----
    Gate precedence is ``uncommitted_changes_gate``,
    ``unpushed_commits_gate``, then ``pr_rebase_gate``. The unpushed gate is
    decided from state collected by ``refresh_upstream_head``. The first gate
    to block stops the run; otherwise evaluation continues to the next gate.

    """
    with observation.record_stage_start(observer, "gate_uncommitted_changes"):
        uncommitted_decision = uncommitted_changes_gate(
            repository, options, untracked=untracked
        )
    observation.record_gate_decision(observer, uncommitted_decision)
    if uncommitted_decision.should_block:
        return formatting.decision_blocking(uncommitted_decision)
    with observation.record_stage_start(observer, "gate_unpushed_commits"):
        refresh = refresh_upstream_head(
            state.git_facts,
            options,
            upstream_source,
            branch_state=ports.branch_state,
        )
        unpushed_decision = unpushed_commits_gate(refresh)
    observation.record_gate_decision(observer, unpushed_decision)
    if unpushed_decision.should_block:
        if isinstance(refresh, UpstreamComparison):
            return formatting.unpushed_blocking_decision(refresh)
        return formatting.decision_blocking(unpushed_decision)
    with observation.record_stage_start(observer, "gate_pr_rebase"):
        # The rebase check can block in a network fetch. The two earlier
        # decisions were recorded above, before the fetch starts, so a signal
        # that interrupts it still leaves a finish record naming them rather
        # than reporting passed gates as never reached. The run's observer is
        # passed on so the fetch and the gate's own outcome are recorded too.
        return pr_rebase_gate(repo, state, options, observer=observer, ports=ports)


def _allow_stop(
    observer: PipelineObserver, notice: str | None, reason: str | None
) -> int:
    """Record the stop's reason, write its notice, and allow the stop.

    Standard output stays reserved for the blocking JSON contract, so notices
    go to standard error. A ``None`` notice keeps a quiet stop quiet. The
    reason is what the durable record keeps: an allowed stop with every gate
    ``not_reached`` would otherwise be indistinguishable from a run that
    reached no gate because a directory was not a repository.
    """
    if reason is not None:
        # Only the preparation short-circuit passes a reason; the quality stop
        # recorded its own. The reason belongs on ``quality_checks``, which is
        # in the record's fixed order, and the quality helper is used so the
        # telemetry keeps the ``quality_gate_*`` event family operators filter
        # on.
        observation.record_quality_decision(observer, "quality_checks", "skip", reason)
    if notice is not None:
        output.emit_operator_notice(notice)
    return 0


def _untracked_snapshot(state: HookState) -> tuple[str, ...] | None:
    """Return the untracked paths the uncommitted gate may reuse.

    The preparation snapshot is current only while no quality command that
    could change the worktree has launched. ``None`` tells the gate to ask the
    live worktree instead.
    """
    return None if state.worktree_may_have_changed else state.untracked_files


def _apply_quality_result(
    result: BlockingDecision | QualityStop | HookState | None,
    state: HookState,
    observer: PipelineObserver,
) -> tuple[HookState, int | None]:
    """Apply one quality-gate result and return the state and any exit code.

    A stop writes its notice and allows the hook; a block emits its decision;
    a passing evaluation returns the updated state; ``None`` leaves the state
    unchanged. The caller continues only when the exit code is ``None``.
    """
    match result:
        case QualityStop(notice=notice):
            # The quality stage recorded its own skip before returning, so the
            # translation passes no reason: recording again would write the
            # same decision and a second ``quality_gate_skip`` event.
            return state, _allow_stop(observer, notice, None)
        case BlockingDecision():
            return state, output.emit_blocking_decision(result)
        case HookState() as updated:
            return updated, None
        case None:
            return state, None


def run_stop_checks(  # ruff:ignore[too-many-parameters,too-many-locals]  # working directory, base ref, options, adapters and recorder are distinct inputs; the build-command flag is local to one run.
    start_cwd: Path,
    base_ref: str,
    options: StopCheckOptions,
    upstream_source_for: cabc.Callable[
        [Path, GitFacts | None, PipelineObserver], UpstreamHeadSource
    ],
    *,
    branch_gate_ports_for: cabc.Callable[[Path], BranchGatePorts],
    preparation_for: RepositoryPreparationFactory,
    repository_facts_source: RepositoryFactsSource,
    repository_operations_for: RepositoryOperationsFactory,
    invocation: InvocationLog | None = None,
    warn: Warn,
) -> int:
    """Run stop-hook checks for a given working directory.

    Parameters
    ----------
    start_cwd
        Working directory for git operations.
    base_ref
        Base git ref used for comparisons.
    options
        Runtime options for fetch, output capture, and commit/push reminders.
    upstream_source_for
        Builds the upstream port for the prepared repository, its facts, and
        the run's observer. The entry point supplies it, which keeps this
        module free of the upstream adapter and lets a caller substitute
        another implementation.
    branch_gate_ports_for
        Builds the branch-state, pull-request and build-target adapters for the
        prepared root. The entry point supplies the factory, so the branch-state
        adapter can bind the root preparation resolved rather than a path the
        gate functions pass around. They keep the gate module free of Git,
        GitHub, driver and template imports, and let a test decide every gate
        from prepared answers.
    preparation_for
        Builds the repository questions preparation asks. The entry point
        supplies the Git adapter, so this module probes no executable and
        imports no Git helper; a test supplies prepared answers.
    repository_facts_source
        Query port for the log-only repository facts. The entry point supplies
        the Git adapter, so the observation's domain unit depends only on the
        port and a test can supply prepared answers.
    repository_operations_for
        Builds the repository-operations port for a resolved root. Preparation
        uses it to learn which paths changed, and the uncommitted gate uses it
        to ask about outstanding work; the entry point supplies the Git
        adapter, so no gate imports Git or names a path to exclude.
    invocation
        Decision-log recorder for this run, if one is active. It is read here
        and nowhere else: the pipeline receives only the observer built from
        it, so gate functions never see the recorder.
    warn
        Writes one fixed warning for the operator. The entry point binds the
        standard-error writer, so an observer never reaches a stream itself
        and a run with logging disabled reports a warning exactly as a
        recording run does.

    Returns
    -------
    int
        Exit code for the hook. A free-space or disk-exhaustion short-circuit
        returns ``0`` after writing a notice to standard error.

    """
    observer = observer_for(invocation or InvocationLog(), warn=warn)
    preparation = preparation_for(observer)
    with observation.record_stage_start(observer, "prepare"):
        match prepare_run_stop_checks(
            start_cwd,
            base_ref,
            always_fetch=options.always_fetch,
            config=options.config,
            preparation=preparation,
            repository_operations_for=repository_operations_for,
            free_space=FreeSpacePolicy(
                options.min_free_mb, options.temp_dirs, options.build_temp_dir
            ),
        ):
            case PreparationStop(notice=notice, reason=reason):
                return _allow_stop(observer, notice, reason)
            case PreparationBlock() as blocked:
                observation.mark_blocked(
                    observer, blocked.reason or "preparation failed"
                )
                return output.emit_blocking_decision(blocked.blocking)
            case PreparationReady(state=state, repo=repo):
                pass

    # Facts exist only for the durable record; observing them here keeps
    # preparation free of log-only work, and a failure inside the observer
    # is reported rather than aborting the run.
    observe_repository_facts(
        observer, repository_facts_source, repo, base_ref, state.git_facts
    )

    with observation.record_stage_start(observer, "quality_checks"):
        quality_result = run_quality_checks_if_needed(
            state,
            repo,
            options,
            observer=observer,
        )
    state, early_exit = _apply_quality_result(quality_result, state, observer)
    if early_exit is not None:
        return early_exit

    repository = repository_operations_for(repo)
    upstream_source = upstream_source_for(repo, state.git_facts, observer)
    untracked = _untracked_snapshot(state)
    with observation.record_stage_start(observer, "branch_state_gates"):
        branch_block = run_branch_state_gates(
            repo,
            state,
            options,
            upstream_source,
            observer=observer,
            ports=branch_gate_ports_for(repo),
            repository=repository,
            untracked=untracked,
        )
    if branch_block is not None:
        return output.emit_blocking_decision(branch_block)
    return 0
