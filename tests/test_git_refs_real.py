"""Exercise ref-management helpers against real Git repositories.

The helpers interpret Git's exit codes, so a fabricated result proves only that
the branch was written as intended. These tests use a bare "remote" and a clone
to observe what Git actually reports for an existing ref, a missing ref, a
detached HEAD, and an unknown commit. Every command is local; no network
transport is involved.

A nonexistent branch is worth calling out: ``git fetch`` fails before a
tracking ref can be left behind. The ``still missing after fetch`` path is
reached only when a fetch succeeds but its refspec does not update the
tracking ref, which the restricted-refspec test constructs deliberately.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import typing as typ

import pytest

from post_turn_quality_stop_hook import git as git_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

# ``subprocess`` runs Git as real child processes. Every call passes an argv
# list with no shell, and every argument comes from test code.
import subprocess  # ruff:ignore[suspicious-subprocess-import]

_GIT = shutil.which("git")
if _GIT is None:
    pytest.skip("git is required for real ref tests", allow_module_level=True)
GIT: str = _GIT


@dataclasses.dataclass(frozen=True, slots=True)
class Refs:
    """Paths and commits of a bare remote, its work clone, and a fresh clone."""

    remote: Path
    work: Path
    clone: Path
    main_commit: str
    feature_commit: str


@pytest.fixture(autouse=True)
def _isolated_git_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real Git commands away from the developer's configuration.

    The production ``run`` inherits this process's environment, so every
    ``GIT_*`` variable is cleared before the test's own values are set. The
    locale is pinned so a translated Git cannot change the diagnostics the
    tests inspect, and the ceiling stops repository discovery from escaping
    the temporary tree. The ignored system and global configuration make each
    command independent of the host.
    """
    for key in list(os.environ):
        if key.startswith(("GIT_", "LC_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")


def _git(repo: Path, *args: str) -> str:
    """Run Git in ``repo`` and return its stripped standard output."""
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
        [GIT, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    return completed.stdout.strip()


@pytest.fixture
def refs(tmp_path: Path) -> Refs:
    """Build a bare remote with main and feature/x, then clone it."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "--quiet", "-b", "main", str(remote))

    work = tmp_path / "work"
    _git(tmp_path, "init", "--quiet", "-b", "main", str(work))
    (work / "file.txt").write_text("one\n", encoding="utf-8")
    _git(work, "add", "file.txt")
    _git(work, "commit", "--quiet", "-m", "one")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "push", "--quiet", "-u", "origin", "main")
    main_commit = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "--quiet", "-b", "feature/x")
    (work / "file.txt").write_text("two\n", encoding="utf-8")
    _git(work, "commit", "--quiet", "-am", "two")
    _git(work, "push", "--quiet", "-u", "origin", "feature/x")
    feature_commit = _git(work, "rev-parse", "HEAD")

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--quiet", str(remote), str(clone))
    return Refs(
        remote=remote,
        work=work,
        clone=clone,
        main_commit=main_commit,
        feature_commit=feature_commit,
    )


def _advance(work: Path, branch: str, content: str) -> str:
    """Commit new content on ``branch`` in the work clone and push it."""
    _git(work, "checkout", "--quiet", branch)
    (work / "file.txt").write_text(content, encoding="utf-8")
    _git(work, "commit", "--quiet", "-am", content.strip())
    _git(work, "push", "--quiet", "origin", branch)
    return _git(work, "rev-parse", "HEAD")


def _outside_repository(tmp_path: Path) -> Path:
    """Create a directory that is not inside any Git repository."""
    outside = tmp_path / "outside"
    outside.mkdir()
    return outside


class TestRefExistsRealGit:
    """``ref_exists`` against Git's own exit codes."""

    def test_an_existing_branch_ref_is_true(self, refs: Refs) -> None:
        """A local branch resolves with no error."""
        assert git_mod.ref_exists(refs.clone, "refs/heads/main") == (True, None)

    def test_an_existing_tracking_ref_is_true(self, refs: Refs) -> None:
        """A remote-tracking ref resolves with no error."""
        assert git_mod.ref_exists(refs.clone, "refs/remotes/origin/feature/x") == (
            True,
            None,
        )

    def test_a_missing_ref_is_false_without_an_error(self, refs: Refs) -> None:
        """Git's quiet exit one is an answer, not a failure."""
        assert git_mod.ref_exists(refs.clone, "refs/heads/missing") == (
            False,
            None,
        )

    def test_a_malformed_ref_is_false_without_an_error(self, refs: Refs) -> None:
        """``--quiet`` reports an invalid name exactly like an absent one."""
        assert git_mod.ref_exists(refs.clone, "refs/heads/bad..name") == (
            False,
            None,
        )

    def test_a_short_tracking_name_is_not_a_fully_qualified_ref(
        self, refs: Refs
    ) -> None:
        """``show-ref --verify`` needs the full ref name, unlike ``rev-parse``."""
        assert git_mod.ref_exists(refs.clone, "origin/main") == (False, None)

    def test_outside_a_repository_the_failure_is_reported(self, tmp_path: Path) -> None:
        """A command Git could not answer with is an error, not a missing ref."""
        exists, err = git_mod.ref_exists(
            _outside_repository(tmp_path), "refs/heads/main"
        )
        assert exists is False
        assert err is not None
        assert err.operation == "ref_exists"
        assert str(err)


class TestVerifyRefRealGit:
    """``verify_ref`` against resolvable, missing, and short refs."""

    def test_a_full_ref_resolves(self, refs: Refs) -> None:
        """A fully qualified branch ref is resolvable."""
        assert git_mod.verify_ref(refs.clone, "refs/heads/main") == (True, None)

    def test_a_short_ref_resolves(self, refs: Refs) -> None:
        """``rev-parse --verify`` accepts a ref name Git can disambiguate."""
        assert git_mod.verify_ref(refs.clone, "main") == (True, None)

    def test_a_short_tracking_ref_resolves(self, refs: Refs) -> None:
        """A tracking-branch shorthand resolves where ``show-ref`` rejects it."""
        assert git_mod.verify_ref(refs.clone, "origin/main") == (True, None)

    def test_a_missing_ref_names_the_ref(self, refs: Refs) -> None:
        """A missing ref is reported without leaking Git's own output."""
        ok, err = git_mod.verify_ref(refs.clone, "refs/heads/missing")
        assert ok is False
        assert err is not None
        assert err.operation == "verify_ref"
        assert str(err) == "Cannot resolve refs/heads/missing"

    def test_a_malformed_ref_names_the_ref(self, refs: Refs) -> None:
        """An invalid ref name is unresolvable and names itself in the error."""
        ok, err = git_mod.verify_ref(refs.clone, "bad..ref")
        assert ok is False
        assert err is not None
        assert str(err) == "Cannot resolve bad..ref"


class TestCurrentBranchRealGit:
    """``current_branch`` against named, detached, and outside-repository cases."""

    def test_a_named_branch_is_returned(self, refs: Refs) -> None:
        """The checked-out branch is reported without an error."""
        _git(refs.clone, "checkout", "--quiet", "-b", "topic")
        assert git_mod.current_branch(refs.clone) == ("topic", None)

    def test_a_detached_head_is_not_an_error(self, refs: Refs) -> None:
        """A detached HEAD exits zero with no name, which is not a failure."""
        _git(refs.clone, "checkout", "--quiet", "--detach", refs.main_commit)
        assert git_mod.current_branch(refs.clone) == (None, None)

    def test_outside_a_repository_the_failure_is_reported(self, tmp_path: Path) -> None:
        """Git's diagnostic becomes the failure message."""
        branch, err = git_mod.current_branch(_outside_repository(tmp_path))
        assert branch is None
        assert err is not None
        assert err.operation == "current_branch"
        assert str(err).startswith("git branch --show-current failed: ")
        assert str(err) != "git branch --show-current failed: "


class TestRemoteUrlRealGit:
    """``remote_url`` against configured and missing remotes."""

    def test_a_configured_remote_returns_its_url(self, refs: Refs) -> None:
        """The clone's origin URL is the bare remote it came from."""
        assert git_mod.remote_url(refs.clone, "origin") == (str(refs.remote), None)

    def test_a_missing_remote_reports_the_failure(self, refs: Refs) -> None:
        """Git's "No such remote" diagnostic becomes the failure message."""
        url, err = git_mod.remote_url(refs.clone, "missing")
        assert url is None
        assert err is not None
        assert err.operation == "remote_url"
        assert str(err).startswith("git remote get-url missing failed: ")
        assert str(err) != "git remote get-url missing failed: "


class TestIsAncestorRealGit:
    """``is_ancestor`` against Git's tri-state answer."""

    def test_a_parent_commit_is_an_ancestor(self, refs: Refs) -> None:
        """Main's head is an ancestor of the feature branch."""
        assert git_mod.is_ancestor(
            refs.clone, refs.main_commit, refs.feature_commit
        ) == (True, None)

    def test_a_child_commit_is_not_an_ancestor(self, refs: Refs) -> None:
        """The feature commit is not an ancestor of main's head."""
        assert git_mod.is_ancestor(
            refs.clone, refs.feature_commit, refs.main_commit
        ) == (False, None)

    def test_divergent_branches_are_not_ancestors(self, refs: Refs) -> None:
        """Sibling commits share a parent but neither descends from the other."""
        _git(refs.clone, "checkout", "--quiet", "-b", "divergent", refs.main_commit)
        (refs.clone / "file.txt").write_text("divergent\n", encoding="utf-8")
        _git(refs.clone, "commit", "--quiet", "-am", "divergent")
        divergent = _git(refs.clone, "rev-parse", "HEAD")

        assert git_mod.is_ancestor(refs.clone, refs.feature_commit, divergent) == (
            False,
            None,
        )
        assert git_mod.is_ancestor(refs.clone, divergent, refs.feature_commit) == (
            False,
            None,
        )

    def test_an_unknown_commit_is_undetermined(self, refs: Refs) -> None:
        """Git's fatal error is unknown, never a definite negative answer."""
        ancestor, err = git_mod.is_ancestor(refs.clone, "deadbeef" * 5, "HEAD")
        assert ancestor is None
        assert err is not None
        assert err.operation == "is_ancestor"
        assert str(err).startswith("git merge-base --is-ancestor failed: ")


class TestFetchRemoteBranchRealGit:
    """``fetch_remote_branch`` against a local bare remote."""

    def test_a_branch_is_fetched_and_its_tracking_ref_updated(self, refs: Refs) -> None:
        """A successful fetch updates refs/remotes/origin/<branch>."""
        new_head = _advance(refs.work, "feature/x", "three\n")

        ok, err = git_mod.fetch_remote_branch(refs.clone, "origin", "feature/x")

        assert (ok, err) == (True, None)
        assert (
            _git(refs.clone, "rev-parse", "refs/remotes/origin/feature/x") == new_head
        )

    def test_a_missing_branch_reports_the_fetch_failure(self, refs: Refs) -> None:
        """Git rejects a branch the remote does not have."""
        ok, err = git_mod.fetch_remote_branch(refs.clone, "origin", "missing")
        assert ok is False
        assert err is not None
        assert err.operation == "fetch_remote_branch"
        assert str(err).startswith("git fetch origin missing failed: ")


class TestEnsureRemoteBranchRefRealGit:
    """``ensure_remote_branch_ref`` against fetch-on-demand and its failures."""

    def test_an_existing_tracking_ref_is_not_fetched(self, refs: Refs) -> None:
        """An on-demand check answers without contacting the remote.

        The remote is pointed at a path that does not exist, so a fetch would
        fail; the call succeeds only because no fetch is attempted.
        """
        _git(
            refs.clone,
            "remote",
            "set-url",
            "origin",
            str(refs.remote.with_name("gone.git")),
        )

        assert git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "main", always_fetch=False
        ) == (True, None, False)

    def test_a_missing_tracking_ref_is_fetched_on_demand(self, refs: Refs) -> None:
        """Deleting the tracking ref makes the helper fetch it back."""
        tracking_ref = "refs/remotes/origin/feature/x"
        _git(refs.clone, "update-ref", "-d", tracking_ref)
        assert git_mod.ref_exists(refs.clone, tracking_ref) == (False, None)

        ok, err, fetched = git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "feature/x", always_fetch=False
        )

        assert (ok, err, fetched) == (True, None, True)
        assert git_mod.ref_exists(refs.clone, tracking_ref) == (True, None)

    def test_always_fetch_refreshes_an_existing_tracking_ref(self, refs: Refs) -> None:
        """A forced fetch moves the tracking ref to the remote's new head."""
        new_head = _advance(refs.work, "feature/x", "three\n")

        ok, err, fetched = git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "feature/x", always_fetch=True
        )

        assert (ok, err, fetched) == (True, None, True)
        assert (
            _git(refs.clone, "rev-parse", "refs/remotes/origin/feature/x") == new_head
        )

    def test_a_branch_missing_from_the_remote_reports_the_fetch_failure(
        self, refs: Refs
    ) -> None:
        """A nonexistent branch fails at the fetch, not after it.

        ``git fetch`` exits non-zero before it can leave the tracking ref
        missing, so the fetch error is the answer; the "still missing after
        fetch" message belongs to a successful fetch that did not update it.
        """
        ok, err, fetched = git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "missing", always_fetch=False
        )

        assert ok is False
        assert fetched is False
        assert err is not None
        assert err.operation == "fetch_remote_branch"
        assert str(err).startswith("git fetch origin missing failed: ")

    def test_a_missing_branch_with_always_fetch_reports_no_completed_fetch(
        self, refs: Refs
    ) -> None:
        """A forced fetch of an absent branch still reports ``fetched=False``."""
        ok, err, fetched = git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "missing", always_fetch=True
        )

        assert (ok, fetched) == (False, False)
        assert err is not None
        assert err.operation == "fetch_remote_branch"

    def test_a_restricted_refspec_leaves_the_ref_missing_after_a_fetch(
        self, refs: Refs
    ) -> None:
        """A fetch can succeed without creating the requested tracking ref."""
        _git(refs.clone, "update-ref", "-d", "refs/remotes/origin/feature/x")
        _git(
            refs.clone,
            "config",
            "remote.origin.fetch",
            "+refs/heads/main:refs/remotes/origin/main",
        )

        ok, err, fetched = git_mod.ensure_remote_branch_ref(
            refs.clone, "origin", "feature/x", always_fetch=True
        )

        assert ok is False
        assert fetched is True
        assert err is not None
        assert err.operation == "ensure_remote_branch_ref"
        assert str(err) == "origin/feature/x still missing after fetch"


