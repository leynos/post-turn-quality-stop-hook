"""The log-only repository facts never change the decision.

A fact that cannot be read is withheld and the record names one bounded
failure. The branch and commit are published only as a pair read from one
checkout state, so the record never joins one branch to another's commit.
"""

from __future__ import annotations

import json
import typing as typ

from observer_support import RecordingObserver as _RecordingObserver
from observer_support import no_warnings
from pipeline_logging_support import (
    REPO,
    events_of,
)
from quality_support import UnusedRepositoryFacts

from post_turn_quality_stop_hook import repository_facts as facts_mod
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.observer import NullObserver
from post_turn_quality_stop_hook.state import GitFacts

if typ.TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Repository facts
# ---------------------------------------------------------------------------


class _ScriptedFactsSource:
    """Repository-fact source answering from prepared values.

    ``branches`` and ``heads`` are consumed in call order, so a test can model
    the checkout moving between the initial read and the recheck around the
    unpushed query.
    """

    def __init__(  # ruff:ignore[too-many-parameters]  # each scripted answer is a distinct input.
        self,
        *,
        branches: list[str | None] | None = None,
        heads: list[str | None] | None = None,
        dirty: bool | None = False,
        unpushed: bool | None = False,
        branch_error: HookError | None = None,
        unpushed_error: HookError | None = None,
    ) -> None:
        """Store the scripted answers, consuming iterables as they are read."""
        # The unpushed binding reads the checkout twice: once for the record
        # and once to prove it did not move during the query.
        self._branches = iter(branches or ["feature", "feature"])
        self._heads = iter(heads or ["head", "head"])
        self._dirty = dirty
        self._unpushed = unpushed
        self._branch_error = branch_error
        self._unpushed_error = unpushed_error

    def current_branch(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return the next scripted branch answer and its failure."""
        return next(self._branches), self._branch_error

    def head_commit(self, repo: Path) -> tuple[str | None, HookError | None]:
        """Return the next scripted commit answer."""
        return next(self._heads), None

    def has_uncommitted_changes(
        self, repo: Path
    ) -> tuple[bool | None, HookError | None]:
        """Return the scripted dirty answer."""
        return self._dirty, None

    def is_ahead_of_upstream(
        self, repo: Path, upstream_ref: str
    ) -> tuple[bool | None, HookError | None]:
        """Return the scripted ahead-of-upstream answer and its failure."""
        return self._unpushed, self._unpushed_error


class TestRepositoryFacts:
    """The log-only facts are collected through the observer seam."""

    def test_facts_are_reported_for_an_observing_run(self, tmp_path: Path) -> None:
        """A recorder-backed observer receives the observed facts."""
        observer = _RecordingObserver()
        facts = GitFacts(
            primary_remote="origin",
            upstream_ref="origin/feature",
            pr_base_local_ref=None,
            local_base_commit="base",
            three_way_merge_is_configured=False,
            branch="feature",
        )

        facts_mod.observe_repository_facts(
            observer,
            _ScriptedFactsSource(),
            REPO,
            "origin/main",
            facts,
        )

        observations = events_of(observer, "repository_observed")
        assert len(observations) == 1
        fields = typ.cast("dict[str, object]", observations[0])
        assert fields["branch"] == "feature"
        assert fields["head"] == "head"
        assert fields["dirty"] is False
        assert fields["unpushed"] is False

    def test_a_no_op_observer_skips_the_queries(self) -> None:
        """A run with logging disabled does not pay for the facts."""
        facts_mod.observe_repository_facts(
            NullObserver(no_warnings),
            UnusedRepositoryFacts(),
            REPO,
            "origin/main",
            None,
        )

    def test_an_os_error_is_reported_as_a_bounded_failure(self) -> None:
        """A query that cannot start is recorded, never raised."""

        class _FailingSource(_ScriptedFactsSource):
            """Source whose first query cannot start a process."""

            def current_branch(self, repo: Path) -> tuple[str | None, HookError | None]:
                """Raise the launch failure the observation must contain."""
                message = "boom"
                raise OSError(message)

        observer = _RecordingObserver()
        facts_mod.observe_repository_facts(
            observer, _FailingSource(), REPO, "origin/main", None
        )

        fields = typ.cast(
            "dict[str, object]", events_of(observer, "repository_observed")[0]
        )
        assert fields["error"] == facts_mod.OBSERVATION_FAILED
        assert "boom" not in json.dumps(fields), "the failure text must not be kept"

    def test_a_failed_query_is_reported_as_a_bounded_failure(self) -> None:
        """A query that answers with an error withholds the fields it invalidates.

        The value and its ``HookError`` arrive together, so the observation
        names one bounded failure. The branch and commit are read as a pair, so
        a failed branch read leaves the pair unassociated and both are
        withheld; the independent dirtiness answer is still recorded. The error
        text carries Git diagnostics, so it is never written; the decision is
        untouched.
        """
        observer = _RecordingObserver()
        failure = HookError("current_branch", "fatal: not a git repository")

        facts_mod.observe_repository_facts(
            observer,
            _ScriptedFactsSource(branches=[None, "feature"], branch_error=failure),
            REPO,
            "origin/main",
            None,
        )

        fields = typ.cast(
            "dict[str, object]", events_of(observer, "repository_observed")[0]
        )
        assert fields["error"] == facts_mod.OBSERVATION_FAILED
        assert fields["branch"] is None, "a failed fact is withheld"
        assert fields["head"] is None, (
            "the pair cannot be associated, so the commit is withheld too"
        )
        assert fields["dirty"] is False, "an independent fact is still recorded"
        assert "not a git repository" not in json.dumps(fields), (
            "the Git diagnostic must never reach the durable record"
        )

    def test_a_failed_unpushed_query_is_reported_and_withheld(self) -> None:
        """A failed ahead-of-upstream query leaves the count unknown."""
        observer = _RecordingObserver()

        facts_mod.observe_repository_facts(
            observer,
            _ScriptedFactsSource(
                unpushed=None,
                unpushed_error=HookError("has_unpushed_commits", "rev-list failed"),
            ),
            REPO,
            "origin/main",
            GitFacts(
                primary_remote="origin",
                upstream_ref="origin/feature",
                pr_base_local_ref=None,
                local_base_commit="base",
                three_way_merge_is_configured=False,
                branch="feature",
            ),
        )

        fields = typ.cast(
            "dict[str, object]", events_of(observer, "repository_observed")[0]
        )
        assert fields["error"] == facts_mod.OBSERVATION_FAILED
        assert fields["unpushed"] is None
        assert "rev-list failed" not in json.dumps(fields)


class TestUnpushedFactBinding:
    """The unpushed count describes the branch and commit the record reports."""

    facts = GitFacts(
        primary_remote="origin",
        upstream_ref="origin/feature",
        pr_base_local_ref=None,
        local_base_commit="base",
        three_way_merge_is_configured=False,
        branch="feature",
    )

    def _observe(
        self,
        observer: _RecordingObserver,
        *,
        branches: list[str | None],
        heads: list[str | None],
        unpushed: bool | None = True,
    ) -> dict[str, object]:
        """Run one observation with a scripted branch, head, and unpushed answer."""
        facts_mod.observe_repository_facts(
            observer,
            _ScriptedFactsSource(branches=branches, heads=heads, unpushed=unpushed),
            REPO,
            "origin/main",
            self.facts,
        )
        return typ.cast(
            "dict[str, object]", events_of(observer, "repository_observed")[0]
        )

    def test_the_count_is_kept_when_the_checkout_is_stable(self) -> None:
        """A stable branch and commit keep the count the query reported."""
        observer = _RecordingObserver()

        fields = self._observe(
            observer,
            branches=["feature", "feature"],
            heads=["head", "head"],
        )

        assert fields["unpushed"] is True
        assert fields["branch"] == "feature"
        assert fields["head"] == "head"

    def test_the_count_is_withheld_when_the_branch_moves(self) -> None:
        """A checkout that moves mid-query withholds the value.

        The count would describe the newer branch while the record names the
        older one, so it is withheld rather than reported beside the wrong
        branch.
        """
        observer = _RecordingObserver()

        fields = self._observe(
            observer,
            branches=["feature", "other"],
            heads=["head", "head"],
        )

        assert fields["unpushed"] is None, (
            "a count read across a branch change must be withheld"
        )
        assert fields["branch"] is None, (
            "the pair could not be associated, so the branch is withheld"
        )
        assert fields["head"] is None, (
            "the pair could not be associated, so the commit is withheld"
        )

    def test_the_count_is_withheld_when_the_commit_moves(self) -> None:
        """A commit that moves mid-query withholds the value.

        The clone analogy: the record reports one commit, but the count was
        computed against a ``HEAD`` that has since advanced.
        """
        observer = _RecordingObserver()

        fields = self._observe(
            observer,
            branches=["feature", "feature"],
            heads=["head", "moved"],
        )

        assert fields["unpushed"] is None, (
            "a count read across a HEAD change must be withheld"
        )
        assert fields["head"] is None, (
            "the pair could not be associated, so the commit is withheld"
        )
        assert fields["branch"] is None, (
            "the pair could not be associated, so the branch is withheld"
        )

    def test_a_withheld_count_never_changes_the_other_facts(self) -> None:
        """The observation stays best-effort: only the checkout pair is withheld."""
        observer = _RecordingObserver()

        fields = self._observe(
            observer,
            branches=["feature", "other"],
            heads=["head", "moved"],
        )

        assert fields["unpushed"] is None
        assert fields["branch"] is None
        assert fields["head"] is None
        assert fields["repo_root"] == str(REPO)
        assert fields["base_ref"] == "origin/main"
        assert fields["dirty"] is False
