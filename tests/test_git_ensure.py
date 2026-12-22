"""Exercise remote-tracking ref and base-ref resolution."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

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


def _error() -> object:
    """Return the failure a rejected fetch would report."""
    return git_mod.hook_error("fetch_remote_branch", "the fetch failed")


class TestEnsureRemoteBranchRef:
    """Tests for ensure_remote_branch_ref().

    The third result reports a fetch that completed, never one that was merely
    requested. ``always_fetch`` asks for a fetch; a request that fails or
    cannot start must not be reported as a refresh of the tracking ref.
    """

    def _with_refs(
        self,
        *,
        present: list[bool],
        fetch_ok: bool,
    ) -> typ.Any:  # ruff: ignore[any-type] - a patched context manager
        """Patch the ref check and the fetch, returning the four answers."""
        answers = iter(present)
        return mock.patch.multiple(
            git_mod,
            ref_exists=mock.Mock(side_effect=lambda *_: (next(answers), None)),
            fetch_remote_branch=mock.Mock(
                return_value=(fetch_ok, None if fetch_ok else _error())
            ),
        )

    def test_a_forced_fetch_that_succeeds_reports_true(self) -> None:
        """A completed fetch sets the third value."""
        with self._with_refs(present=[True], fetch_ok=True):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True), (
            "a completed forced fetch must report success"
        )

    def test_a_forced_fetch_that_fails_reports_false(self) -> None:
        """A requested fetch that failed is not reported as completed."""
        with self._with_refs(present=[], fetch_ok=False):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert ok is False, "a failed forced fetch must report failure"
        assert err is not None, "a failed forced fetch must explain itself"
        assert fetched is False, (
            "the request was not a completed fetch, so it must not be reported"
        )

    def test_an_already_present_ref_without_a_fetch_reports_false(self) -> None:
        """An on-demand check that finds the ref fetches nothing."""
        with self._with_refs(present=[True], fetch_ok=True):
            ok, _err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )
        assert (ok, fetched) == (True, False), (
            "an existing ref must not report a completed fetch"
        )

    def test_a_missing_ref_is_fetched_on_demand(self) -> None:
        """Without ``always_fetch`` a missing ref triggers exactly one fetch."""
        ref = "refs/remotes/upstream/feature/x"
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (True, None)]
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, True), (
            "an on-demand fetch must report completion"
        )
        assert ref_check.call_args_list == [
            mock.call(REPO, ref),
            mock.call(REPO, ref),
        ], "the ref must be checked before and after the fetch"
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_always_fetch_skips_the_pre_fetch_check(self) -> None:
        """A forced fetch runs even though the tracking ref already exists."""
        ref = "refs/remotes/upstream/feature/x"
        with (
            mock.patch.object(
                git_mod, "ref_exists", return_value=(True, None)
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True), (
            "a forced fetch must report completion"
        )
        ref_check.assert_called_once_with(REPO, ref)
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_a_ref_check_error_stops_before_fetching(self) -> None:
        """A failed pre-fetch check is returned without attempting a fetch."""
        failure = HookError("ref_exists", "git show-ref failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, failure)]
            ) as ref_check,
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, False), (
            "a failed ref check must stop before fetching"
        )
        assert err is failure, "the original check failure must be returned"
        ref_check.assert_called_once_with(REPO, "refs/remotes/upstream/feature/x")
        fetch.assert_not_called()

    def test_a_failed_on_demand_fetch_reports_no_completed_fetch(self) -> None:
        """A fetch that fails after the check must not claim a refresh."""
        failure = HookError("fetch_remote_branch", "the fetch failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None)]
            ) as ref_check,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(False, failure)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, False), (
            "a failed on-demand fetch must not claim completion"
        )
        assert err is failure, "the original fetch failure must be returned"
        ref_check.assert_called_once_with(REPO, "refs/remotes/upstream/feature/x")
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=None)

    def test_a_ref_still_missing_after_a_fetch_is_reported(self) -> None:
        """A successful fetch that did not create the ref is a failure."""
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (False, None)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert ok is False, "a still-missing ref must report failure"
        assert err is not None, "a still-missing ref must explain itself"
        assert err.operation == "ensure_remote_branch_ref", (
            "the failure must name the ensure helper"
        )
        assert str(err) == "upstream/feature/x still missing after fetch", (
            "the failure must say the ref is still missing"
        )
        assert fetched is True, "the completed fetch must still be reported"

    def test_a_post_fetch_check_error_keeps_the_fetched_flag(self) -> None:
        """A failed check after a successful fetch reports the fetch."""
        failure = HookError("ref_exists", "git show-ref failed")
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (False, failure)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "a post-fetch check failure must keep the completed-fetch flag"
        )
        assert err is failure, "the original check failure must be returned"

    def test_the_observer_is_forwarded_to_the_fetch(self) -> None:
        """The observer reaches the fetch instead of being dropped."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ref_exists", side_effect=[(False, None), (True, None)]
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False, observer=observer
            )
        assert (ok, err, fetched) == (True, None, True), (
            "an observed fetch must report completion"
        )
        fetch.assert_called_once_with(REPO, "upstream", "feature/x", observer=observer)

    def test_the_check_fetch_check_order_is_pinned(self) -> None:
        """An on-demand ensure checks, fetches, then checks again."""
        events: list[str] = []
        answers = iter([(False, None), (True, None)])

        def check(*_args: object) -> tuple[bool, HookError | None]:
            """Record one ref check and return the next scripted answer."""
            events.append("check")
            return next(answers)

        def fetch(*_args: object, **_kwargs: object) -> tuple[bool, HookError | None]:
            """Record the fetch and report success."""
            events.append("fetch")
            return True, None

        with (
            mock.patch.object(git_mod, "ref_exists", side_effect=check),
            mock.patch.object(git_mod, "fetch_remote_branch", side_effect=fetch),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "upstream", "feature/x", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, True), (
            "the ordered on-demand fetch must report completion"
        )
        assert events == ["check", "fetch", "check"], (
            "the helper must check, fetch, then check again"
        )


