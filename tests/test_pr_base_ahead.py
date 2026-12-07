"""Exercise the pull-request base comparison against real Git histories.

The gate decides from the branch-state port. These tests bind the production
Git adapter to a disposable repository, so the fetch, merge-base and ancestry
questions run against commits created at runtime with no network access.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ

import pytest

from post_turn_quality_stop_hook import branch_gates as branch_gates_mod
from post_turn_quality_stop_hook.branch_state_git import GitBranchState
from post_turn_quality_stop_hook.pull_request import PullRequestSummary
from post_turn_quality_stop_hook.state import GitFacts, HookState, StopCheckOptions

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.observer import CommandToken


@dataclasses.dataclass(slots=True, frozen=True)
class _Repositories:
    """A bare remote and the clones the scenarios advance independently."""

    remote: Path
    work: Path
    writer: Path


class _FixedLookup:
    """Return one prepared pull request and record every lookup request."""

    def __init__(self, base_oid: str) -> None:
        """Serve a pull request whose base is ``base_oid``."""
        self._base_oid = base_oid
        self.calls: list[tuple[str, str]] = []

    def __call__(self, remote_url: str, branch: str) -> PullRequestSummary | None:
        """Record the request and return the prepared summary."""
        self.calls.append((remote_url, branch))
        return PullRequestSummary(number=1, base_branch="main", base_oid=self._base_oid)


class _RecordingFetchReporter:
    """Record the fetch boundaries the comparison reports."""

    def __init__(self) -> None:
        """Start with no reported events."""
        self.events: list[tuple[str, int | None]] = []

    def fetch_started(self) -> CommandToken | None:
        """Record that the gate is about to fetch the base."""
        self.events.append(("started", None))
        return None

    def fetch_finished(self, token: CommandToken | None, exit_code: int) -> None:
        """Record the fetch's own exit code."""
        del token
        self.events.append(("finished", exit_code))


def _no_targets() -> frozenset[str]:
    """Return no declared build targets."""
    return frozenset()


def _require_git() -> str:
    """Return the Git executable, skipping the test when it is unavailable."""
    git_program = shutil.which("git")
    if git_program is None:
        pytest.skip("git is required for the base-comparison fixtures")
    return git_program


