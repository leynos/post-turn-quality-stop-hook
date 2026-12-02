"""Exercise the repository-operations port and its Git adapter.

The port is the only repository interface the pipeline and the uncommitted
gate receive. These tests pin two things the rest of the suite relies on: the
adapter asks the Git helper about the root it was constructed with, and each
answer keeps the helper's ``(value, error)`` shape. The real-repository cases
then check the documented meaning of the answers — sorted changed paths,
non-ignored untracked files, staged and unstaged work, and a clean tree that
answers ``False`` rather than ``None``.
"""

from __future__ import annotations

import typing as typ
from pathlib import Path
from unittest import mock

from hook_support import git_run
from observer_support import RecordingObserver

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook import preparation_git as preparation_mod
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.preparation_git import GitRepositoryPreparation
from post_turn_quality_stop_hook.repository_git import GitRepositoryOperations

REPO = Path("/fake/repo")


class _FetchReporter(typ.Protocol):
    """The fetch callbacks the Git adapter expects to receive."""

    def fetch_started(self) -> object:
        """Record that a fetch is about to run."""
        ...

    def fetch_finished(self, token: object, exit_code: int) -> None:
        """Record the fetch's exit status."""
        ...


class TestGitRepositoryOperationsDelegation:
    """The adapter binds the root and passes answers through unchanged."""

    def test_changed_paths_asks_about_the_bound_root(self) -> None:
        """The base commit is the only argument the adapter adds."""
        operations = GitRepositoryOperations(REPO)
        discovered = git_mod.ChangedFiles(changed=("b.py", "a.py"), untracked=("b.py",))
        with mock.patch.object(
            git_mod, "discover_changed_files", return_value=(discovered, None)
        ) as discover:
            paths, returned = operations.changed_paths_since("abc123")

        discover.assert_called_once_with(REPO, "abc123")
        assert paths is not None
        assert paths.changed == ("b.py", "a.py"), (
            f"expected the helper's order, got {paths.changed!r}"
        )
        assert paths.untracked == ("b.py",), (
            f"expected the untracked subset, got {paths.untracked!r}"
        )
        assert returned is None

    def test_changed_paths_preserves_a_failure(self) -> None:
        """An unreadable diff returns no paths and the same error object."""
        operations = GitRepositoryOperations(REPO)
        error = HookError("changed_files", "git diff failed")
        with mock.patch.object(
            git_mod, "discover_changed_files", return_value=(None, error)
        ):
            paths, returned = operations.changed_paths_since("abc123")

        assert paths is None, f"expected no paths, got {paths!r}"
        assert returned is error, "the helper's error must pass through unchanged"

    def test_uncommitted_work_asks_about_the_bound_root(self) -> None:
        """Dirtiness delegates with the bound root and no snapshot by default."""
        operations = GitRepositoryOperations(REPO)
        with mock.patch.object(
            git_mod, "has_uncommitted_changes", return_value=(True, None)
        ) as dirty:
            answer, error = operations.has_uncommitted_work()

        dirty.assert_called_once_with(REPO, untracked=None)
        assert answer is True
        assert error is None

    def test_uncommitted_work_forwards_the_untracked_snapshot(self) -> None:
        """A supplied discovery snapshot reaches the Git helper unchanged."""
        operations = GitRepositoryOperations(REPO)
        with mock.patch.object(
            git_mod, "has_uncommitted_changes", return_value=(False, None)
        ) as dirty:
            answer, error = operations.has_uncommitted_work(untracked=("new.py",))

        dirty.assert_called_once_with(REPO, untracked=("new.py",))
        assert answer is False
        assert error is None

    def test_uncommitted_work_keeps_unknown_distinct_from_clean(self) -> None:
        """An unreadable tree is ``None`` with its error, never ``False``."""
        operations = GitRepositoryOperations(REPO)
        error = HookError("has_uncommitted_changes", "git status failed")
        with mock.patch.object(
            git_mod, "has_uncommitted_changes", return_value=(None, error)
        ):
            answer, returned = operations.has_uncommitted_work()

        assert answer is None, f"expected an unknown answer, got {answer!r}"
        assert returned is error

    def test_current_branch_asks_about_the_bound_root(self) -> None:
        """The branch read delegates with the bound root."""
        operations = GitRepositoryOperations(REPO)
        with mock.patch.object(
            git_mod, "current_branch", return_value=("feature", None)
        ) as branch:
            name, error = operations.current_branch()

        branch.assert_called_once_with(REPO)
        assert name == "feature"
        assert error is None

    def test_current_branch_preserves_a_detached_head(self) -> None:
        """A detached ``HEAD`` stays ``None`` with no error."""
        operations = GitRepositoryOperations(REPO)
        with mock.patch.object(git_mod, "current_branch", return_value=(None, None)):
            name, error = operations.current_branch()

        assert name is None
        assert error is None


