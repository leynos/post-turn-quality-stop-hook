"""Best-effort observation of repository facts for the decision log.

These facts exist only to explain a decision in the durable record, so a query
that cannot run must never change what the hook decides. The collection lives
in one place and reports through the observer boundary; when a Git query cannot
even start, the failure itself is reported as a bounded, path-free fact instead
of aborting the run or passing silently.

The queries arrive through :class:`RepositoryFactsSource`, a port the
composition root implements with the real Git plumbing. This module therefore
imports no Git module and no subprocess wrapper: it decides what to record and
when to withhold a value, and the adapter decides how each answer is read. A
test supplies a prepared source and needs no repository at all.

Every query reports its value together with a ``HookError`` when it could not
be answered, matching the branch-state port's shape. A failed fact is withheld
and the record names one bounded failure; nothing here changes the decision,
the exit code, or standard output.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.state import GitFacts

#: Fixed description of a repository observation that could not run. The
#: underlying ``OSError`` may carry a filesystem path, so only this text is
#: recorded. Reporting it keeps a diagnostic that used to be swallowed.
OBSERVATION_FAILED = "could not observe repository facts"


class RepositoryFactsSource(typ.Protocol):
    """Read the log-only facts one observation reports.

    Every method is a query that may fail: the value is ``None`` when the fact
    is unknown, never that it is ``False`` or empty, and the accompanying
    ``HookError`` says why. The observation treats an unknown answer as a
    reason to withhold that fact and reports one bounded failure, so a failed
    read cannot be mistaken for a negative result and its Git diagnostics never
    reach the durable record.
    """

    def current_branch(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return the checked-out branch, or ``None`` for a detached ``HEAD``."""
        ...

    def head_commit(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return the current ``HEAD`` commit, or ``None`` when unreadable."""
        ...

    def has_uncommitted_changes(
        self, repo: Path
    ) -> tuple[bool | None, HookError | None]:
        """Return whether the worktree is dirty, or ``None`` when unreadable."""
        ...

    def is_ahead_of_upstream(
        self, repo: Path, upstream_ref: str
    ) -> tuple[bool | None, HookError | None]:
        """Return whether ``HEAD`` is ahead of ``upstream_ref``, or ``None``."""
        ...


def _unpushed_for_checkout(  # source, checkout and record facts are distinct inputs.
    source: RepositoryFactsSource,
    repo: Path,
    branch: str | None,
    facts: GitFacts | None,
) -> tuple[bool | None, list[HookError]]:
    """Return whether ``HEAD`` is ahead of the snapshot's upstream.

    The upstream ref was captured for the branch recorded in ``facts``. If the
    checkout has since moved to another branch, comparing this ``HEAD`` with
    that upstream would count another branch's commits, so the answer is
    withheld rather than reported against the wrong branch. A snapshot taken
    on a detached ``HEAD`` has no upstream to compare, and the adapter applies
    the same liveness rule.

    Whether the checkout moved during the query is decided once, by
    :func:`_associated_checkout`, so the count and the published pair cannot
    disagree about which reads they describe.

    Returns
    -------
    tuple[bool | None, list[HookError]]
        The withheld-or-answered count, and every failure encountered while
        reading it. The caller records the failures once, as one bounded
        observation failure.

    """
    errors: list[HookError] = []
    if facts is None or facts.upstream_ref is None:
        return None, errors
    if facts.branch is not None and branch != facts.branch:
        return None, errors
    unpushed, error = source.is_ahead_of_upstream(repo, facts.upstream_ref)
    if error is not None:
        errors.append(error)
    return unpushed, errors


def _associated_checkout(
    source: RepositoryFactsSource,
    repo: Path,
    branch: str | None,
    head: str | None,
) -> tuple[bool, list[HookError]]:
    """Return whether ``branch`` and ``head`` still describe one checkout.

    The branch and ``HEAD`` are read by two separate Git queries, so a
    checkout that moves between them can pair one branch with another's
    commit. Reading both again and requiring the same pair makes that
    mismatch detectable. The pair is withheld when it cannot be associated,
    because a mixed pair is worse than none: a reader could otherwise join the
    record to the wrong branch or commit. The same reread also decides whether
    the unpushed count describes the checkout the record will name.

    Returns
    -------
    tuple[bool, list[HookError]]
        Whether the pair is safe to publish, and every failure the reread
        encountered. A failure means the pair could not be associated, so it is
        withheld.

    """
    errors: list[HookError] = []
    after_branch, branch_error = source.current_branch(repo)
    after_head, head_error = source.head_commit(repo)
    errors.extend(
        failure for failure in (branch_error, head_error) if failure is not None
    )
    if errors:
        return False, errors
    return (after_branch == branch and after_head == head), errors


def observe_repository_facts(  # ruff:ignore[too-many-parameters,too-many-positional-parameters,too-many-locals]  # observer, source, repository and record facts are distinct inputs, and each fact and its failure is a separate answer.
    observer: PipelineObserver,
    source: RepositoryFactsSource,
    repo: Path,
    base_ref: str,
    facts: GitFacts | None,
) -> None:
    """Query and report the best-effort repository facts for one run.

    Parameters
    ----------
    observer
        Receives the observed facts, or the bounded failure description.
    source
        Query port supplying each fact. The composition root supplies the real
        Git adapter; a test supplies a prepared one.
    repo
        Repository root path.
    base_ref
        Base ref the run compares against.
    facts
        Collected Git facts. The upstream ref is read from here rather than
        re-read from configuration.

    Notes
    -----
    A source reports each failed query as a value plus a ``HookError``, and
    starting a subprocess can still raise ``OSError``. Either failure is
    recorded as one bounded failure and execution continues: none of these
    facts participates in the hook's decision, and the error text never reaches
    the durable record.

    """
    # A no-op observer would discard every fact, so asking for them would only
    # add work to a run with logging disabled.
    if not observer.records_repository_facts():
        return
    errors: list[HookError] = []
    try:
        branch, branch_error = source.current_branch(repo)
        head, head_error = source.head_commit(repo)
        dirty, dirty_error = source.has_uncommitted_changes(repo)
        unpushed, unpushed_errors = _unpushed_for_checkout(source, repo, branch, facts)
        associated, association_errors = _associated_checkout(
            source, repo, branch, head
        )
        if not associated:
            # Withhold both fields rather than publish a mixed pair. The
            # unpushed count describes the same pair, so it is withheld too.
            branch = None
            head = None
            unpushed = None
        unpushed_errors = [*unpushed_errors, *association_errors]
    except OSError:
        observer.repository_observed({
            "repo_root": str(repo),
            "base_ref": base_ref,
            "error": OBSERVATION_FAILED,
        })
        return
    errors.extend(
        failure
        for failure in (branch_error, head_error, dirty_error)
        if failure is not None
    )
    errors.extend(unpushed_errors)
    # Query these again rather than reuse an earlier stage's facts: the
    # quality checks run between preparation and the branch-state gates, so
    # each caller needs the repository state at its own point in time. A failed
    # query leaves its value as ``None``, which a reader treats as withheld
    # rather than as a negative answer; the record names the failure once. A
    # branch and commit that could not be associated are both withheld, so the
    # record never pairs one branch with another's commit.
    fields: dict[str, object] = {
        "repo_root": str(repo),
        "branch": branch,
        "head": head,
        "base_ref": base_ref,
        "dirty": dirty,
        "unpushed": unpushed,
    }
    if errors:
        fields["error"] = OBSERVATION_FAILED
    observer.repository_observed(fields)