def _git(cwd: Path, *args: str) -> str:
    """Run one Git command in ``cwd`` and return stripped standard output."""
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
        [_require_git(), *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _git_with_input(cwd: Path, stdin: str, *args: str) -> str:
    """Run one Git command that reads ``stdin`` and return its output."""
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
        [_require_git(), *args],
        cwd=cwd,
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _make_repositories(root: Path) -> _Repositories:
    """Create a bare remote, a feature clone and a main-branch writer clone."""
    remote = root / "remote.git"
    _git(root, "init", "--bare", "-q", "-b", "main", str(remote))

    seed = root / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("# seed\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-q", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "origin", "main")

    work = root / "work"
    _git(root, "clone", "-q", str(remote), str(work))
    _git(work, "switch", "-q", "-c", "feature")
    (work / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(work, "add", "feature.txt")
    _git(work, "commit", "-q", "-m", "feature")

    writer = root / "writer"
    _git(root, "clone", "-q", str(remote), str(writer))
    return _Repositories(remote=remote, work=work, writer=writer)


def _advance_remote_main(repos: _Repositories) -> str:
    """Commit on the writer's main, push it, and return the new remote commit."""
    (repos.writer / "main.txt").write_text("main\n", encoding="utf-8")
    _git(repos.writer, "add", "main.txt")
    _git(repos.writer, "commit", "-q", "-m", "advance main")
    _git(repos.writer, "push", "-q", "origin", "main")
    return _git(repos.writer, "rev-parse", "HEAD")


def _decide(
    repos: _Repositories,
    base_oid: str,
    reporter: _RecordingFetchReporter,
) -> tuple[branch_gates_mod.PrRebaseDecision, _FixedLookup]:
    """Run the gate against the feature clone and return its decision."""
    facts = GitFacts(
        primary_remote="origin",
        upstream_ref=None,
        pr_base_local_ref=None,
        local_base_commit=None,
        three_way_merge_is_configured=False,
    )
    lookup = _FixedLookup(base_oid)
    decision = branch_gates_mod.pr_rebase_decision(
        HookState(git_facts=facts),
        StopCheckOptions(always_fetch=False, max_out=12000),
        branch_state=GitBranchState(repos.work),
        lookup_pr=lookup,
        enumerate_targets=_no_targets,
        fetch_observer=reporter,
    )
    return decision, lookup


@pytest.fixture(autouse=True)
def _isolated_git_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every Git command with a fixed identity and no host configuration.

    The checkout's own variables are removed so no command can be redirected
    at another repository, and the empty global configuration keeps the
    developer's signing, hooks and conflict settings out of the fixture.
    """
    home = tmp_path / "home"
    home.mkdir()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_EXEC_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in tuple(os.environ):
        if name.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2000-01-01T00:00:00 +0000")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00 +0000")


class TestPrBaseIsAhead:
    """Classify real histories the base comparison must accept or reject."""

    def test_an_equal_base_passes(self, tmp_path: Path) -> None:
        """A reported base already merged into the branch is not ahead."""
        repos = _make_repositories(tmp_path)
        base_oid = _git(repos.work, "rev-parse", "origin/main")
        reporter = _RecordingFetchReporter()

        decision, lookup = _decide(repos, base_oid, reporter)

        assert decision.decision.outcome == "pass"
        assert decision.decision.reason == "pull request base is not ahead"
        assert reporter.events == [("started", None), ("finished", 0)], (
            "the base fetch must run and be reported with its exit code"
        )
        assert lookup.calls == [(str(repos.remote), "feature")], (
            "the gate must look up the feature branch on the configured remote"
        )

    def test_a_stale_tracking_ref_does_not_change_the_reported_base(
        self, tmp_path: Path
    ) -> None:
        """The fetch may move the tracking ref; the comparison uses the reported OID."""
        repos = _make_repositories(tmp_path)
        reported = _git(repos.work, "rev-parse", "origin/main")
        _advance_remote_main(repos)
        assert _git(repos.work, "rev-parse", "origin/main") == reported, (
            "the tracking ref must be stale before the gate runs"
        )

        decision, _lookup = _decide(repos, reported, _RecordingFetchReporter())

        assert decision.decision.outcome == "pass", (
            "the branch already contains the reported base"
        )
        assert _git(repos.work, "rev-parse", "origin/main") != reported, (
            "the fetch must have advanced the tracking ref"
        )

    def test_a_base_ahead_of_the_branch_blocks(self, tmp_path: Path) -> None:
        """A fetched base with commits beyond the branch reports a rebase."""
        repos = _make_repositories(tmp_path)
        new_base = _advance_remote_main(repos)
        reporter = _RecordingFetchReporter()

        decision, _lookup = _decide(repos, new_base, reporter)

        assert decision.decision.outcome == "block"
        assert decision.decision.reason == "pull request base is ahead"
        assert reporter.events == [("started", None), ("finished", 0)]
        assert _git(repos.work, "rev-parse", "origin/main") == new_base, (
            "the fetch must bring the new base into the clone"
        )

    def test_an_unknown_base_commit_is_a_skip(self, tmp_path: Path) -> None:
        """A reported commit the fetch cannot supply leaves the gate undetermined."""
        repos = _make_repositories(tmp_path)
        reporter = _RecordingFetchReporter()

        decision, _lookup = _decide(repos, "f" * 40, reporter)

        assert decision.decision.outcome == "skip"
        assert (
            decision.decision.reason == "could not compute the pull request merge base"
        )
        assert reporter.events == [("started", None), ("finished", 0)], (
            "the successful fetch is still reported when the merge base fails"
        )

    def test_an_unrelated_base_history_is_a_skip(self, tmp_path: Path) -> None:
        """A base with no merge base at all is undetermined, never a pass."""
        repos = _make_repositories(tmp_path)
        empty_tree = _git_with_input(repos.work, "", "mktree")
        orphan = _git(repos.work, "commit-tree", empty_tree, "-m", "orphan")

        decision, _lookup = _decide(repos, orphan, _RecordingFetchReporter())

        assert decision.decision.outcome == "skip"
        assert (
            decision.decision.reason == "could not compute the pull request merge base"
        )

    def test_a_failed_fetch_is_a_skip(self, tmp_path: Path) -> None:
        """A failed refresh of an already fetched advanced base is a skip."""
        repos = _make_repositories(tmp_path)
        base_oid = _advance_remote_main(repos)
        _git(repos.work, "fetch", "-q", "origin", "main")
        assert _git(repos.work, "rev-parse", "origin/main") == base_oid, (
            "the advanced base must be fetched before the remote is broken"
        )
        missing = tmp_path / "missing.git"
        _git(repos.work, "remote", "set-url", "origin", str(missing))
        reporter = _RecordingFetchReporter()

        decision, _lookup = _decide(repos, base_oid, reporter)

        assert decision.decision.outcome == "skip"
        assert decision.decision.reason == "could not fetch the pull request base"
        assert [kind for kind, _exit_code in reporter.events] == [
            "started",
            "finished",
        ], "a launched fetch reports both boundaries even when it fails"
        exit_code = reporter.events[1][1]
        assert exit_code not in {None, 0}, (
            "the failed fetch must keep its own non-zero exit code"
        )
