"""Exercise Git configuration reads and upstream resolution."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
from pathlib import Path
from unittest import mock

import pytest
from git_support import _git_output, _real_repository

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook.errors import HookError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


REPO = Path("/fake/repo")
URL_REMOTE = "https://example.invalid/hub.git"


class TestGitConfigGet:
    """Tests for git_config_get()."""

    def test_returns_stripped_value(self) -> None:
        """A configured value is returned without trailing whitespace."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="origin\n")
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value == "origin", f"expected origin but got {value!r}"
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "config", "--get", "branch.feature.remote"], REPO
        )

    def test_unset_key_returns_no_value_and_no_error(self) -> None:
        """``git config --get`` exits 1 for an unset key, not an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value is None, f"expected no value but got {value!r}"
        assert err is None, f"expected no error but got {err!r}"

    def test_empty_value_returns_none(self) -> None:
        """An empty value is treated as unset."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="\n")
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value is None, f"expected no value but got {value!r}"
        assert err is None, f"expected no error but got {err!r}"

    def test_read_failure_returns_error(self) -> None:
        """A config read failure is surfaced, not swallowed."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad config")
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value is None, f"expected no value but got {value!r}"
        assert err is not None
        assert (err.operation, err.message) == (
            "git_config_get",
            "fatal: bad config",
        ), f"expected the exact failure but got {err!r}"

    def test_read_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout="output only\n")
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value is None
        assert err is not None
        assert err.message == "output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )

    def test_read_failure_without_output_uses_the_default(self) -> None:
        """A silent failure with no output names the failing command."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128)
            value, err = git_mod.git_config_get(REPO, "branch.feature.remote")
        assert value is None
        assert err is not None
        assert err.message == "git config --get branch.feature.remote failed", (
            f"expected the default failure message but got {err.message!r}"
        )


class TestGitConfigGetFirst:
    """Tests for git_config_get_first()."""

    def test_returns_the_first_of_several_values(self) -> None:
        """Git's ``@{u}`` uses the first merge entry, not the last."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(
                0, stdout="refs/heads/feature\nrefs/heads/main\n"
            )
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value == "refs/heads/feature", (
            f"expected the first value but got {value!r}"
        )
        assert err is None, f"expected no error but got {err!r}"
        mock_run.assert_called_once_with(
            ["git", "config", "--get-all", "branch.feature.merge"], REPO
        )

    def test_unset_key_returns_no_value_and_no_error(self) -> None:
        """An unset multi-valued key is not an error."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(1)
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value is None, f"expected no value but got {value!r}"
        assert err is None, f"expected no error but got {err!r}"

    def test_empty_output_returns_none(self) -> None:
        """Blank output is treated as an unset key."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(0, stdout="\n\n")
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value is None, f"expected no value but got {value!r}"
        assert err is None, f"expected no error but got {err!r}"

    def test_read_failure_returns_error(self) -> None:
        """A multi-valued config read failure is surfaced."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stderr="fatal: bad config")
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value is None, f"expected no value but got {value!r}"
        assert err is not None
        assert (err.operation, err.message) == (
            "git_config_get_first",
            "fatal: bad config",
        ), f"expected the exact failure but got {err!r}"

    def test_read_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128, stdout="output only\n")
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value is None
        assert err is not None
        assert err.message == "output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )

    def test_read_failure_without_output_uses_the_default(self) -> None:
        """A silent failure with no output names the failing command."""
        with mock.patch.object(git_mod, "run") as mock_run:
            mock_run.return_value = _completed(128)
            value, err = git_mod.git_config_get_first(REPO, "branch.feature.merge")
        assert value is None
        assert err is not None
        assert err.message == "git config --get-all branch.feature.merge failed", (
            f"expected the default failure message but got {err.message!r}"
        )


# ---------------------------------------------------------------------------
# current_branch
# ---------------------------------------------------------------------------


