"""Exercise GitHub pull request lookup helpers."""

from __future__ import annotations

import concurrent.futures
import threading
import types
from unittest import mock

import pytest

from post_turn_quality_stop_hook import github as github_mod
from post_turn_quality_stop_hook.pull_request import PullRequestSummary


class _FixedFuture:
    """Future stand-in that returns or raises a prepared answer.

    The timeout the lookup passes is recorded so a test can prove the caller's
    budget reaches ``Future.result`` unchanged.
    """

    def __init__(
        self, *, result: object = None, error: BaseException | None = None
    ) -> None:
        """Serve ``result``, or raise ``error``, on every ``result`` call."""
        self._result = result
        self._error = error
        self.timeouts: list[float | None] = []

    def result(self, timeout: float | None = None) -> object:
        """Record the timeout, then return or raise the prepared answer."""
        self.timeouts.append(timeout)
        if self._error is not None:
            raise self._error
        return self._result


class _RecordingExecutor:
    """Executor stand-in that records its construction and submissions."""

    def __init__(self, future: _FixedFuture) -> None:
        """Serve ``future`` from every ``submit`` call."""
        self.future = future
        self.max_workers: int | None = None
        self.submissions: list[tuple[object, ...]] = []

    def __call__(self, *, max_workers: int) -> _RecordingExecutor:
        """Record the worker count the lookup requested."""
        self.max_workers = max_workers
        return self

    def __enter__(self) -> _RecordingExecutor:
        """Return this executor for the lookup's context-manager use."""
        return self

    def __exit__(self, *exc_info: object) -> bool:
        """Propagate any exception raised inside the context."""
        del exc_info
        return False

    def submit(self, *args: object) -> _FixedFuture:
        """Record one submission and return the prepared future."""
        self.submissions.append(args)
        return self.future


class TestParseRemoteUrl:
    """Tests for GitHub remote URL parsing."""

    def test_https_remote(self) -> None:
        """HTTPS remotes are parsed into owner and repository."""
        result = github_mod.parse_remote_url("https://github.com/leynos/example.git")
        assert result == ("leynos", "example")

    def test_ssh_remote(self) -> None:
        """SSH remotes are parsed into owner and repository."""
        result = github_mod.parse_remote_url("git@github.com:leynos/example.git")
        assert result == ("leynos", "example")

    def test_unrecognised_remote_returns_none(self) -> None:
        """Non-GitHub-shaped remotes are ignored."""
        result = github_mod.parse_remote_url("file:///tmp/example")
        assert result is None