class TestEnsureBaseRef:
    """Tests for ensure_base_ref()'s prefix split and delegation."""

    def test_the_default_primary_remote_ensures_then_verifies(self) -> None:
        """``origin/main`` is ensured through origin and then verified."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, True), (
            "the primary-remote path must report the fetched state"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "main", always_fetch=True, observer=None
        )
        verify.assert_called_once_with(REPO, "origin/main")

    def test_a_custom_remote_and_slashed_branch_are_split_once(self) -> None:
        """``upstream/feature/x`` removes exactly the custom remote prefix."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "upstream/feature/x",
                always_fetch=False,
                primary_remote="upstream",
                observer=observer,
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the custom remote and slashed branch must resolve"
        )
        ensure.assert_called_once_with(
            REPO,
            "upstream",
            "feature/x",
            always_fetch=False,
            observer=observer,
        )
        verify.assert_called_once_with(REPO, "upstream/feature/x")

    def test_a_repeated_prefix_is_removed_only_once(self) -> None:
        """``origin/origin/main`` delegates the branch ``origin/main``."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/origin/main", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the repeated prefix must be removed only once"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "origin/main", always_fetch=False, observer=None
        )
        verify.assert_called_once_with(REPO, "origin/origin/main")

    def test_a_failed_ensure_is_returned_before_verification(self) -> None:
        """An ensure failure ends the helper without a second check."""
        failure = HookError("fetch_remote_branch", "the fetch failed")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(False, failure, True),
            ),
            mock.patch.object(git_mod, "verify_ref") as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "an ensure failure must return before verification"
        )
        assert err is failure, "the original ensure failure must be returned"
        verify.assert_not_called()

    def test_a_failed_verification_keeps_the_fetched_flag(self) -> None:
        """A fetch can complete even when the base still cannot resolve."""
        failure = HookError("verify_ref", "Cannot resolve origin/main")
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ),
            mock.patch.object(
                git_mod, "verify_ref", return_value=(False, failure)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, failure, True), (
            "a failed verification must keep the fetched flag"
        )
        assert err is failure, "the original verification failure must be returned"
        verify.assert_called_once_with(REPO, "origin/main")

    @pytest.mark.parametrize(
        "base_ref",
        ["origin", "originx/main", "refs/remotes/origin/main", "main"],
        ids=["remote-name-only", "near-prefix", "fully-qualified", "local"],
    )
    def test_a_base_that_is_not_the_remote_prefix_is_verified_directly(
        self, base_ref: str
    ) -> None:
        """Only ``<primary-remote>/`` selects the fetch path, even when forced."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, base_ref, always_fetch=True
            )
        assert (ok, err, fetched) == (True, None, False), (
            "a near-prefix base must verify without fetching"
        )
        verify.assert_called_once_with(REPO, base_ref)
        ensure.assert_not_called()

    def test_a_base_for_another_remote_is_verified_directly(self) -> None:
        """A base naming a different remote bypasses the primary-remote path."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=True,
                primary_remote="upstream",
            )
        assert (ok, err, fetched) == (True, None, False), (
            "a base for another remote must verify without fetching"
        )
        verify.assert_called_once_with(REPO, "origin/main")
        ensure.assert_not_called()

    def test_a_direct_verification_failure_is_returned(self) -> None:
        """A local base reports the verification error unchanged."""
        failure = HookError("verify_ref", "Cannot resolve main")
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)
        assert (ok, err, fetched) == (False, failure, False), (
            "a direct verification failure must not fetch"
        )
        assert err is failure, "the original verification failure must be returned"

    def test_a_silent_direct_verification_failure_gets_the_base_fallback(
        self,
    ) -> None:
        """A checker that reports no error still names the unresolved base."""
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, None)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)
        assert ok is False, "an unresolved base must report failure"
        assert err is not None, "an unresolved base must explain itself"
        assert err.operation == "ensure_base_ref", (
            "the fallback must name ensure_base_ref"
        )
        assert str(err) == "Cannot resolve base ref 'main'", (
            "the fallback must name the unresolved base"
        )
        assert fetched is False, "the direct path must not report a fetch"

    def test_a_silent_primary_verification_failure_adds_no_fallback(self) -> None:
        """The remote-prefix path returns verify_ref's silent failure as-is."""
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, True)
            ),
            mock.patch.object(git_mod, "verify_ref", return_value=(False, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )
        assert (ok, err, fetched) == (False, None, True), (
            "a silent primary verification failure must add no fallback"
        )

    def test_the_ensure_verify_order_is_pinned(self) -> None:
        """The remote-prefix path ensures the branch before verifying it."""
        events: list[str] = []

        def ensure(
            *_args: object, **_kwargs: object
        ) -> tuple[bool, HookError | None, bool]:
            """Record the ensure call and report success."""
            events.append("ensure")
            return True, None, False

        def verify(*_args: object) -> tuple[bool, HookError | None]:
            """Record the verification call and report success."""
            events.append("verify")
            return True, None

        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref", side_effect=ensure),
            mock.patch.object(git_mod, "verify_ref", side_effect=verify),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=False
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the ordered ensure path must succeed"
        )
        assert events == ["ensure", "verify"], (
            "the helper must ensure before it verifies"
        )

    def test_the_observer_is_forwarded_to_the_ensure(self) -> None:
        """The observer reaches the remote-branch helper unchanged."""
        observer = _Observer()
        with (
            mock.patch.object(
                git_mod, "ensure_remote_branch_ref", return_value=(True, None, False)
            ) as ensure,
            mock.patch.object(git_mod, "verify_ref", return_value=(True, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=False,
                observer=observer,
            )
        assert (ok, err, fetched) == (True, None, False), (
            "the forwarded observer must not change the result"
        )
        ensure.assert_called_once_with(
            REPO, "origin", "main", always_fetch=False, observer=observer
        )


class _Observer:
    """Fetch observer that reports no progress token."""

    def fetch_started(self) -> None:
        """Report a fetch start without a token."""
        return

    def fetch_finished(self, token: None, exit_code: int) -> None:
        """Accept a fetch finish callback without recording it."""
        del token, exit_code
