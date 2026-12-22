"""Exercise primary remote resolution and collected Git facts."""

from __future__ import annotations

import contextlib
import dataclasses
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook import upstream as upstream_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.git_facts import (
    GitFacts,
    _default_base_ref,
    _local_ref,
    _merge_base_or_none,
    _short_branch_name,
    collect_git_facts,
)


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


REPO = Path("/fake/repo")


class TestPrimaryRemoteName:
    """Tests for primary_remote_name()."""

    def test_configured_remote_wins(self) -> None:
        """Configured remote is selected when present."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, "origin\nupstream\n")
        ):
            remote, err = git_mod.primary_remote_name(REPO, "upstream")
        assert remote == "upstream", f"expected upstream, got {remote!r}"
        assert err is None, f"expected no error, got {err!r}"

    def test_missing_configured_remote_returns_none(self) -> None:
        """Missing configured remote is unavailable rather than fatal."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0, "origin\n")):
            remote, err = git_mod.primary_remote_name(REPO, "upstream")
        assert remote is None, f"expected no remote, got {remote!r}"
        assert err is None, f"expected no error, got {err!r}"

    def test_origin_wins_when_unconfigured(self) -> None:
        """Origin is selected by default when present."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, "fork\norigin\n")
        ):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote == "origin", f"expected origin, got {remote!r}"
        assert err is None, f"expected no error, got {err!r}"

    def test_first_remote_used_when_origin_absent(self) -> None:
        """Lexicographically first remote is selected when origin is absent."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, "zeta\nalpha\n")
        ):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote == "alpha", f"expected alpha, got {remote!r}"
        assert err is None, f"expected no error, got {err!r}"

    def test_no_remotes_returns_none(self) -> None:
        """A repository with no remotes has no primary remote."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0, "")):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote is None, f"expected no remote, got {remote!r}"
        assert err is None, f"expected no error, got {err!r}"


@dataclasses.dataclass(frozen=True, slots=True)
class _PlumbingAnswers:
    """Prepared answers for every Git plumbing call."""

    primary_remote: tuple[str | None, str | HookError | None] = ("origin", None)
    upstream_ref: tuple[str | None, str | HookError | None] = (
        "origin/feature",
        None,
    )
    resolved_upstream: tuple[str | None, str | None, str | HookError | None] = (
        "origin",
        "refs/heads/feature",
        None,
    )
    branch: tuple[str | None, str | HookError | None] = ("feature", None)
    merge_base_result: tuple[str | None, str | HookError | None] = ("abc123", None)
    three_way_merge_is_configured: bool = False
    verify_ref_result: tuple[bool, str | HookError | None] = (True, None)


_DEFAULT_PLUMBING = _PlumbingAnswers()


@contextlib.contextmanager
def _git_facts_plumbing(
    answers: _PlumbingAnswers = _DEFAULT_PLUMBING,
) -> typ.Generator[dict[str, mock.Mock]]:
    """Patch every Git plumbing call ``collect_git_facts`` makes."""
    with contextlib.ExitStack() as stack:
        yield {
            "primary_remote_name": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.primary_remote_name",
                    return_value=answers.primary_remote,
                )
            ),
            "get_upstream_ref": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
                    return_value=answers.upstream_ref,
                )
            ),
            "resolve_upstream": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.resolve_upstream",
                    return_value=answers.resolved_upstream,
                )
            ),
            "current_branch": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.current_branch",
                    return_value=answers.branch,
                )
            ),
            "merge_base": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.merge_base",
                    return_value=answers.merge_base_result,
                )
            ),
            "three_way": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts."
                    "is_three_way_merge_configured",
                    return_value=answers.three_way_merge_is_configured,
                )
            ),
            "verify_ref": stack.enter_context(
                mock.patch(
                    "post_turn_quality_stop_hook.git_facts.verify_ref",
                    return_value=answers.verify_ref_result,
                )
            ),
        }


_BASE_FACTS = GitFacts(
    primary_remote="origin",
    upstream_ref="origin/feature",
    pr_base_local_ref=None,
    local_base_commit="abc123",
    three_way_merge_is_configured=False,
    upstream_remote="origin",
    upstream_branch="feature",
    upstream_merge_ref="refs/heads/feature",
    upstream_error=None,
    branch="feature",
)


def _collect(answers: _PlumbingAnswers) -> GitFacts:
    """Collect facts with every plumbing call answered by ``answers``."""
    with _git_facts_plumbing(answers):
        return collect_git_facts(REPO, Config())


def test_collect_git_facts_uses_upstream_base() -> None:
    """Collected facts include primary remote, upstream, merge-base, and style."""
    with _git_facts_plumbing(
        _PlumbingAnswers(three_way_merge_is_configured=True)
    ) as mocks:
        facts = collect_git_facts(REPO, Config())

    assert facts == dataclasses.replace(
        _BASE_FACTS, three_way_merge_is_configured=True
    ), f"unexpected collected facts: {facts!r}"
    mocks["primary_remote_name"].assert_called_once_with(REPO, None)
    for name in ("get_upstream_ref", "resolve_upstream", "current_branch", "three_way"):
        mocks[name].assert_called_once_with(REPO)
    mocks["verify_ref"].assert_not_called()
    mocks["merge_base"].assert_called_once_with(REPO, "origin/feature")


def test_collect_git_facts_without_primary_remote_does_not_raise() -> None:
    """Absence of a primary remote leaves optional facts unset."""
    with _git_facts_plumbing(
        _PlumbingAnswers(
            primary_remote=(None, None),
            upstream_ref=(None, "no upstream"),
            resolved_upstream=(None, None, None),
            merge_base_result=(None, None),
        )
    ) as mocks:
        facts = collect_git_facts(
            REPO,
            Config(primary_remote="fork", base_branch_default="develop"),
            pr_base_branch="develop",
        )

    assert facts == dataclasses.replace(
        _BASE_FACTS,
        primary_remote=None,
        upstream_ref=None,
        local_base_commit=None,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
    ), f"unexpected collected facts: {facts!r}"
    mocks["primary_remote_name"].assert_called_once_with(REPO, "fork")
    mocks["verify_ref"].assert_not_called()
    mocks["merge_base"].assert_not_called()


def test_collect_git_facts_uses_an_upstream_without_a_primary_remote() -> None:
    """A present upstream supplies the base when no primary remote is known."""
    with _git_facts_plumbing(
        _PlumbingAnswers(
            primary_remote=(None, None),
            upstream_ref=("origin/feature", None),
            resolved_upstream=("origin", "refs/heads/feature", None),
        )
    ) as mocks:
        facts = collect_git_facts(
            REPO,
            Config(primary_remote="fork", base_branch_default="develop"),
        )

    assert facts == dataclasses.replace(_BASE_FACTS, primary_remote=None), (
        f"unexpected collected facts: {facts!r}"
    )
    mocks["verify_ref"].assert_not_called()
    mocks["merge_base"].assert_called_once_with(REPO, "origin/feature")


def test_collect_git_facts_prefers_the_pull_request_base_ref() -> None:
    """A PR base outranks the upstream and is verified by using it."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with _git_facts_plumbing(
        _PlumbingAnswers(
            primary_remote=("fork", None),
            upstream_ref=("fork/feature", None),
            resolved_upstream=("fork", "refs/heads/feature", None),
            three_way_merge_is_configured=True,
        )
    ) as mocks:
        facts = collect_git_facts(REPO, config, pr_base_branch="develop")

    assert facts == dataclasses.replace(
        _BASE_FACTS,
        primary_remote="fork",
        upstream_ref="fork/feature",
        pr_base_local_ref="fork/develop",
        three_way_merge_is_configured=True,
        upstream_remote="fork",
    ), f"unexpected collected facts: {facts!r}"
    mocks["primary_remote_name"].assert_called_once_with(REPO, "fork")
    mocks["verify_ref"].assert_not_called()
    mocks["merge_base"].assert_called_once_with(REPO, "fork/develop")


