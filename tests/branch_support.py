"""Prepared ports for branch-gate unit tests.

The gate module imports no adapter, so its tests supply every answer through
the ``BranchState`` port, the pull-request lookup callable, and the target
reader callable. These doubles keep the answers and the questions each gate
asked, so a test can assert both the decision and that an avoided step was
never consulted.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook.branch_state_port import BranchGatePorts
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.pull_request import PullRequestSummary

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.fetch_port import FetchReporter

#: The remote URL a PR lookup is expected to receive in these tests.
PR_REMOTE_URL = "https://github.com/o/r.git"


class FakeBranchState:
    """Answer the branch-state port from prepared values.

    Every answer is a plain attribute so a test states only what it cares
    about. The ``calls`` list names each question asked, which is how a test
    proves an avoided step (an ahead-of-upstream comparison, a fetch) was
    never consulted. Dirtiness is not asked here: the uncommitted gate takes
    the repository-operations port instead.
    """

    def __init__(  # ruff:ignore[too-many-parameters]  # each prepared answer is an independent input.
        self,
        *,
        branch: str | None = "feature",
        commit: str | None = "head",
        remote: str | None = PR_REMOTE_URL,
        merged: str | None = "local",
        ancestor: bool | None = False,
        fetch_ok: bool = True,
        branch_error: HookError | None = None,
        commit_error: HookError | None = None,
        merge_error: HookError | None = None,
        ancestor_error: HookError | None = None,
        remote_error: HookError | None = None,
        branches: list[str | None] | None = None,
        commits: list[str | None] | None = None,
        live_upstream_ref: str | None = "origin/main",
    ) -> None:
        """Store the answers and start the question log empty.

        ``branches`` and ``commits`` script successive answers, which lets a
        test model a checkout that moves between two reads. When omitted, every
        read returns the corresponding constant.
        """
        self.branch = branch
        self.live_upstream_ref = live_upstream_ref
        self._branches = iter(branches) if branches is not None else None
        self._commits = iter(commits) if commits is not None else None
        self.commit = commit
        self.remote = remote
        self.merged = merged
        self.ancestor = ancestor
        self.fetch_ok = fetch_ok
        self.branch_error = branch_error
        self.commit_error = commit_error
        self.merge_error = merge_error
        self.ancestor_error = ancestor_error
        self.remote_error = remote_error
        self.calls: list[str] = []
        #: The ref each ``merge_base`` question named, in call order. The
        #: ``calls`` log records the pinned commit, so this list is what proves
        #: which ref was compared.
        self.merge_base_refs: list[str] = []
        #: Every fetch request, so a test can pin the remote, branch, fetch
        #: policy and observer the gate supplied.
        self.fetch_requests: list[tuple[str, str, bool, FetchReporter | None]] = []
        #: Every ancestry question, so a test can pin both compared OIDs.
        self.is_ancestor_requests: list[tuple[str, str]] = []
        #: Every remote whose URL was requested, so a test can pin the name.
        self.remote_url_requests: list[str] = []

    def current_branch(self) -> tuple[str | None, HookError | None]:
        """Return the prepared branch answer, or the next scripted one."""
        self.calls.append("current_branch")
        if self._branches is not None:
            return next(self._branches), self.branch_error
        return self.branch, self.branch_error

    def head_commit(self) -> tuple[str | None, HookError | None]:
        """Return the prepared commit answer, or the next scripted one."""
        self.calls.append("head_commit")
        if self._commits is not None:
            return next(self._commits), self.commit_error
        return self.commit, self.commit_error

    def ensure_remote_branch_ref(  # mirrors the port it stands in for.
        self,
        remote: str,
        branch: str,
        *,
        always_fetch: bool,
        observer: FetchReporter | None = None,
    ) -> tuple[bool, HookError | None, bool]:
        """Return the prepared fetch answer and record the request."""
        self.calls.append("ensure_remote_branch_ref")
        self.fetch_requests.append((remote, branch, always_fetch, observer))
        error = None if self.fetch_ok else HookError("fetch", "offline")
        return self.fetch_ok, error, always_fetch

    def merge_base(
        self, ref: str, *, commit: str = "HEAD"
    ) -> tuple[str | None, HookError | None]:
        """Return the prepared merge base and record the ref and pinned commit."""
        self.merge_base_refs.append(ref)
        self.calls.append(f"merge_base:{commit}")
        return self.merged, self.merge_error

    def is_ancestor(
        self, ancestor: str, descendant: str
    ) -> tuple[bool | None, HookError | None]:
        """Return the prepared ancestry answer and record both OIDs."""
        self.calls.append("is_ancestor")
        self.is_ancestor_requests.append((ancestor, descendant))
        return self.ancestor, self.ancestor_error

    def remote_url(self, remote: str) -> tuple[str | None, HookError | None]:
        """Return the prepared remote URL and record the remote name."""
        self.calls.append("remote_url")
        self.remote_url_requests.append(remote)
        return self.remote, self.remote_error

    def upstream_ref(self) -> tuple[str | None, HookError | None]:
        """Return the prepared live upstream ref."""
        self.calls.append("upstream_ref")
        return self.live_upstream_ref, None


class FakePullRequestLookup:
    """Return a prepared pull request and record every lookup."""

    def __init__(self, summary: PullRequestSummary | None) -> None:
        """Serve ``summary`` and start the call log empty."""
        self._summary = summary
        self.calls: list[tuple[str, str]] = []

    def __call__(self, remote_url: str, branch: str) -> PullRequestSummary | None:
        """Record the lookup and return the prepared summary."""
        self.calls.append((remote_url, branch))
        return self._summary


class FakeTargetEnumerator:
    """Return a prepared target availability and record every read."""

    def __init__(self, available: frozenset[str] | HookError) -> None:
        """Serve ``available`` and start the call log empty."""
        self._available = available
        self.calls = 0
        #: The repository and driver each read named, so a test can pin the
        #: binding the gate received.
        self.requests: list[tuple[Path, object]] = []

    def __call__(self, repo: Path, driver: object) -> frozenset[str] | HookError:
        """Record the read and return the prepared availability."""
        self.calls += 1
        self.requests.append((repo, driver))
        return self._available


def gate_ports(
    branch_state: FakeBranchState | None = None,
    *,
    summary: PullRequestSummary | None = None,
    available: frozenset[str] | HookError | None = None,
) -> BranchGatePorts:
    """Build the ports a branch-gate unit test supplies."""
    return BranchGatePorts(
        branch_state=branch_state or FakeBranchState(),
        lookup_pull_request=FakePullRequestLookup(summary),
        enumerate_build_targets=FakeTargetEnumerator(
            frozenset() if available is None else available
        ),
    )


def pull_request(base_oid: str = "remote") -> PullRequestSummary:
    """Return the pull request the rebase tests expect to locate."""
    return PullRequestSummary(number=1, base_branch="main", base_oid=base_oid)
