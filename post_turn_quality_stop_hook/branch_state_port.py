"""Domain-facing ports the branch-state and pull-request gates decide from.

The gates in :mod:`.branch_gates` import this module only. A branch-state port
supplies the Git questions the gates ask, which keeps the decision path free of
the Git adapter, and the pull-request lookup and build-target enumerator arrive
as callables bound at the composition root. A test therefore decides every gate
from prepared answers, with no Git, GitHub, subprocess, or template rendering.

The types here carry no transport behaviour. ``GitBranchState`` in
:mod:`.branch_state_git` is the production implementation, bound to the root
preparation resolved, and the entry point is the only place that builds it.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.driver import BuildDriver
    from post_turn_quality_stop_hook.fetch_port import FetchReporter
    from post_turn_quality_stop_hook.pull_request import PullRequestSummary

#: Declared build-target names, or the failure that prevented reading them.
#: The rebase gate needs only this much of an enumeration: whether a
#: ``typecheck`` target exists, and what went wrong when the read failed.
TargetAvailability = frozenset[str] | HookError


class BranchState(typ.Protocol):
    """The Git branch-state questions the gates ask, as one port.

    Every method mirrors the Git adapter's answer shape: a value, or ``None``
    with a :class:`~.errors.HookError` when the question could not be answered.
    A gate reads those answers and never imports the adapter that produced
    them.

    The implementation binds the repository root when it is constructed, so no
    method takes a repository path. That matches
    :class:`~.repository_port.RepositoryOperations`: every port a gate receives
    answers about the checkout this invocation examines, and the composition
    root decides which checkout that is.

    Each tuple position is part of the contract, and the gates rely on the
    distinctions between them. The two-element answers put the value first and
    the :class:`~.errors.HookError` second. A ``None`` value with no error is a
    definite negative answer, and a ``None`` value with an error means the
    question could not be answered at all; a gate must not treat the two alike.
    In particular, :meth:`current_branch` answering ``(None, None)`` is a
    detached ``HEAD``, which is a real state of the checkout, whereas
    ``(None, HookError(...))`` means the branch could not be read. Likewise
    :meth:`is_ancestor` answering ``(False, None)`` is a Git-confirmed "not an
    ancestor", which the rebase gate may treat as a pass, whereas
    ``(None, HookError(...))`` means Git never answered and the gate must
    record a skip.
    """

    def current_branch(self) -> tuple[str | None, HookError | None]:
        """Return the checked-out branch.

        Returns
        -------
        tuple[str | None, HookError | None]
            ``(branch, None)`` for a checked-out branch; ``(None, None)`` for a
            detached ``HEAD``, which is a definite answer; ``(None, error)``
            when the branch could not be read.

        """
        ...

    def head_commit(self) -> tuple[str | None, HookError | None]:
        """Return the commit ``HEAD`` names.

        Returns
        -------
        tuple[str | None, HookError | None]
            ``(commit, None)`` on success and ``(None, error)`` otherwise. A
            repository on an unborn branch has no commit for ``HEAD`` to name,
            so that case is an error too: no caller has a use for a benign
            ``None`` commit, and reporting one would let a gate read an
            unresolved checkout as an empty history.

        """
        ...

    def ensure_remote_branch_ref(  # mirrors the Git helper the port exposes.
        self,
        remote: str,
        branch: str,
        *,
        always_fetch: bool,
        observer: FetchReporter | None = None,
    ) -> tuple[bool, HookError | None, bool]:
        """Ensure ``refs/remotes/<remote>/<branch>`` exists, fetching if asked.

        Returns
        -------
        tuple[bool, HookError | None, bool]
            ``ok``, the failure, and whether a fetch completed. ``ok`` is
            ``True`` only when the ref is known to exist after the operation,
            so a failed or unstarted fetch is answered with
            ``(False, error, ...)`` because the ref is then unreadable. The
            third value is ``True`` only for a fetch that ran and succeeded.
            ``always_fetch`` requests a fetch but does not guarantee one: a
            requested fetch that fails or cannot launch leaves the third value
            ``False``. With on-demand fetching the value becomes ``True`` only
            after a successful fetch, so ``(True, None, False)`` for an
            already-present ref is normal.

        """
        ...

    def merge_base(
        self, ref: str, *, commit: str = "HEAD"
    ) -> tuple[str | None, HookError | None]:
        """Return the merge base of ``ref`` and ``commit``.

        Returns
        -------
        tuple[str | None, HookError | None]
            ``(merge_base_commit, None)`` on success and ``(None, error)`` when
            no merge base exists or the query failed. The two cases are not
            distinguished: an unrelated history is reported as a failure, and
            a caller treats it as an undetermined comparison.

        """
        ...

    def is_ancestor(
        self, ancestor: str, descendant: str
    ) -> tuple[bool | None, HookError | None]:
        """Return whether one commit is an ancestor of another.

        Returns
        -------
        tuple[bool | None, HookError | None]
            ``(True, None)`` when ``ancestor`` is an ancestor, ``(False,
            None)`` when Git confirmed it is not, and ``(None, error)`` when
            the comparison could not run. A negative answer is evidence; a
            missing answer is not, and a gate must not report a verified
            result from it.

        """
        ...

    def upstream_ref(self) -> tuple[str | None, HookError | None]:
        """Return the checked-out branch's configured upstream ref.

        Returns
        -------
        tuple[str | None, HookError | None]
            ``(ref, None)`` for a branch with an upstream, ``(None, None)`` for
            a detached HEAD or a branch without one, and ``(None, error)``
            when the answer could not be read. The gate needs the live answer
            to prove that a snapshot's upstream still describes this checkout.

        """
        ...

    def remote_url(self, remote: str) -> tuple[str | None, HookError | None]:
        """Return the configured URL of ``remote``.

        Returns
        -------
        tuple[str | None, HookError | None]
            ``(url, None)`` on success and ``(None, error)`` when the remote
            has no URL or the query failed.

        """
        ...


class PullRequestLookup(typ.Protocol):
    """Locate the open pull request whose head is a branch.

    The implementation binds its own timeout, so the gate never reads a
    configuration value to perform the lookup.

    A single optional summary is the whole answer, so the port cannot separate
    "there is no open pull request" from "the lookup failed". The gate treats
    ``None`` as undetermined either way: it is never evidence that the base is
    not ahead, so a failed or absent lookup is a skip rather than a pass.
    """

    def __call__(self, remote_url: str, branch: str) -> PullRequestSummary | None:
        """Return the open pull request, or ``None`` when none can be read.

        Returns
        -------
        PullRequestSummary | None
            The first open pull request whose head is ``branch``, or ``None``
            when there is none, the remote URL cannot be parsed, no token is
            available, the lookup times out, or it fails.

        """
        ...


class BuildTargetEnumerator(typ.Protocol):
    """Read the build targets a driver declares.

    The rebase gate uses the result only to decide whether a ``typecheck``
    target exists and whether the read failed, so the port returns the
    availability rather than the full enumeration.

    The answer is a frozenset of declared names, which may be empty when the
    driver declares no targets, or the :class:`~.errors.HookError` that
    prevented the read. An empty set and a failure are different answers: the
    rebase hint is omitted in both cases, but only the failure is reported as
    a warning.
    """

    def __call__(self, repo: Path, driver: BuildDriver) -> TargetAvailability:
        """Return the declared targets, or the failure that prevented the read.

        Returns
        -------
        TargetAvailability
            ``frozenset`` of declared target names, possibly empty, or the
            :class:`~.errors.HookError` that prevented the read.

        """
        ...


@dataclasses.dataclass(slots=True, frozen=True)
class BranchGatePorts:
    """Adapters the branch-state gates receive from the composition root.

    Attributes
    ----------
    branch_state
        Git branch-state questions, bound to the resolved repository root.
    lookup_pull_request
        Open-pull-request lookup with its timeout already bound.
    enumerate_build_targets
        Declared build-target reader for the selected driver.

    """

    branch_state: BranchState
    lookup_pull_request: PullRequestLookup
    enumerate_build_targets: BuildTargetEnumerator