def test_collect_git_facts_verifies_the_configured_default_base() -> None:
    """The configured default is used only after verifying its remote ref."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with _git_facts_plumbing(
        _PlumbingAnswers(
            primary_remote=("fork", None),
            upstream_ref=(None, "no upstream"),
            resolved_upstream=(None, None, None),
            verify_ref_result=(True, None),
        )
    ) as mocks:
        facts = collect_git_facts(REPO, config)

    assert facts == dataclasses.replace(
        _BASE_FACTS,
        primary_remote="fork",
        upstream_ref=None,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
    ), f"unexpected collected facts: {facts!r}"
    mocks["verify_ref"].assert_called_once_with(REPO, "fork/develop")
    mocks["merge_base"].assert_called_once_with(REPO, "fork/develop")


def test_collect_git_facts_skips_a_default_base_that_does_not_verify() -> None:
    """An unverifiable default leaves the base commit unset."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with _git_facts_plumbing(
        _PlumbingAnswers(
            primary_remote=("fork", None),
            upstream_ref=(None, "no upstream"),
            resolved_upstream=(None, None, None),
            merge_base_result=(None, None),
            verify_ref_result=(False, None),
        )
    ) as mocks:
        facts = collect_git_facts(REPO, config)

    assert facts == dataclasses.replace(
        _BASE_FACTS,
        primary_remote="fork",
        upstream_ref=None,
        local_base_commit=None,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
    ), f"unexpected collected facts: {facts!r}"
    mocks["verify_ref"].assert_called_once_with(REPO, "fork/develop")
    mocks["merge_base"].assert_not_called()


