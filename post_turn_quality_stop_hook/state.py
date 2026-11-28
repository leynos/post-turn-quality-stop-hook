"""Shared data structures for the stop hook.

Defines the hook reporting snapshot (HookState), immutable stage results
used by quality evaluation, preparation results (PreparationReady,
PreparationStop, PreparationBlock), runtime options (StopCheckOptions), and
shared constants.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.disk_space import (
    DEFAULT_MIN_FREE_MB,
    shows_disk_exhaustion,
)
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.git_facts import GitFacts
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
class HookState:
    """Reporting snapshot assembled by the stop hook.

    The pipeline builds a new snapshot from immutable stage results rather
    than mutating a shared state object. Collection fields are tuples or
    frozensets, so neither the snapshot nor its recorded results can be
    changed after assembly.

    Attributes
    ----------
    ok
        Whether the hook checks succeeded.
    base_ref
        Base ref used for comparison.
    base_commit
        Resolved merge-base commit.
    changed_files
        Files changed relative to the base commit.
    categories
        Detected change categories.
    build_driver
        Build driver selected to run quality targets.
    targets_requested
        Build targets requested based on change categories.
    targets_run
        Build targets executed.
    targets_skipped
        Requested targets that were not present for the selected driver.
    commands
        Executed commands and their outputs.
    fetched
        Whether a fetch was performed.
    error
        Error message when blocking.

    """

    ok: bool = True
    base_ref: str = "origin/main"
    base_commit: str | None = None
    changed_files: tuple[str, ...] = ()
    categories: frozenset[str] = frozenset()
    build_driver: str | None = None
    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_run: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    commands: tuple[CommandResult, ...] = ()
    fetched: bool = False
    error: str | None = None
    git_facts: GitFacts | None = None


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

    """

    state: HookState
    notice: str | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class QualityStop:
    """Quality evaluation was indeterminate and the stop must be allowed.

    Attributes
    ----------
    notice
        Operator-facing explanation written to stderr.

    """

    notice: str


@dataclasses.dataclass(slots=True, frozen=True)
class PreparationBlock:
    """Preparation failed and must be reported as a blocking response.

    Attributes
    ----------
    state
        Reporting snapshot carrying the failure.
    error
        Failure that blocked preparation.
    repo
        Repository root discovered before the failure, when available.

    """

    state: HookState
    error: HookError
    repo: Path | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class CategorySelection:
    """Detected change categories and the targets they request.

    Attributes
    ----------
    categories
        Category names detected in the changed-file list.
    targets_requested
        Build targets requested by those categories.

    """

    categories: frozenset[str] = frozenset()
    targets_requested: tuple[str, ...] = ()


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

    """

    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    code_targets: tuple[str, ...] = ()
    markdown_targets: tuple[str, ...] = ()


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

    """

    categories: frozenset[str] = frozenset()
    build_driver: str | None = None
    targets_requested: tuple[str, ...] = ()
    targets_present: tuple[str, ...] = ()
    targets_skipped: tuple[str, ...] = ()
    commands: tuple[CommandResult, ...] = ()
    error: HookError | None = None

    @property
    def failures(self) -> tuple[CommandResult | HookError, ...]:
        """Every recorded failure, with the evaluation error first.

        A failed group is one unit: the code and Markdown groups are separate
        commands, so a mixed failure means at least one group failed for a
        reason that is not disk exhaustion.
        """
        failures: list[CommandResult | HookError] = []
        if self.error is not None:
            failures.append(self.error)
        failures.extend(command for command in self.commands if command.exit_code != 0)
        return tuple(failures)

    @property
    def indeterminate(self) -> bool:
        """Whether every failure reports disk exhaustion.

        Disk exhaustion is not a verdict on the change: the agent cannot free
        space, so re-prompting it would loop. A run with no failures is not
        indeterminate, and one ordinary failure among exhausted ones keeps
        the ordinary failure's authority to block.
        """
        failures = self.failures
        return bool(failures) and all(
            _reports_disk_exhaustion(failure) for failure in failures
        )

    @property
    def blocked(self) -> bool:
        """Whether the evaluation must block the hook."""
        return bool(self.failures) and not self.indeterminate


def _reports_disk_exhaustion(failure: CommandResult | HookError) -> bool:
    """Return whether one recorded failure reports disk exhaustion.

    Command failures carry the adapter's classification, which was made
    before output truncation could hide the evidence. Enumeration failures
    have no captured stream, so their untruncated message is matched instead.
    """
    if isinstance(failure, HookError):
        return shows_disk_exhaustion(failure.message)
    return failure.disk_exhausted


@dataclasses.dataclass(slots=True, frozen=True)
class StopCheckOptions:
    """Runtime options for stop-hook checks.

    Attributes
    ----------
    always_fetch
        Whether to always fetch origin/main.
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
