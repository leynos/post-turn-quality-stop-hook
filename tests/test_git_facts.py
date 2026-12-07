"""Exercise primary remote resolution and collected Git facts."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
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
        assert remote == "upstream"
        assert err is None

    def test_missing_configured_remote_returns_none(self) -> None:
        """Missing configured remote is unavailable rather than fatal."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0, "origin\n")):
            remote, err = git_mod.primary_remote_name(REPO, "upstream")
        assert remote is None
        assert err is None

    def test_origin_wins_when_unconfigured(self) -> None:
        """Origin is selected by default when present."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, "fork\norigin\n")
        ):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote == "origin"
        assert err is None

    def test_first_remote_used_when_origin_absent(self) -> None:
        """Lexicographically first remote is selected when origin is absent."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(0, "zeta\nalpha\n")
        ):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote == "alpha"
        assert err is None

    def test_no_remotes_returns_none(self) -> None:
        """A repository with no remotes has no primary remote."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0, "")):
            remote, err = git_mod.primary_remote_name(REPO, None)
        assert remote is None
        assert err is None


def test_collect_git_facts_uses_upstream_base() -> None:
    """Collected facts include primary remote, upstream, merge-base, and style."""
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("origin", None),
        ) as primary_remote,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=("origin/feature", None),
        ) as get_upstream_ref,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=("origin", "refs/heads/feature", None),
        ) as resolve_upstream,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ) as current_branch,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base",
            return_value=("abc123", None),
        ) as merge_base,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=True,
        ) as three_way,
        mock.patch("post_turn_quality_stop_hook.git_facts.verify_ref") as verify_ref,
    ):
        facts = collect_git_facts(REPO, Config())

    assert facts == GitFacts(
        primary_remote="origin",
        upstream_ref="origin/feature",
        pr_base_local_ref=None,
        local_base_commit="abc123",
        three_way_merge_is_configured=True,
        upstream_remote="origin",
        upstream_branch="feature",
        upstream_merge_ref="refs/heads/feature",
        upstream_error=None,
        branch="feature",
    )
    primary_remote.assert_called_once_with(REPO, None)
    get_upstream_ref.assert_called_once_with(REPO)
    resolve_upstream.assert_called_once_with(REPO)
    current_branch.assert_called_once_with(REPO)
    three_way.assert_called_once_with(REPO)
    verify_ref.assert_not_called()
    merge_base.assert_called_once_with(REPO, "origin/feature")


def test_collect_git_facts_without_primary_remote_does_not_raise() -> None:
    """Absence of a primary remote leaves optional facts unset."""
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=(None, None),
        ) as primary_remote,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=(None, "no upstream"),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=(None, None, None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
        ),
        mock.patch("post_turn_quality_stop_hook.git_facts.verify_ref") as verify_ref,
        mock.patch("post_turn_quality_stop_hook.git_facts.merge_base") as merge_base,
    ):
        facts = collect_git_facts(
            REPO,
            Config(primary_remote="fork", base_branch_default="develop"),
            pr_base_branch="develop",
        )

    assert facts == GitFacts(
        primary_remote=None,
        upstream_ref=None,
        pr_base_local_ref=None,
        local_base_commit=None,
        three_way_merge_is_configured=False,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
        upstream_error=None,
        branch="feature",
    )
    primary_remote.assert_called_once_with(REPO, "fork")
    verify_ref.assert_not_called()
    merge_base.assert_not_called()


def test_collect_git_facts_prefers_the_pull_request_base_ref() -> None:
    """A PR base outranks the upstream and is verified by using it."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("fork", None),
        ) as primary_remote,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=("fork/feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=("fork", "refs/heads/feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base",
            return_value=("abc123", None),
        ) as merge_base,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=True,
        ),
        mock.patch("post_turn_quality_stop_hook.git_facts.verify_ref") as verify_ref,
    ):
        facts = collect_git_facts(REPO, config, pr_base_branch="develop")

    assert facts == GitFacts(
        primary_remote="fork",
        upstream_ref="fork/feature",
        pr_base_local_ref="fork/develop",
        local_base_commit="abc123",
        three_way_merge_is_configured=True,
        upstream_remote="fork",
        upstream_branch="feature",
        upstream_merge_ref="refs/heads/feature",
        upstream_error=None,
        branch="feature",
    )
    primary_remote.assert_called_once_with(REPO, "fork")
    verify_ref.assert_not_called()
    merge_base.assert_called_once_with(REPO, "fork/develop")