_RESOLUTION_ERROR = HookError("resolve_upstream", "fatal: bad config")


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        (
            _PlumbingAnswers(
                upstream_ref=(None, "no upstream"),
                resolved_upstream=(None, None, _RESOLUTION_ERROR),
                merge_base_result=(None, None),
            ),
            dataclasses.replace(
                _BASE_FACTS,
                upstream_ref=None,
                local_base_commit=None,
                upstream_remote=None,
                upstream_branch=None,
                upstream_merge_ref=None,
                upstream_error=_RESOLUTION_ERROR,
            ),
        ),
        (
            _PlumbingAnswers(
                upstream_ref=(None, "no upstream"),
                resolved_upstream=(None, None, None),
                branch=(None, None),
                merge_base_result=(None, None),
            ),
            dataclasses.replace(
                _BASE_FACTS,
                upstream_ref=None,
                local_base_commit=None,
                upstream_remote=None,
                upstream_branch=None,
                upstream_merge_ref=None,
                branch=None,
            ),
        ),
    ],
    ids=("upstream-error", "detached-head"),
)
def test_collect_git_facts_records_an_unavailable_upstream(
    answers: _PlumbingAnswers, expected: GitFacts
) -> None:
    """An unreadable upstream and a detached HEAD leave optional facts unset."""
    assert _collect(answers) == expected, f"expected {expected!r}"