class TestResolveUpstream:
    """Tests for resolve_upstream()."""

    def test_returns_named_remote_and_branch(self) -> None:
        """A named remote and its ref are returned fully qualified."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=("origin", None)),
            mock.patch.object(
                git_mod,
                "git_config_get_first",
                return_value=("refs/heads/feature", None),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == ("origin", "refs/heads/feature", None)

    def test_returns_url_remote(self) -> None:
        """A URL-valued upstream is returned verbatim."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(
                git_mod, "git_config_get", return_value=(URL_REMOTE, None)
            ),
            mock.patch.object(
                git_mod,
                "git_config_get_first",
                return_value=("refs/heads/feature", None),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (URL_REMOTE, "refs/heads/feature", None)

    def test_returns_none_without_configured_upstream(self) -> None:
        """An unset branch.remote and branch.merge yield no upstream."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=(None, None)),
            mock.patch.object(
                git_mod, "git_config_get_first", return_value=(None, None)
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (None, None, None)

    def test_returns_none_when_only_the_remote_is_configured(self) -> None:
        """A remote without a merge ref is not a complete upstream."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=("origin", None)),
            mock.patch.object(
                git_mod, "git_config_get_first", return_value=(None, None)
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (None, None, None)

    def test_returns_none_when_only_the_merge_ref_is_configured(self) -> None:
        """A merge ref without a remote is not a complete upstream."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=(None, None)),
            mock.patch.object(
                git_mod,
                "git_config_get_first",
                return_value=("refs/heads/feature", None),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (None, None, None)

    def test_returns_local_dot_remote(self) -> None:
        """A local upstream (``remote = .``) keeps its branch for comparison."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=(".", None)),
            mock.patch.object(
                git_mod,
                "git_config_get_first",
                return_value=("refs/heads/main", None),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (".", "refs/heads/main", None)

    def test_returns_none_for_detached_head(self) -> None:
        """A detached HEAD has no branch, so it has no upstream."""
        with mock.patch.object(git_mod, "current_branch", return_value=(None, None)):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch, err) == (None, None, None)

    def test_propagates_branch_lookup_failure(self) -> None:
        """A failed branch lookup fails open with its error, not a silent skip."""
        failure = "git branch --show-current failed: fatal: not a git repository"
        with mock.patch.object(
            git_mod,
            "current_branch",
            return_value=(None, HookError("current_branch", failure)),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch) == (None, None)
        assert err is not None
        assert err.message == failure

    def test_reports_remote_config_error(self) -> None:
        """A branch.remote read failure is surfaced."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(
                git_mod,
                "git_config_get",
                return_value=(None, HookError("git_config_get", "fatal: bad config")),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch) == (None, None)
        assert err is not None
        assert err.message == "fatal: bad config"

    def test_reports_merge_config_error(self) -> None:
        """A branch.merge read failure is surfaced."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(git_mod, "git_config_get", return_value=("origin", None)),
            mock.patch.object(
                git_mod,
                "git_config_get_first",
                return_value=(None, HookError("git_config_get", "fatal: bad config")),
            ),
        ):
            remote, branch, err = git_mod.resolve_upstream(REPO)
        assert (remote, branch) == (None, None)
        assert err is not None
        assert err.message == "fatal: bad config"


# ---------------------------------------------------------------------------
# head_commit
# ---------------------------------------------------------------------------


class TestHeadCommit:
    """The record's reported commit comes from the repository itself."""

    def test_returns_the_commit_git_reports_as_head(self, tmp_path: Path) -> None:
        """A real repository's ``HEAD`` hash is returned unchanged."""
        repo = _real_repository(tmp_path)
        expected = _git_output(repo, "rev-parse", "HEAD")

        head, err = git_mod.head_commit(repo)

        assert err is None, f"expected no error but got {err!r}"
        assert head == expected, (
            f"expected the repository's HEAD {expected!r} but got {head!r}"
        )

    def test_a_directory_outside_every_repository_reports_a_head_commit_error(
        self, tmp_path: Path
    ) -> None:
        """A directory that is not a repository yields no commit and its stage."""
        outside = tmp_path / "not-a-repository"
        outside.mkdir()

        head, err = git_mod.head_commit(outside)

        assert head is None, f"expected no commit but got {head!r}"
        assert isinstance(err, HookError), f"expected a HookError but got {err!r}"
        assert err.operation == "head_commit", (
            f"expected the head_commit stage but got {err.operation!r}"
        )


class TestHeadCommitMessages:
    """Tests for head_commit()'s subprocess construction and messages."""

    def test_success_is_stripped_and_uses_the_exact_command(self) -> None:
        """The commit hash is the stripped rev-parse output."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, stdout=" abc123 \n")
        ) as run:
            head, err = git_mod.head_commit(REPO)

        assert (head, err) == ("abc123", None)
        run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"], REPO
        )

    def test_a_failure_prefers_stderr_and_names_the_command(self) -> None:
        """Git's diagnostic wins over stdout and the message is exact."""
        with mock.patch.object(
            git_mod,
            "run",
            return_value=_completed(128, stderr="fatal: bad", stdout="ignored"),
        ):
            commit, err = git_mod.head_commit(REPO)

        assert commit is None
        assert err is not None
        assert (err.operation, err.message) == (
            "head_commit",
            "git rev-parse HEAD failed: fatal: bad",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(128, stdout="output only\n")
        ):
            commit, err = git_mod.head_commit(REPO)

        assert commit is None
        assert err is not None
        assert err.message == "git rev-parse HEAD failed: output only", (
            f"expected the stdout fallback but got {err.message!r}"
        )

    def test_empty_output_is_reported_exactly(self) -> None:
        """A successful command with no hash cannot name a commit."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, stdout=" \n")
        ):
            commit, err = git_mod.head_commit(REPO)

        assert commit is None
        assert err is not None
        assert (err.operation, err.message) == (
            "head_commit",
            "git rev-parse HEAD returned empty output",
        )

    def test_a_launch_failure_is_reported_exactly(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        with mock.patch.object(
            git_mod, "run", side_effect=PermissionError(13, "Permission denied")
        ):
            head, err = git_mod.head_commit(REPO)

        assert head is None
        assert err is not None
        assert (err.operation, err.message) == (
            "head_commit",
            (
                "git rev-parse --verify HEAD^{commit} could not be started:"
                " Permission denied"
            ),
        )


class TestRemoteUrl:
    """Tests for remote_url()."""

    def test_a_configured_remote_is_stripped(self) -> None:
        """The URL is the stripped ``git remote get-url`` output."""
        with mock.patch.object(
            git_mod,
            "run",
            return_value=_completed(0, stdout=" https://hub.invalid/x \n"),
        ) as run:
            url, err = git_mod.remote_url(REPO, "origin")

        assert (url, err) == ("https://hub.invalid/x", None)
        run.assert_called_once_with(["git", "remote", "get-url", "origin"], REPO)

    @pytest.mark.parametrize(
        ("result", "message"),
        [
            (
                _completed(128, stderr="fatal: no such remote", stdout="ignored"),
                "git remote get-url origin failed: fatal: no such remote",
            ),
            (
                _completed(128, stdout="output only\n"),
                "git remote get-url origin failed: output only",
            ),
            (_completed(128), "git remote get-url origin failed: "),
        ],
        ids=["stderr-preferred", "stdout-fallback", "no-output"],
    )
    def test_a_failure_reports_the_available_output(
        self, result: subprocess.CompletedProcess[str], message: str
    ) -> None:
        """Git's stderr, then stdout, then no detail explain the failure."""
        with mock.patch.object(git_mod, "run", return_value=result):
            url, err = git_mod.remote_url(REPO, "origin")

        assert url is None
        assert err is not None
        assert (err.operation, err.message) == ("remote_url", message)

    def test_empty_output_is_an_error(self) -> None:
        """A successful command with no URL cannot name a remote."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, stdout=" \n")
        ):
            url, err = git_mod.remote_url(REPO, "origin")

        assert url is None
        assert err is not None
        assert (err.operation, err.message) == (
            "remote_url",
            "git remote get-url origin returned empty output",
        )


# ---------------------------------------------------------------------------
# has_unpushed_commits
# ---------------------------------------------------------------------------
