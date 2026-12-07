"""Shared data structures for the stop hook.

Defines the hook reporting snapshot (HookState), immutable stage results
used by quality evaluation, branch-state gate decisions
(BranchStateGateDecision), preparation results (PreparationReady,
PreparationStop, PreparationBlock), runtime options (StopCheckOptions), and
shared constants.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook import failure_policy
from post_turn_quality_stop_hook.config import DEFAULT_MIN_FREE_MB, Config

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.quality_policy import CommandResult

CODE_EXTS = frozenset({
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".rs",
    ".go",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hh",
    ".hpp",
    ".hxx",
    ".java",
    ".kt",
    ".kts",
    ".rb",
    ".swift",
})

MARKDOWN_EXTS = frozenset({".md", ".mdx", ".markdown"})


@dataclasses.dataclass(slots=True, frozen=True)
class BlockingDecision:
    """A decision to block the stop, carrying only the human-readable reason.

    The value type is deliberately free of any transport shape: it does not
    know about JSON keys, streams, or exit codes. ``output.emit_blocking_decision``
    is the only place that turns a decision into the hook payload.

    Attributes
    ----------
    reason
        Message shown to the agent when the stop is blocked.
    decision
        Protocol value the Claude Code hook contract expects for a block.

    """

    reason: str
    decision: typ.Literal["block"] = "block"


@dataclasses.dataclass(slots=True, frozen=True)
class GitFacts:
    """Read-only facts about the repository and branch state.

    The value belongs here rather than with the collection it accompanies:
    gates annotate with it, the pipeline accepts it in its adapter factories,
    and none of them should import a module that runs Git to name a type.

    Attributes
    ----------
    primary_remote
        Remote name selected as authoritative, or ``None`` when unavailable.
    upstream_ref
        Local remote-tracking ref for the current branch's upstream, or
        ``None``. This ref is a local cache and may not match the remote.
    pr_base_local_ref
        Local remote-tracking ref for the PR base branch, or ``None``.
    local_base_commit
        Merge-base commit used by branch-state checks, or ``None``.
    three_way_merge_is_configured
        Whether Git conflict style is configured for three-way markers.
    upstream_remote
        Configured upstream remote name or URL, or ``None``.
    upstream_branch
        Configured upstream branch name, or ``None``.
    upstream_merge_ref
        Fully qualified configured upstream ref, or ``None``. This is the ref
        to fetch; ``upstream_branch`` is its short display name.
    upstream_error
        Hook error encountered while resolving the upstream, or ``None``.
    branch
        Branch that was checked out when these facts were collected, or
        ``None`` for a detached HEAD. The unpushed gate uses it to refuse a
        comparison whose two sides would belong to different branches.

    """

    primary_remote: str | None
    upstream_ref: str | None
    pr_base_local_ref: str | None
    local_base_commit: str | None
    three_way_merge_is_configured: bool
    upstream_remote: str | None = None
    upstream_branch: str | None = None
    upstream_merge_ref: str | None = None
    upstream_error: HookError | None = None
    branch: str | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class HookState:
    """Domain facts about the repository state a gate decides from.

    The pipeline builds a new snapshot from immutable stage results rather
    than mutating a shared state object. Collection fields are tuples, so
    neither the snapshot nor its recorded facts can change after assembly.

    This type describes the repository only. What the hook reports about a
    quality run belongs in :class:`QualityReport`, so branch gates never
    carry reporting fields they do not read.

    Attributes
    ----------
    base_ref
        Base ref used for comparison.
    base_commit
        Resolved merge-base commit.
    changed_files
        Files changed relative to the base commit.
    untracked_files
        Non-ignored untracked files observed with ``changed_files``, or
        ``None`` when the snapshot is unavailable. The uncommitted gate may
        reuse it while no command that could change the worktree has run.
    worktree_may_have_changed
        Whether quality evaluation launched a build recipe or a Netsuke
        ``generate`` enumeration. A true value makes the preparation
        untracked snapshot stale for the uncommitted gate.
    git_facts
        Best-effort Git facts, or ``None`` when collection is unavailable.
    fetched
        Whether a fetch was performed.

    """

    base_ref: str = "origin/main"
    base_commit: str | None = None
    changed_files: tuple[str, ...] = ()
    git_facts: GitFacts | None = None
    untracked_files: tuple[str, ...] | None = None
    worktree_may_have_changed: bool = False
    fetched: bool = False


@dataclasses.dataclass(slots=True, frozen=True)
class QualityReport:
    """Reporting snapshot of what the quality stage observed and ran.

    The quality stage builds a new value from its evaluation rather than
    mutating a caller's object. ``formatting.format_reason`` reads the
    repository facts from :class:`HookState` and the reporting fields from
    here, so the rendered reason stays byte-identical to the previous
    single-snapshot implementation.

    Attributes
    ----------
    error
        Failure message to report when the stage could not run its targets.
    categories
        Detected change categories.
    build_driver
        Build driver selected to run quality targets.
    targets_requested
        Build targets requested based on change categories.
    targets_present
        Requested targets declared by the selected driver.
    targets_run
        Build targets executed.
    targets_skipped
        Requested targets that were not present for the selected driver.
    commands
        Executed commands and their outputs.

    """

    error: str | None = None
    categories: frozenset[str] = frozenset()
    build_driver: str | None = None
    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_run: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    commands: tuple[CommandResult, ...] = ()


@dataclasses.dataclass(slots=True, frozen=True)
class BlockPayload:
    """A block's template and the facts it renders from.

    A gate decides which payload applies and which domain facts it names, but
    does not render it. ``formatting.decision_blocking`` renders this value into
    a :class:`BlockingDecision`, which ``output.emit_blocking_decision``
    serializes, so no decision unit imports a template engine.

    Attributes
    ----------
    template
        Bundled template file name the formatter renders.
    variables
        Domain facts the template reads. They are values the gate already
        decided from, so rendering cannot change the decision.

    """

    template: str
    variables: cabc.Mapping[str, object] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(slots=True, frozen=True)
class BranchStateGateDecision:
    """Decision returned by a branch-state gate.

    This is the value the gate policy returns and the observation seam records;
    it carries no output of its own, so a gate can describe what it decided
    without printing or logging.

    Attributes
    ----------
    gate
        Stable gate name for logs and tests.
    outcome
        One of ``pass``, ``skip``, or ``block``.
    payload
        Template and facts the formatter renders when the gate blocks.
    matched_branch
        Protected branch that caused a skip, when applicable.
    match_kind
        Whether the protected match came from the local or upstream branch.
    error
        Non-blocking hook error observed while evaluating the gate.
    reason
        Short, output-free explanation recorded in the decision log.
    warning
        Fixed, output-free text the boundary emits as standard telemetry.
        Gates describe what the operator should see; the boundary writes it.

    """

    gate: str
    outcome: typ.Literal["pass", "skip", "block"]
    payload: BlockPayload | None = None
    matched_branch: str | None = None
    match_kind: typ.Literal["local", "upstream"] | None = None
    error: HookError | None = None
    reason: str | None = None
    warning: str | None = None

    @property
    def should_block(self) -> bool:
        """Whether this decision should stop later gate evaluation."""
        return self.outcome == "block"


@dataclasses.dataclass(slots=True, frozen=True)
class PreparationReady:
    """Preparation succeeded and quality checks may proceed.

    Attributes
    ----------
    state
        Reporting snapshot assembled while preparing.
    repo
        Resolved repository root.

    """

    state: HookState
    repo: Path


@dataclasses.dataclass(slots=True, frozen=True)
class PreparationStop:
    """Preparation decided the stop must be allowed without blocking.

    The usual case is a non-repository directory, which exits quiet. A
    free-space short-circuit fills ``notice`` so the operator learns why the
    quality gates did not run.

    Attributes
    ----------
    state
        Reporting snapshot assembled before the stop.
    notice
        Operator-facing explanation written to stderr, or ``None`` for a
        quiet exit.
    reason
        Fixed, output-free explanation recorded in the decision log, or
        ``None`` when the stop has nothing to record. A quiet non-repository
        exit records nothing; a free-space short-circuit records its own fixed
        reason, so the durable record does not read as an unexplained
        ``allow`` with every gate ``not_reached``.

    """

    state: HookState
    notice: str | None = None
    reason: str | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class QualityStop:
    """Quality evaluation was indeterminate and the stop must be allowed.

    Attributes
    ----------
    notice
        Operator-facing explanation written to stderr.
    reason
        Fixed, output-free explanation recorded in the decision log.

    """

    notice: str
    reason: str = "disk exhausted during the quality checks"


@dataclasses.dataclass(slots=True, frozen=True)
class PreparationBlock:
    """Preparation failed and must be reported as a blocking response.

    Attributes
    ----------
    state
        Domain facts assembled before the failure.
    error
        Failure that blocked preparation.
    blocking
        Decision rendered for the failure, ready for the output adapter.
    repo
        Repository root discovered before the failure, when available.
    reason
        Fixed, output-free explanation recorded in the decision log. The
        failure's message can carry command output, so it is rendered for the
        user but never recorded.

    """

    state: HookState
    error: HookError
    blocking: BlockingDecision
    repo: Path | None = None
    reason: str | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class CategorySelection:
    """Detected change categories and the targets they request.

    Attributes
    ----------
    categories
        Category names detected in the changed-file list.
    targets_requested
        Every build target requested by those categories, deduplicated in
        code-then-Markdown order.
    code_targets
        Targets the code category requests, expanded once when the selection
        was built. Empty when the caller constructed the selection directly
        without them, in which case the consumer expands the count from
        ``categories``.
    markdown_targets
        Targets the Markdown category requests, expanded once when the
        selection was built.

    """

    categories: frozenset[str] = frozenset()
    targets_requested: tuple[str, ...] = ()
    code_targets: tuple[str, ...] = ()
    markdown_targets: tuple[str, ...] = ()


@dataclasses.dataclass(slots=True, frozen=True)
class TargetSelection:
    """Targets available and selected for a build driver.

    Attributes
    ----------
    targets_requested
        Targets requested by the detected categories.
    targets_present
        Requested targets declared by the selected driver.
    targets_skipped
        Requested targets missing from the selected driver.
    code_targets
        Present code targets, in request order.
    markdown_targets
        Present Markdown targets, in request order.
    targets_available
        Every target the driver declared, in sorted order. This is the full
        enumeration, not the requested subset: a driver may declare targets
        that the detected categories never select, and a record that reuses
        ``targets_present`` would report selected availability instead. The
        field is kept apart from ``targets_present``, which stays the list the
        run selects from and executes.
    enumeration_launched
        Whether reading the driver's targets started a command. Netsuke runs
        ``netsuke generate``, which can create worktree files, so a launched
        enumeration invalidates a preparation-time untracked snapshot just as
        a build recipe does.

    """

    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    code_targets: tuple[str, ...] = ()
    markdown_targets: tuple[str, ...] = ()
    targets_available: tuple[str, ...] = ()
    enumeration_launched: bool = False


@dataclasses.dataclass(slots=True, frozen=True)
class QualityEvaluation:
    """Immutable result of the quality-check stage.

    Attributes
    ----------
    categories
        Category names detected in the changed-file list.
    build_driver
        Name of the selected build driver.
    targets_requested
        Targets requested by the detected categories.
    targets_present
        Requested targets declared by the selected driver.
    targets_skipped
        Requested targets missing from the selected driver.
    commands
        Command results captured while running the target groups.
    error
        Failure encountered before or during execution.
    worktree_may_have_changed
        Whether any command that started during evaluation could have created
        or removed a worktree file. This covers build recipes and a Netsuke
        ``generate`` enumeration. When false, a preparation-time untracked
        snapshot is still usable.

    """

    categories: frozenset[str] = frozenset()
    build_driver: str | None = None
    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    commands: tuple[CommandResult, ...] = ()
    error: HookError | None = None
    worktree_may_have_changed: bool = False

    @property
    def failures(self) -> tuple[CommandResult | HookError, ...]:
        """Every recorded failure, with the evaluation error first."""
        return failure_policy.failures(self.commands, self.error)

    @property
    def indeterminate(self) -> bool:
        """Whether every failure reports disk exhaustion.

        Disk exhaustion is not a verdict on the change: the agent cannot free
        space, so re-prompting it would loop. A run with no failures is not
        indeterminate, and one ordinary failure among exhausted ones keeps
        the ordinary failure's authority to block.
        """
        return failure_policy.is_indeterminate(self.commands, self.error)

    @property
    def blocked(self) -> bool:
        """Whether the evaluation must block the hook."""
        return failure_policy.is_blocked(self.commands, self.error)


@dataclasses.dataclass(slots=True, frozen=True)
class StopCheckOptions:
    """Runtime options for stop-hook checks.

    Attributes
    ----------
    always_fetch
        Whether to always fetch the base ref's tracking branch under the
        primary remote before checking it.
    max_out
        Maximum number of output characters to capture.
    compush
        Whether to remind the agent to commit and push when dirty.
    config
        Merged configuration file values.
    build_driver
        Requested build driver: ``auto``, ``netsuke``, or ``make``.
    netsuke_bin
        Executable used when running Netsuke.
    make_bin
        Executable used when running Make.
    min_free_mb
        Free-space floor, in mebibytes, for the repository and temporary
        volumes. Zero disables the free-space probe.
    temp_dirs
        Temporary directories whose volumes are probed, in probe order. Empty
        means no temporary directory could be determined, so only the
        repository volume is measured.
    build_temp_dir
        The directory named by ``TMPDIR`` for the build, when set. Only this
        value decides whether the build falls back to a platform directory.
    environ
        Environment snapshot the invocation read before it waited for its
        payload. Driver probes, target enumeration, and build commands run
        with this view, so a ``PATH`` the process changes mid-run cannot make
        one step disagree with the next. ``None`` resolves the live process
        environment, which keeps a direct caller working.
    environment_home
        Home directory the child's tool directories are added beneath.
        ``None`` uses the ``HOME`` the supplied environment names.

    """

    always_fetch: bool
    max_out: int
    config: Config = dataclasses.field(default_factory=Config)
    compush: bool = False
    build_driver: str = "auto"
    netsuke_bin: str = "netsuke"
    make_bin: str = "make"
    min_free_mb: int = DEFAULT_MIN_FREE_MB
    temp_dirs: tuple[Path, ...] = ()
    build_temp_dir: Path | None = None
    environ: cabc.Mapping[str, str] | None = None
    environment_home: Path | None = None