class TestGitRepositoryOperationsAgainstAWorktree:
    """The adapter's answers describe a real feature-branch checkout.

    The ``repo`` fixture commits ``README.md`` and ``Makefile``, then commits
    ``src/foo.py``, and checks out ``feature``. Comparing with ``HEAD~1``
    therefore always has one committed path to report, which keeps each case
    focused on the work it adds.
    """

    def test_clean_tree_reports_only_the_committed_change(self, repo: Path) -> None:
        """A clean checkout has the committed path and no uncommitted work."""
        operations = GitRepositoryOperations(repo)

        paths, path_error = operations.changed_paths_since("HEAD~1")
        dirty, dirty_error = operations.has_uncommitted_work()
        branch, branch_error = operations.current_branch()

        assert path_error is None
        assert paths is not None
        assert paths.changed == ("src/foo.py",), (
            f"expected only the commit, got {paths.changed!r}"
        )
        assert paths.untracked == (), (
            f"expected no untracked work, got {paths.untracked!r}"
        )
        assert dirty_error is None
        assert dirty is False, "a clean tree must answer False, not None"
        assert branch_error is None
        assert branch == "feature"

    def test_untracked_work_is_reported(self, repo: Path) -> None:
        """A non-ignored untracked file is changed work and makes the tree dirty."""
        (repo / "notes.txt").write_text("draft\n", encoding="utf-8")
        operations = GitRepositoryOperations(repo)

        paths, path_error = operations.changed_paths_since("HEAD~1")
        dirty, dirty_error = operations.has_uncommitted_work()

        assert path_error is None
        assert paths is not None
        assert paths.changed == ("notes.txt", "src/foo.py"), (
            f"expected the untracked file in sorted order, got {paths.changed!r}"
        )
        assert paths.untracked == ("notes.txt",), (
            f"expected the untracked subset, got {paths.untracked!r}"
        )
        assert dirty_error is None
        assert dirty is True

    def test_staged_work_is_reported(self, repo: Path) -> None:
        """A staged addition is changed work and makes the tree dirty."""
        (repo / "staged.txt").write_text("ready\n", encoding="utf-8")
        git_run(repo, "add", "staged.txt")
        operations = GitRepositoryOperations(repo)

        paths, path_error = operations.changed_paths_since("HEAD~1")
        dirty, dirty_error = operations.has_uncommitted_work()

        assert path_error is None
        assert paths is not None
        assert paths.changed == ("src/foo.py", "staged.txt"), (
            f"expected the staged file in sorted order, got {paths.changed!r}"
        )
        assert paths.untracked == (), (
            f"a staged file is tracked, got {paths.untracked!r}"
        )
        assert dirty_error is None
        assert dirty is True

    def test_modified_tracked_work_is_reported(self, repo: Path) -> None:
        """An unstaged edit to a tracked file is changed work and dirty."""
        (repo / "README.md").write_text("# changed\n", encoding="utf-8")
        operations = GitRepositoryOperations(repo)

        paths, path_error = operations.changed_paths_since("HEAD~1")
        dirty, dirty_error = operations.has_uncommitted_work()

        assert path_error is None
        assert paths is not None
        assert paths.changed == ("README.md", "src/foo.py"), (
            f"expected the edited file in sorted order, got {paths.changed!r}"
        )
        assert paths.untracked == (), (
            f"an edit is tracked work, got {paths.untracked!r}"
        )
        assert dirty_error is None
        assert dirty is True

    def test_ignored_work_is_not_reported(self, repo: Path) -> None:
        """An ignored file is absent from the paths and does not dirty the tree."""
        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        git_run(repo, "add", ".gitignore")
        git_run(repo, "commit", "-q", "-m", "ignore generated output")
        (repo / "ignored.txt").write_text("generated\n", encoding="utf-8")
        operations = GitRepositoryOperations(repo)

        # The ignore-rule commit moved the established base one commit back, so
        # ``HEAD~2`` is still the commit before ``src/foo.py``.
        paths, path_error = operations.changed_paths_since("HEAD~2")
        dirty, dirty_error = operations.has_uncommitted_work()

        assert path_error is None
        assert paths is not None
        assert paths.changed == (".gitignore", "src/foo.py"), (
            f"expected the committed ignore rule only, got {paths.changed!r}"
        )
        assert paths.untracked == (), (
            f"an ignored file is not untracked work, got {paths.untracked!r}"
        )
        assert dirty_error is None
        assert dirty is False, "an ignored file must not make the tree dirty"