def test_collect_git_facts_verifies_the_configured_default_base() -> None:
    """The configured default is used only after verifying its remote ref."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("fork", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=(None, "no upstream"),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=(None, None, None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.verify_ref",
            return_value=(True, None),
        ) as verify_ref,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base",
            return_value=("abc123", None),
        ) as merge_base,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
        ),
    ):
        facts = collect_git_facts(REPO, config)

    assert facts == GitFacts(
        primary_remote="fork",
        upstream_ref=None,
        pr_base_local_ref=None,
        local_base_commit="abc123",
        three_way_merge_is_configured=False,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
        upstream_error=None,
        branch="feature",
    )
    verify_ref.assert_called_once_with(REPO, "fork/develop")
    merge_base.assert_called_once_with(REPO, "fork/develop")


def test_collect_git_facts_skips_a_default_base_that_does_not_verify() -> None:
    """An unverifiable default leaves the base commit unset."""
    config = Config(primary_remote="fork", base_branch_default="develop")
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("fork", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=(None, "no upstream"),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=(None, None, None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.verify_ref",
            return_value=(False, None),
        ) as verify_ref,
        mock.patch("post_turn_quality_stop_hook.git_facts.merge_base") as merge_base,
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
        ),
    ):
        facts = collect_git_facts(REPO, config)

    assert facts == GitFacts(
        primary_remote="fork",
        upstream_ref=None,
        pr_base_local_ref=None,
        local_base_commit=None,
        three_way_merge_is_configured=False,
        upstream_remote=None,
        upstream_branch=None,
        upstream_merge_ref=None,
        upstream_error=None,
        branch="feature",
    )
    verify_ref.assert_called_once_with(REPO, "fork/develop")
    merge_base.assert_not_called()


def test_collect_git_facts_records_upstream_resolution_error() -> None:
    """An unreadable upstream config is surfaced rather than discarded."""
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("origin", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=(None, "no upstream"),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=(
                None,
                None,
                HookError("resolve_upstream", "fatal: bad config"),
            ),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
        ),
    ):
        facts = collect_git_facts(REPO, Config())

    assert facts.upstream_remote is None
    assert facts.upstream_branch is None
    assert facts.upstream_error is not None
    assert facts.upstream_error.message == "fatal: bad config"
    assert facts.branch == "feature"


def test_collect_git_facts_records_a_detached_head() -> None:
    """A stable detached HEAD has no branch and no configured upstream."""
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("origin", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=(None, "no upstream"),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=(None, None, None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=(None, None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
        ),
    ):
        facts = collect_git_facts(REPO, Config())

    assert facts.branch is None, "a detached HEAD must leave the branch unset"
    assert facts.upstream_ref is None, "a detached HEAD has no tracking ref"
    assert facts.upstream_remote is None, "a detached HEAD has no upstream remote"
    assert facts.upstream_branch is None, "a detached HEAD has no upstream branch"
    assert facts.upstream_merge_ref is None, "a detached HEAD has no upstream ref"


def test_collect_git_facts_records_a_checkout_that_moves_during_collection() -> None:
    """A move after the branch snapshot leaves facts the gate must refuse.

    ``collect_git_facts`` snapshots the branch before it reads the upstream,
    so a checkout that moves in between leaves the old branch in
    ``facts.branch``. The adapter's liveness check then sees a different live
    branch and refuses, rather than comparing another branch's HEAD with the
    upstream the facts name.
    """
    with (
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.primary_remote_name",
            return_value=("origin", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.get_upstream_ref",
            return_value=("origin/other", None),
        ),
        # The upstream read happens after the move, so it describes the new
        # branch while ``facts.branch`` still names the old one.
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.resolve_upstream",
            return_value=("origin", "refs/heads/other", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.current_branch",
            return_value=("feature", None),
        ),
        mock.patch(
            "post_turn_quality_stop_hook.git_facts.is_three_way_merge_configured",
            return_value=False,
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

    assert facts.branch == "feature", "the stale snapshot must keep the old branch"
    assert facts.upstream_branch == "other", (
        "the upstream read after the move must describe the new branch"
    )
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
        assert _local_ref(primary_remote, branch) == expected


class TestDefaultBaseRef:
    """The configured default base is verified before it is returned."""

    def test_without_a_primary_remote_returns_none(self) -> None:
        """No primary remote means no candidate to verify."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.verify_ref"
        ) as verify_ref:
            result = _default_base_ref(REPO, None, "develop")

        assert result is None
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

        assert result == expected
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
        assert _short_branch_name(merge_ref) == expected


class TestMergeBaseOrNone:
    """The merge-base helper asks Git only for a usable ref."""

    def test_a_missing_ref_returns_none_without_a_query(self) -> None:
        """No ref means no merge base and no Git call."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base"
        ) as merge_base:
            result = _merge_base_or_none(REPO, None)

        assert result is None
        merge_base.assert_not_called()

    def test_a_ref_is_compared_with_head(self) -> None:
        """A usable ref is passed to the merge-base query."""
        with mock.patch(
            "post_turn_quality_stop_hook.git_facts.merge_base",
            return_value=("abc123", None),
        ) as merge_base:
            result = _merge_base_or_none(REPO, "origin/feature")

        assert result == "abc123"
        merge_base.assert_called_once_with(REPO, "origin/feature")