class TestEnsureBaseRefRealGit:
    """``ensure_base_ref`` against real local and remote-tracking bases."""

    def test_a_remote_tracking_base_is_already_available(self, refs: Refs) -> None:
        """An existing origin/main needs no fetch."""
        assert git_mod.ensure_base_ref(
            refs.clone, "origin/main", always_fetch=False
        ) == (True, None, False)

    def test_a_missing_tracking_base_is_fetched_on_demand(self, refs: Refs) -> None:
        """Deleting origin/main makes the helper fetch it back."""
        _git(refs.clone, "update-ref", "-d", "refs/remotes/origin/main")

        ok, err, fetched = git_mod.ensure_base_ref(
            refs.clone, "origin/main", always_fetch=False
        )

        assert (ok, err, fetched) == (True, None, True)
        assert git_mod.ref_exists(refs.clone, "refs/remotes/origin/main") == (
            True,
            None,
        )

    def test_a_local_base_is_verified_without_a_fetch(self, refs: Refs) -> None:
        """Even ``always_fetch`` cannot force a fetch for a local base.

        The remote is pointed at a missing path, so a fetch would fail; the
        call succeeds only because the local base takes the direct path.
        """
        _git(
            refs.clone,
            "remote",
            "set-url",
            "origin",
            str(refs.remote.with_name("gone.git")),
        )

        assert git_mod.ensure_base_ref(refs.clone, "main", always_fetch=True) == (
            True,
            None,
            False,
        )

    def test_an_unresolvable_local_base_reports_the_verification_error(
        self, refs: Refs
    ) -> None:
        """A missing local base names itself in the verification error."""
        ok, err, fetched = git_mod.ensure_base_ref(
            refs.clone, "missing", always_fetch=False
        )

        assert ok is False
        assert fetched is False
        assert err is not None
        assert err.operation == "verify_ref"
        assert str(err) == "Cannot resolve missing"

    def test_a_remote_branch_missing_from_the_remote_reports_the_fetch_failure(
        self, refs: Refs
    ) -> None:
        """A nonexistent remote branch fails at the fetch before verification."""
        ok, err, fetched = git_mod.ensure_base_ref(
            refs.clone, "origin/missing", always_fetch=False
        )

        assert ok is False
        assert fetched is False
        assert err is not None
        assert err.operation == "fetch_remote_branch"
        assert str(err).startswith("git fetch origin missing failed: ")

    def test_always_fetch_refreshes_the_remote_tracking_base(self, refs: Refs) -> None:
        """A forced fetch moves origin/main to the remote's new head."""
        new_head = _advance(refs.work, "main", "three\n")

        ok, err, fetched = git_mod.ensure_base_ref(
            refs.clone, "origin/main", always_fetch=True
        )

        assert (ok, err, fetched) == (True, None, True)
        assert _git(refs.clone, "rev-parse", "refs/remotes/origin/main") == new_head
