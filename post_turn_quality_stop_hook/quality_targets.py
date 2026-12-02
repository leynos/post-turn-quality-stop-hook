"""Detect change categories and select the build targets they request.

This unit answers *what could run*: it maps changed files to categories, reads
the driver's declared targets through the stage's enumerator, and resolves the
requested targets into the present, skipped, and grouped lists an evaluation
executes. It never runs a build group: that belongs to
:mod:`post_turn_quality_stop_hook.quality_execution`, so a selection can be
tested without a subprocess.

``netsuke generate`` is itself a blocking command, so the one command this unit
runs is reported through :mod:`post_turn_quality_stop_hook.observation` with the
status the enumerator carried. A Makefile read runs no command and records
none.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook import observation
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.quality_policy import (
    CODE_CATS,
    MD_CATS,
    dedup_preserve_order,
    detect_categories,
    targets_for_categories,
)
from post_turn_quality_stop_hook.state import CategorySelection, TargetSelection

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.driver import TargetEnumeration
    from post_turn_quality_stop_hook.quality_stage import QualityStage


def select_categories(changed_files: cabc.Iterable[str]) -> CategorySelection:
    """Detect change categories and the build targets they request.

    Parameters
    ----------
    changed_files
        Files changed relative to the diff base.

    Returns
    -------
    CategorySelection
        Detected categories and their requested targets.

    """
    categories = frozenset(detect_categories(changed_files))
    # Expand each group once here, rather than once per consumer. The combined
    # list is the order-preserving deduplication of code then Markdown, which
    # is the order ``targets_for_categories`` produced.
    code_targets = tuple(targets_for_categories(categories, include=CODE_CATS))
    markdown_targets = tuple(targets_for_categories(categories, include=MD_CATS))
    return CategorySelection(
        categories=categories,
        targets_requested=tuple(
            dedup_preserve_order([*code_targets, *markdown_targets])
        ),
        code_targets=code_targets,
        markdown_targets=markdown_targets,
    )


def _enumerate_targets(stage: QualityStage) -> TargetEnumeration:
    """Read the driver's declared targets, reporting a blocking invocation.

    ``netsuke generate`` is a blocking subprocess. The executable can come from
    ``POST_TURN_NETSUKE_BIN``, so the record names the driver instead and keeps
    the environment-derived path out of it. A make manifest is parsed without
    running a command, so it produces no command record.

    The finish record carries the status the enumeration actually observed,
    which is the child's own status or the shared launch-failure value when no
    child started.
    """
    observer = stage.observer
    token = None
    if observer is not None and stage.driver.name == "netsuke":
        token = observation.start_command(
            observer, "targets", f"{stage.driver.name} generate", []
        )
    enumeration = stage.enumerate_targets(stage.repo, stage.driver)
    if observer is not None and token is not None:
        observation.finish_command(observer, token, enumeration.recorded_exit_status)
    return enumeration


def _group_targets(
    selection: CategorySelection,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the code and Markdown targets the selection requests.

    A selection built by :func:`select_categories` already carries both groups,
    expanded once. A caller that constructs ``CategorySelection`` directly
    keeps the previous behaviour: the groups are expanded here, once for each
    group, from the categories. That fallback deliberately treats an empty
    pair as "not provided"; a selection that requests nothing needs no targets
    from either group.
    """
    if selection.code_targets or selection.markdown_targets:
        return selection.code_targets, selection.markdown_targets
    return (
        tuple(targets_for_categories(selection.categories, include=CODE_CATS)),
        tuple(targets_for_categories(selection.categories, include=MD_CATS)),
    )


@dataclasses.dataclass(slots=True, frozen=True)
class TargetEnumerationOutcome:
    """The selection or failure from one target enumeration.

    Attributes
    ----------
    selection
        Present and skipped targets when the enumeration succeeded.
    error
        The enumeration failure when it did not.
    enumeration_launched
        Whether the enumerating command started. A failed Netsuke
        ``generate`` can still have changed the worktree.

    """

    selection: TargetSelection | None = None
    error: HookError | None = None
    enumeration_launched: bool = False


def enumerate_quality_targets(
    stage: QualityStage, selection: CategorySelection
) -> TargetEnumerationOutcome:
    """Enumerate declared targets and select the requested ones.

    Parameters
    ----------
    stage
        Repository, driver, limits, and the injected enumerator.
    selection
        Detected categories and requested targets.

    Returns
    -------
    TargetEnumerationOutcome
        Present and missing targets or an enumeration failure, together with
        whether the enumeration command launched.

    """
    enumeration = _enumerate_targets(stage)
    launched = enumeration.launched
    match enumeration.available:
        case HookError() as error:
            return TargetEnumerationOutcome(error=error, enumeration_launched=launched)
        case available:
            # The selection already holds the combined request list, so
            # filtering it avoids expanding the category lists a third time.
            present = [
                target for target in selection.targets_requested if target in available
            ]
            code_requested, markdown_requested = _group_targets(selection)
            return TargetEnumerationOutcome(
                selection=TargetSelection(
                    targets_requested=selection.targets_requested,
                    targets_present=tuple(present),
                    targets_skipped=tuple(
                        target
                        for target in selection.targets_requested
                        if target not in available
                    ),
                    code_targets=tuple(
                        target for target in code_requested if target in available
                    ),
                    markdown_targets=tuple(
                        target for target in markdown_requested if target in available
                    ),
                    # Keep the whole enumeration for the record. ``targets_present``
                    # stays the requested subset the run selects and executes; a
                    # code-only change would otherwise report a declared ``release``
                    # target as unavailable.
                    targets_available=tuple(sorted(available)),
                    enumeration_launched=launched,
                ),
                enumeration_launched=launched,
            )