class TestGitRepositoryPreparationDelegation:
    """The preparation adapter asks the Git helpers about the resolved root."""

    def test_git_availability_uses_the_process_probe(self) -> None:
        """The executable probe is the one the process layer answers."""
        preparation = GitRepositoryPreparation(RecordingObserver())
        with mock.patch.object(
            preparation_mod, "is_executable_available", return_value=True
        ) as available:
            assert preparation.git_available() is True

        available.assert_called_once_with("git")

    def test_the_root_is_resolved_through_the_git_adapter(self) -> None:
        """Root discovery asks Git about the start directory."""
        preparation = GitRepositoryPreparation(RecordingObserver())
        with mock.patch.object(
            git_mod, "repo_root", return_value=(REPO, None)
        ) as repo_root:
            root, error = preparation.repository_root(Path("/start"))

        repo_root.assert_called_once_with(Path("/start"))
        assert root == REPO
        assert error is None

    def test_facts_and_merge_base_delegate_with_the_root(self) -> None:
        """The fact collection and merge base are the Git helpers' own."""
        preparation = GitRepositoryPreparation(RecordingObserver())
        with (
            mock.patch.object(
                git_mod, "merge_base", return_value=("abc123", None)
            ) as merge_base,
        ):
            commit, error = preparation.merge_base(REPO, "origin/main")

        merge_base.assert_called_once_with(REPO, "origin/main")
        assert commit == "abc123"
        assert error is None

    def test_the_base_ref_fetch_is_reported_through_the_run_observer(self) -> None:
        """A fetch the adapter runs reaches the observer it was built with.

        The observer wiring lives in the adapter, so the pipeline neither names
        the concrete Git helper nor builds a fetch reporter of its own.
        """
        observer = RecordingObserver()
        preparation = GitRepositoryPreparation(observer)

        def _ensure_base_ref(
            _repo: Path,
            _base_ref: str,
            *,
            always_fetch: bool,
            primary_remote: str,
            observer: object,
        ) -> tuple[bool, HookError | None, bool]:
            """Report one fetch through the observer the adapter supplied."""
            assert always_fetch is True
            assert primary_remote == "origin"
            reporter = typ.cast("_FetchReporter", observer)
            token = reporter.fetch_started()
            reporter.fetch_finished(token, 0)
            return True, None, True

        with mock.patch.object(
            git_mod, "ensure_base_ref", side_effect=_ensure_base_ref
        ) as ensure:
            ok, error, fetched = preparation.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=True,
                primary_remote="origin",
            )

        assert ok is True
        assert error is None
        assert fetched is True
        assert ensure.call_args.kwargs["primary_remote"] == "origin"
        assert observer.started_commands == [("fetch", "git fetch", ())], (
            "the base-ref fetch must be reported as a command the run records"
        )
        assert observer.finished_commands == [("fetch", 0)], (
            "the fetch record must carry the status the fetch returned"
        )