class TestGithubToken:
    """Tests for token discovery through the environment and ``gh``."""

    def test_environment_token_is_returned_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-empty ``GITHUB_TOKEN`` wins without consulting ``gh``."""
        issued = "env-token"
        monkeypatch.setenv("GITHUB_TOKEN", issued)
        which = mock.Mock(side_effect=AssertionError("gh must not be resolved"))
        run = mock.Mock(side_effect=AssertionError("gh must not run"))

        with (
            mock.patch.object(github_mod.shutil, "which", which),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token == issued
        assert which.call_args_list == [], "the environment token must short-circuit"
        assert run.call_args_list == [], "the environment token must short-circuit"

    def test_blank_environment_token_falls_through_to_gh(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty ``GITHUB_TOKEN`` is not a token; ``gh`` supplies one."""
        issued = "gh-token"
        monkeypatch.setenv("GITHUB_TOKEN", "")
        which = mock.Mock(return_value="/usr/bin/gh")
        run = mock.Mock(
            return_value=types.SimpleNamespace(returncode=0, stdout="  gh-token\n")
        )

        with (
            mock.patch.object(github_mod.shutil, "which", which),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token == issued, "the successful output must be stripped"
        which.assert_called_once_with("gh")
        run.assert_called_once_with(
            ["/usr/bin/gh", "auth", "token"],
            text=True,
            capture_output=True,
            check=False,
        )

    def test_a_missing_gh_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No ``gh`` executable means no token, without attempting to run it."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        which = mock.Mock(return_value=None)
        run = mock.Mock(side_effect=AssertionError("gh must not run"))

        with (
            mock.patch.object(github_mod.shutil, "which", which),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token is None
        which.assert_called_once_with("gh")
        assert run.call_args_list == [], "a missing gh must not be executed"

    def test_a_nonzero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failing ``gh auth token`` is not accepted as a token."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        run = mock.Mock(
            return_value=types.SimpleNamespace(returncode=1, stdout="gh-token\n")
        )

        with (
            mock.patch.object(github_mod.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token is None

    def test_blank_output_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whitespace-only output normalises to no token."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        run = mock.Mock(
            return_value=types.SimpleNamespace(returncode=0, stdout=" \n\t")
        )

        with (
            mock.patch.object(github_mod.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token is None

    def test_a_missing_executable_is_reported_as_no_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A vanished executable is handled even though ``which`` found it."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        run = mock.Mock(side_effect=FileNotFoundError("gh disappeared"))

        with (
            mock.patch.object(github_mod.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(github_mod.subprocess, "run", run),
        ):
            token = github_mod.github_token()

        assert token is None


class TestLookupPr:
    """Tests for the lookup's validation, executor contract and timeout."""

    def test_an_invalid_remote_returns_none_without_a_token(self) -> None:
        """Remote parsing runs before token discovery and can short-circuit."""
        token_source = mock.Mock(side_effect=AssertionError("token must not be read"))

        with mock.patch.object(github_mod, "github_token", token_source):
            summary = github_mod.lookup_pr(
                "file:///tmp/example", "feature-x", timeout=2.0
            )

        assert summary is None
        assert token_source.call_args_list == [], (
            "an invalid remote must not reach token discovery"
        )

    def test_a_missing_token_returns_none_without_an_executor(self) -> None:
        """No token means no lookup and no worker thread."""
        executor = mock.Mock(side_effect=AssertionError("executor must not start"))

        with (
            mock.patch.object(github_mod, "github_token", return_value=None),
            mock.patch.object(
                github_mod.concurrent.futures, "ThreadPoolExecutor", executor
            ),
        ):
            summary = github_mod.lookup_pr(
                "git@github.com:owner/repo.git", "feature-x", timeout=2.0
            )

        assert summary is None
        assert executor.call_args_list == [], "a missing token must not run a lookup"

    def test_the_lookup_uses_one_worker_and_forwards_the_timeout(self) -> None:
        """The executor, submission and result timeout carry the exact inputs."""
        sentinel = PullRequestSummary(
            number=9, base_branch="develop", base_oid="reported-oid"
        )
        future = _FixedFuture(result=sentinel)
        executor = _RecordingExecutor(future)
        lookup_one = mock.Mock(return_value=sentinel)

        with (
            mock.patch.object(github_mod, "github_token", return_value="tok-123"),
            mock.patch.object(github_mod, "_lookup_pr", lookup_one),
            mock.patch.object(
                github_mod.concurrent.futures, "ThreadPoolExecutor", executor
            ),
        ):
            summary = github_mod.lookup_pr(
                "git@github.com:upstream/repo.git", "feature-x", timeout=7.5
            )

        assert summary is sentinel
        assert executor.max_workers == 1, "the lookup must use a single worker"
        assert executor.submissions == [
            (lookup_one, ("upstream", "repo"), "feature-x", "tok-123")
        ], "the parsed remote, branch and token must be forwarded positionally"
        assert future.timeouts == [7.5], (
            "the caller's timeout must reach Future.result unchanged"
        )

    def test_a_timed_out_lookup_returns_none(self) -> None:
        """A timeout is reported as no summary rather than raised."""
        future = _FixedFuture(error=concurrent.futures.TimeoutError())
        executor = _RecordingExecutor(future)

        with (
            mock.patch.object(github_mod, "github_token", return_value="tok-123"),
            mock.patch.object(github_mod, "_lookup_pr", return_value=None),
            mock.patch.object(
                github_mod.concurrent.futures, "ThreadPoolExecutor", executor
            ),
        ):
            summary = github_mod.lookup_pr(
                "git@github.com:owner/repo.git", "feature-x", timeout=0.25
            )

        assert summary is None
        assert future.timeouts == [0.25]

    def test_a_real_slow_lookup_times_out(self) -> None:
        """A real worker that outlives the budget is reported as no summary.

        The worker is released only after the lookup returns, so the thread
        pool's shutdown waits for it. The wait is bounded so the test cannot
        hang, but it is not a deadline assertion: the caller's timeout only
        decides the lookup's result.
        """
        release = threading.Event()
        sentinel = PullRequestSummary(
            number=9, base_branch="develop", base_oid="reported-oid"
        )

        def slow_lookup(*args: object) -> PullRequestSummary:
            """Wait for the test's release, then return a summary."""
            del args
            release.wait(timeout=1.0)
            return sentinel

        try:
            with (
                mock.patch.object(github_mod, "github_token", return_value="tok-123"),
                mock.patch.object(github_mod, "_lookup_pr", slow_lookup),
            ):
                summary = github_mod.lookup_pr(
                    "git@github.com:owner/repo.git", "feature-x", timeout=0.05
                )
        finally:
            release.set()

        assert summary is None, "the caller's timeout must win over the worker"


class TestLookupPrClient:
    """Tests for wiring the GitHub client and mapping its first answer."""

    @staticmethod
    def _pull(
        number: object, ref: object = "develop", sha: object = "base-oid"
    ) -> types.SimpleNamespace:
        """Return a GitHub pull-request shape with a nested base branch."""
        return types.SimpleNamespace(
            number=number, base=types.SimpleNamespace(ref=ref, sha=sha)
        )

    def test_the_first_open_pull_request_is_mapped(self) -> None:
        """The query names the owner, branch and state, and maps the first PR."""
        issued = "tok-123"
        first = self._pull("17")
        second = self._pull("18", ref="main", sha="other-oid")
        repository = mock.Mock()
        repository.pull_requests.return_value = iter([first, second])
        client = mock.Mock()
        client.repository.return_value = repository
        login = mock.Mock(return_value=client)

        with mock.patch.object(github_mod.github3, "login", login):
            summary = github_mod._lookup_pr(
                ("upstream-owner", "repo-name"), "feature-x", "tok-123"
            )

        login.assert_called_once_with(token=issued)
        client.repository.assert_called_once_with("upstream-owner", "repo-name")
        repository.pull_requests.assert_called_once_with(
            state="open", head="upstream-owner:feature-x"
        )
        assert summary is not None, "the first pull request must be mapped"
        assert summary == PullRequestSummary(
            number=17, base_branch="develop", base_oid="base-oid"
        ), "the first pull request must be mapped field by field"
        assert isinstance(summary.number, int), "the PR number must be an integer"

    def test_no_open_pull_request_returns_none(self) -> None:
        """An exhausted iterator is no pull request, not a lookup failure."""
        repository = mock.Mock()
        repository.pull_requests.return_value = iter(())
        client = mock.Mock()
        client.repository.return_value = repository

        with mock.patch.object(github_mod.github3, "login", return_value=client):
            summary = github_mod._lookup_pr(
                ("upstream-owner", "repo-name"), "feature-x", "tok-123"
            )

        assert summary is None
