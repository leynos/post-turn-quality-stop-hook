"""Exercise Git plumbing against real, isolated repositories."""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ

import pytest

from post_turn_quality_stop_hook import git as git_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Real Git behaviour
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _IsolatedRepository:
    """A real repository and the isolated environment that created it."""

    repo: Path
    env: dict[str, str]


def _run_isolated_git(cwd: Path, env: dict[str, str], *args: str) -> str:
    """Run one Git command in an isolated environment and return its stdout."""
    git_program = shutil.which("git")
    assert git_program is not None, "the fixture skips when Git is unavailable"
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
        [git_program, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def isolated_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _IsolatedRepository:
    """Create a repository with a bare origin and an isolated Git environment.

    The fixture isolates the process environment as well, because the adapter
    under test reads it: a developer's global configuration must not decide
    what these behavioural checks observe.
    """
    if shutil.which("git") is None:
        pytest.skip("git is required for repository fixtures")

    home = tmp_path / "home"
    home.mkdir()
    global_config = home / "gitconfig"
    global_config.write_text("", encoding="utf-8")

    for key in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))

    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })

    origin = tmp_path / "origin.git"
    _run_isolated_git(tmp_path, env, "init", "--bare", "--quiet", str(origin))

    repo = tmp_path / "repo"
    repo.mkdir()
    _run_isolated_git(repo, env, "init", "--quiet", "-b", "feature")
    _run_isolated_git(repo, env, "config", "user.name", "Test")
    _run_isolated_git(repo, env, "config", "user.email", "test@example.com")
    _run_isolated_git(repo, env, "config", "commit.gpgsign", "false")
    _run_isolated_git(repo, env, "commit", "--allow-empty", "--quiet", "-m", "initial")
    _run_isolated_git(repo, env, "remote", "add", "origin", str(origin))
    _run_isolated_git(
        repo, env, "push", "--quiet", "--set-upstream", "origin", "feature"
    )
    return _IsolatedRepository(repo=repo, env=env)


class TestThreeWayMergeBehaviour:
    """The real Git configuration answers the conflict-style question."""

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            (None, False),
            ("zdiff3", True),
            ("diff3-zealous", True),
            ("diff3", False),
            ("merge", False),
        ],
        ids=["unset", "zdiff3", "diff3-zealous", "diff3", "merge"],
    )
    def test_a_real_repository_reports_its_effective_style(
        self,
        isolated_repository: _IsolatedRepository,
        configured: str | None,
        expected: bool,
    ) -> None:
        """Local configuration decides the answer without a merge."""
        if configured is not None:
            _run_isolated_git(
                isolated_repository.repo,
                isolated_repository.env,
                "config",
                "merge.conflictStyle",
                configured,
            )

        configured_three_way = git_mod.is_three_way_merge_configured(
            isolated_repository.repo
        )

        assert configured_three_way is expected


class TestUnpushedCommitsBehaviour:
    """The exactly-one-ahead boundary decides on a real history."""

    def test_a_freshly_pushed_branch_is_not_ahead(
        self, isolated_repository: _IsolatedRepository
    ) -> None:
        """The upstream is origin/feature and no local commit is pending."""
        upstream, upstream_err = git_mod.get_upstream_ref(isolated_repository.repo)
        ahead, ahead_err = git_mod.has_unpushed_commits(
            isolated_repository.repo, "origin/feature"
        )

        assert (upstream, upstream_err) == ("origin/feature", None)
        assert (ahead, ahead_err) == (False, None)

    def test_exactly_one_local_commit_is_ahead(
        self, isolated_repository: _IsolatedRepository
    ) -> None:
        """One commit beyond the upstream must not be mistaken for zero."""
        _run_isolated_git(
            isolated_repository.repo,
            isolated_repository.env,
            "commit",
            "--allow-empty",
            "--quiet",
            "-m",
            "local",
        )

        ahead, err = git_mod.has_unpushed_commits(
            isolated_repository.repo, "origin/feature"
        )

        assert (ahead, err) == (True, None), (
            f"one unpushed commit must report ahead, got {ahead!r} and {err!r}"
        )
