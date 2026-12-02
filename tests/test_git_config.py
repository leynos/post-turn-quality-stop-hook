"""Exercise Git configuration reads and upstream resolution."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from git_assertions import assert_mocked_failure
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


@pytest.mark.parametrize(
    ("call", "operation", "result", "message"),
    [
        (
            lambda: git_mod.git_config_get(REPO, "branch.feature.remote"),
            "git_config_get",
            _completed(128, stderr="fatal: bad config"),
            "fatal: bad config",
        ),
        (
            lambda: git_mod.git_config_get(REPO, "branch.feature.remote"),
            "git_config_get",
            _completed(128, stdout="output only\n"),
            "output only",
        ),
        (
            lambda: git_mod.git_config_get(REPO, "branch.feature.remote"),
            "git_config_get",
            _completed(128),
            "git config --get branch.feature.remote failed",
        ),
        (
            lambda: git_mod.git_config_get_first(REPO, "branch.feature.merge"),
            "git_config_get_first",
            _completed(128, stderr="fatal: bad config"),
            "fatal: bad config",
        ),
        (
            lambda: git_mod.git_config_get_first(REPO, "branch.feature.merge"),
            "git_config_get_first",
            _completed(128, stdout="output only\n"),
            "output only",
        ),
        (
            lambda: git_mod.git_config_get_first(REPO, "branch.feature.merge"),
            "git_config_get_first",
            _completed(128),
            "git config --get-all branch.feature.merge failed",
        ),
    ],
    ids=[
        "config-get-stderr",
        "config-get-stdout",
        "config-get-default-message",
        "config-get-first-stderr",
        "config-get-first-stdout",
        "config-get-first-default-message",
    ],
)
def test_read_failure_reports_the_exact_message(
    call: typ.Callable[[], tuple[object, object]],
    operation: str,
    result: subprocess.CompletedProcess[str],
    message: str,
) -> None:
    """Every config read failure is surfaced with its exact message."""
    assert_mocked_failure(call, result, operation, message)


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

    @pytest.mark.parametrize(
        ("remote_value", "merge_value"),
        [
            (None, None),
            ("origin", None),
            (None, "refs/heads/feature"),
        ],
        ids=["both-unset", "only-remote", "only-merge-ref"],
    )
    def test_returns_none_for_an_incomplete_upstream(
        self, remote_value: str | None, merge_value: str | None
    ) -> None:
        """Both halves of an upstream are required."""
        with (
            mock.patch.object(
                git_mod, "current_branch", return_value=("feature", None)
            ),
            mock.patch.object(
                git_mod, "git_config_get", return_value=(remote_value, None)
            ),
            mock.patch.object(
                git_mod, "git_config_get_first", return_value=(merge_value, None)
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
        assert_mocked_failure(
            lambda: git_mod.head_commit(REPO),
            _completed(128, stderr="fatal: bad", stdout="ignored"),
            "head_commit",
            "git rev-parse HEAD failed: fatal: bad",
        )

    def test_a_failure_falls_back_to_stdout(self) -> None:
        """A silent failure still reports whatever stdout captured."""
        assert_mocked_failure(
            lambda: git_mod.head_commit(REPO),
            _completed(128, stdout="output only\n"),
            "head_commit",
            "git rev-parse HEAD failed: output only",
        )

    def test_empty_output_is_reported_exactly(self) -> None:
        """A successful command with no hash cannot name a commit."""
        assert_mocked_failure(
            lambda: git_mod.head_commit(REPO),
            _completed(0, stdout=" \n"),
            "head_commit",
            "git rev-parse HEAD returned empty output",
        )

    def test_a_launch_failure_is_reported_exactly(self) -> None:
        """An executable that cannot start is named with its OS reason."""
        assert_mocked_failure(
            lambda: git_mod.head_commit(REPO),
            PermissionError(13, "Permission denied"),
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
        assert_mocked_failure(
            lambda: git_mod.remote_url(REPO, "origin"),
            result,
            "remote_url",
            message,
        )

    def test_empty_output_is_an_error(self) -> None:
        """A successful command with no URL cannot name a remote."""
        assert_mocked_failure(
            lambda: git_mod.remote_url(REPO, "origin"),
            _completed(0, stdout=" \n"),
            "remote_url",
            "git remote get-url origin returned empty output",
        )


# ---------------------------------------------------------------------------
# has_unpushed_commits
# ---------------------------------------------------------------------------