def test_collect_git_facts_records_a_checkout_that_moves_during_collection() -> None:
    """A move after the branch snapshot leaves facts the gate must refuse.

    ``collect_git_facts`` snapshots the branch before it reads the upstream,
    so a checkout that moves in between leaves the old branch in
    ``facts.branch``. The adapter's liveness check then sees a different live
    branch and refuses, rather than comparing another branch's HEAD with the
    upstream the facts name.
    """
    with (
        _git_facts_plumbing(
            _PlumbingAnswers(
                upstream_ref=("origin/other", None),
                # The upstream read happens after the move, so it describes the
                # new branch while ``facts.branch`` still names the old one.
                resolved_upstream=("origin", "refs/heads/other", None),
                merge_base_result=(None, None),
            )
        ),
        mock.patch(
            "post_turn_quality_stop_hook.upstream.current_branch",
            return_value=("other", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.upstream.run",
            return_value=_completed(0, stdout="head\n"),
        ),
        mock.patch("post_turn_quality_stop_hook.upstream.fetch_upstream_head") as fetch,
        mock.patch(
            "post_turn_quality_stop_hook.upstream.has_unpushed_commits"
        ) as ahead,
    ):
        facts = collect_git_facts(REPO, Config())
        comparison = upstream_mod.GitUpstreamHeadSource(
            REPO,
            facts,
            refresh_upstream=True,
            fetch_timeout_seconds=10.0,
            on_warning=lambda _message: None,
        ).refresh_comparison()

    assert facts == dataclasses.replace(
        _BASE_FACTS,
        upstream_ref="origin/other",
        local_base_commit=None,
        upstream_branch="other",
        upstream_merge_ref="refs/heads/other",
    ), f"unexpected collected facts: {facts!r}"
    fetch.assert_not_called()
    ahead.assert_not_called()
    assert isinstance(comparison, upstream_mod.UpstreamComparison), (
        f"a moving checkout must still produce a comparison, got {comparison!r}"
    )
    assert comparison.ahead is None, (
        "a checkout that moved during collection must not yield an ahead result"
    )
    assert comparison.error is not None, "the movement must be reported as an error"
    assert "moved from feature to other" in str(comparison.error), (
        f"the move must be named in the error, got {comparison.error!r}"
    )


class TestLocalRef:
    """The remote-tracking ref is built only when both parts exist."""

    @pytest.mark.parametrize(
        ("primary_remote", "branch", "expected"),
        [
            ("fork", "develop", "fork/develop"),
            (None, "develop", None),
            ("fork", None, None),
            (None, None, None),
        ],
        ids=("both", "no-remote", "no-branch", "neither"),
    )
    def test_requires_both_parts(
        self,
        primary_remote: str | None,
        branch: str | None,
        expected: str | None,
    ) -> None:
        """A missing remote or branch yields no local ref."""
        assert _local_ref(primary_remote, branch) == expected, f"expected {expected!r}"


class TestDefaultBaseRef:
    """The configured default base is verified before it is returned."""

    def test_without_a_primary_remote_returns_none(self) -> None:
        """No primary remote means no candidate to verify."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.verify_ref"
        ) as verify_ref:
            result = _default_base_ref(REPO, None, "develop")

        assert result is None, f"expected None, got {result!r}"
        verify_ref.assert_not_called()

    @pytest.mark.parametrize(
        ("verified", "expected"),
        [(True, "fork/develop"), (False, None)],
        ids=("verified", "unverified"),
    )
    def test_returns_the_candidate_only_when_verified(
        self, verified: bool, expected: str | None
    ) -> None:
        """Verification decides whether the candidate ref is usable."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.verify_ref",
            return_value=(verified, None),
        ) as verify_ref:
            result = _default_base_ref(REPO, "fork", "develop")

        assert result == expected, f"expected {expected!r}, got {result!r}"
        verify_ref.assert_called_once_with(REPO, "fork/develop")


class TestUpstreamBranchName:
    """The display name strips only the branch namespace."""

    @pytest.mark.parametrize(
        ("merge_ref", "expected"),
        [
            (None, None),
            ("refs/heads/feature", "feature"),
            ("refs/heads/team/feature", "team/feature"),
            ("refs/tags/v1", "refs/tags/v1"),
        ],
        ids=("absent", "feature", "nested", "other-namespace"),
    )
    def test_strips_only_the_heads_prefix(
        self, merge_ref: str | None, expected: str | None
    ) -> None:
        """Only a branch ref loses its leading namespace."""
        assert _short_branch_name(merge_ref) == expected, f"expected {expected!r}"


class TestMergeBaseOrNone:
    """The merge-base helper asks Git only for a usable ref."""

    def test_a_missing_ref_returns_none_without_a_query(self) -> None:
        """No ref means no merge base and no Git call."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base"
        ) as merge_base:
            result = _merge_base_or_none(REPO, None)

        assert result is None, f"expected None, got {result!r}"
        merge_base.assert_not_called()

    def test_a_ref_is_compared_with_head(self) -> None:
        """A usable ref is passed to the merge-base query."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base",
            return_value=("abc123", None),
        ) as merge_base:
            result = _merge_base_or_none(REPO, "origin/feature")

        assert result == "abc123", f"expected abc123, got {result!r}"
        merge_base.assert_called_once_with(REPO, "origin/feature")
