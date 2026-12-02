"""Exercise ref resolution, verification and fetch policy plumbing."""

from __future__ import annotations

import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import git as git_mod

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


class _NoopFetchObserver:
    """Fetch observer that records nothing but satisfies the fetch port."""

    def fetch_started(self) -> None:
        """Return no token."""

    def fetch_finished(self, token: None, exit_code: int) -> None:
        """Accept a finish notification."""


# ---------------------------------------------------------------------------
# ensure_remote_branch_ref
# ---------------------------------------------------------------------------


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
    ) -> typ.Any:  # noqa: ANN401 - a patched context manager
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
            "TestEnsureRemoteBranchRef::test_a_forced_fetch_that_succeeds_reports"
            "_true contract"
        )

    def test_a_forced_fetch_that_fails_reports_false(self) -> None:
        """A requested fetch that failed is not reported as completed."""
        with self._with_refs(present=[], fetch_ok=False):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )
        assert ok is False, (
            "TestEnsureRemoteBranchRef::test_a_forced_fetch_that_fails_reports_fa"
            "lse contract"
        )
        assert err is not None, (
            "TestEnsureRemoteBranchRef::test_a_forced_fetch_that_fails_reports_fa"
            "lse contract"
        )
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
            "TestEnsureRemoteBranchRef::test_an_already_present_ref_without_a_fet"
            "ch_reports_false contract"
        )


def _error() -> object:
    """Return the failure a rejected fetch would report."""
    return git_mod.hook_error("fetch_remote_branch", "the fetch failed")


class TestEnsureRemoteBranchRefPlumbing:
    """The ref checks and fetch receive the exact ref and arguments."""

    _REF = "refs/remotes/origin/main"

    def test_an_existing_ref_is_checked_with_the_qualified_name(self) -> None:
        """An on-demand check reads the fully qualified remote-tracking ref."""
        with (
            mock.patch.object(
                git_mod, "ref_exists", return_value=(True, None)
            ) as ref_exists,
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch_branch,
        ):
            result = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )

        assert result == (True, None, False), (
            "TestEnsureRemoteBranchRefPlumbing::test_an_existing_ref_is_checked_w"
            "ith_the_qualified_name contract"
        )
        ref_exists.assert_called_once_with(REPO, self._REF)
        fetch_branch.assert_not_called()

    def test_a_missing_ref_fetches_then_checks_the_same_ref(self) -> None:
        """A fetch completes before the tracking ref is checked again."""
        observer = _NoopFetchObserver()
        with (
            mock.patch.object(
                git_mod,
                "ref_exists",
                side_effect=[(False, None), (True, None)],
            ) as ref_exists,
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ) as fetch_branch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False, observer=observer
            )

        assert (ok, err, fetched) == (True, None, True), (
            "TestEnsureRemoteBranchRefPlumbing::test_a_missing_ref_fetches_then_c"
            "hecks_the_same_ref contract"
        )
        assert ref_exists.call_args_list == [
            mock.call(REPO, self._REF),
            mock.call(REPO, self._REF),
        ], f"both checks must name the same ref, got {ref_exists.call_args_list!r}"
        fetch_branch.assert_called_once_with(REPO, "origin", "main", observer=observer)

    def test_a_fetch_that_fails_does_not_claim_a_refresh(self) -> None:
        """A requested fetch that failed is reported as not completed."""
        failure = _error()
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, None)),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(False, failure)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_fetch_that_fails_does_not_"
            "claim_a_refresh contract"
        )
        assert err is failure, "the fetch's own failure must be returned"
        assert fetched is False, "a failed fetch is not a completed refresh"

    def test_a_ref_still_missing_after_fetch_is_an_error(self) -> None:
        """A successful fetch that leaves the ref missing is reported exactly."""
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, None)),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_ref_still_missing_after_fe"
            "tch_is_an_error contract"
        )
        assert fetched is True, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_ref_still_missing_after_fe"
            "tch_is_an_error contract"
        )
        assert err is not None, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_ref_still_missing_after_fe"
            "tch_is_an_error contract"
        )
        assert (err.operation, err.message) == (
            "ensure_remote_branch_ref",
            "origin/main still missing after fetch",
        ), (
            "TestEnsureRemoteBranchRefPlumbing::test_a_ref_still_missing_after_fe"
            "tch_is_an_error contract"
        )

    def test_a_pre_fetch_ref_error_stops_before_fetching(self) -> None:
        """A failed ref check is returned unchanged and starts no fetch."""
        failure = git_mod.hook_error("ref_exists", "fatal: bad ref")
        with (
            mock.patch.object(git_mod, "ref_exists", return_value=(False, failure)),
            mock.patch.object(git_mod, "fetch_remote_branch") as fetch_branch,
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=False
            )

        assert (ok, err, fetched) == (False, failure, False), (
            "TestEnsureRemoteBranchRefPlumbing::test_a_pre_fetch_ref_error_stops_"
            "before_fetching contract"
        )
        fetch_branch.assert_not_called()

    def test_a_post_fetch_ref_error_keeps_the_fetched_flag(self) -> None:
        """A ref check that failed after a fetch still reports the refresh."""
        failure = git_mod.hook_error("ref_exists", "fatal: bad ref")
        with (
            mock.patch.object(
                git_mod,
                "ref_exists",
                return_value=(False, failure),
            ),
            mock.patch.object(
                git_mod, "fetch_remote_branch", return_value=(True, None)
            ),
        ):
            ok, err, fetched = git_mod.ensure_remote_branch_ref(
                REPO, "origin", "main", always_fetch=True
            )

        assert ok is False, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_post_fetch_ref_error_keeps"
            "_the_fetched_flag contract"
        )
        assert err is failure, (
            "TestEnsureRemoteBranchRefPlumbing::test_a_post_fetch_ref_error_keeps"
            "_the_fetched_flag contract"
        )
        assert fetched is True, "the completed fetch must still be reported"


# ---------------------------------------------------------------------------
# ensure_base_ref
# ---------------------------------------------------------------------------


class TestEnsureBaseRef:
    """Tests for ensure_base_ref() and its two resolution paths."""

    def test_a_remote_base_ref_ensures_the_branch_then_verifies_it(self) -> None:
        """A remote-tracking base ref is fetched-or-found, then verified."""
        observer = _NoopFetchObserver()
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, True),
            ) as ensure_branch,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO,
                "origin/main",
                always_fetch=True,
                primary_remote="origin",
                observer=observer,
            )

        assert (ok, err, fetched) == (True, None, True), (
            "TestEnsureBaseRef::test_a_remote_base_ref_ensures_the_branch_then_ve"
            "rifies_it contract"
        )
        ensure_branch.assert_called_once_with(
            REPO, "origin", "main", always_fetch=True, observer=observer
        )
        verify.assert_called_once_with(REPO, "origin/main")

    def test_a_custom_primary_remote_names_the_remote_branch(self) -> None:
        """The configured primary remote supplies both the prefix and fetch."""
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, False),
            ) as ensure_branch,
            mock.patch.object(git_mod, "verify_ref", return_value=(True, None)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "upstream/main", always_fetch=False, primary_remote="upstream"
            )

        assert (ok, err, fetched) == (True, None, False), (
            "TestEnsureBaseRef::test_a_custom_primary_remote_names_the_remote_bra"
            "nch contract"
        )
        ensure_branch.assert_called_once_with(
            REPO, "upstream", "main", always_fetch=False, observer=None
        )

    def test_a_remote_fetch_failure_is_returned_unchanged(self) -> None:
        """A failed ensure stops before the ref is verified."""
        failure = git_mod.hook_error("ensure_remote_branch_ref", "fetch failed")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(False, failure, False),
            ),
            mock.patch.object(git_mod, "verify_ref") as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )

        assert (ok, err, fetched) == (False, failure, False), (
            "TestEnsureBaseRef::test_a_remote_fetch_failure_is_returned_unchanged"
            " contract"
        )
        verify.assert_not_called()

    def test_a_remote_verify_failure_keeps_the_fetched_flag(self) -> None:
        """A successful ensure still reports a later verification failure."""
        failure = git_mod.hook_error("verify_ref", "Cannot resolve origin/main")
        with (
            mock.patch.object(
                git_mod,
                "ensure_remote_branch_ref",
                return_value=(True, None, True),
            ),
            mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)),
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "origin/main", always_fetch=True
            )

        assert (ok, err, fetched) == (False, failure, True), (
            "TestEnsureBaseRef::test_a_remote_verify_failure_keeps_the_fetched_fl"
            "ag contract"
        )

    def test_a_local_ref_is_verified_without_fetching(self) -> None:
        """A ref that is not a remote-tracking ref is only verified."""
        with (
            mock.patch.object(git_mod, "ensure_remote_branch_ref") as ensure_branch,
            mock.patch.object(
                git_mod, "verify_ref", return_value=(True, None)
            ) as verify,
        ):
            ok, err, fetched = git_mod.ensure_base_ref(
                REPO, "main", always_fetch=True, primary_remote="origin"
            )

        assert (ok, err, fetched) == (True, None, False), (
            "TestEnsureBaseRef::test_a_local_ref_is_verified_without_fetching contract"
        )
        ensure_branch.assert_not_called()
        verify.assert_called_once_with(REPO, "main")

    def test_a_local_ref_failure_uses_the_verify_error(self) -> None:
        """A failed local verification reports its own error."""
        failure = git_mod.hook_error("verify_ref", "Cannot resolve main")
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, failure)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)

        assert (ok, err, fetched) == (False, failure, False), (
            "TestEnsureBaseRef::test_a_local_ref_failure_uses_the_verify_error contract"
        )

    def test_a_local_ref_failure_without_an_error_uses_the_default(self) -> None:
        """A bare negative answer is explained by the operation itself."""
        with mock.patch.object(git_mod, "verify_ref", return_value=(False, None)):
            ok, err, fetched = git_mod.ensure_base_ref(REPO, "main", always_fetch=False)

        assert ok is False, (
            "TestEnsureBaseRef::test_a_local_ref_failure_without_an_error_uses_th"
            "e_default contract"
        )
        assert fetched is False, (
            "TestEnsureBaseRef::test_a_local_ref_failure_without_an_error_uses_th"
            "e_default contract"
        )
        assert err is not None, (
            "TestEnsureBaseRef::test_a_local_ref_failure_without_an_error_uses_th"
            "e_default contract"
        )
        assert (err.operation, err.message) == (
            "ensure_base_ref",
            "Cannot resolve base ref 'main'",
        ), (
            "TestEnsureBaseRef::test_a_local_ref_failure_without_an_error_uses_th"
            "e_default contract"
        )


# ---------------------------------------------------------------------------
# ref_exists
# ---------------------------------------------------------------------------


class TestRefExists:
    """Tests for ref_exists()."""

    def test_an_existing_ref_uses_the_exact_command(self) -> None:
        """A resolvable ref is reported with no error."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0)) as run:
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert (ok, err) == (True, None), (
            "TestRefExists::test_an_existing_ref_uses_the_exact_command contract"
        )
        run.assert_called_once_with(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], REPO
        )

    def test_a_missing_ref_is_not_an_error(self) -> None:
        """Status 1 is Git's own negative answer, not a failure."""
        with mock.patch.object(git_mod, "run", return_value=_completed(1)) as run:
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert (ok, err) == (False, None), (
            "TestRefExists::test_a_missing_ref_is_not_an_error contract"
        )
        run.assert_called_once_with(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], REPO
        )

    @pytest.mark.parametrize(
        ("result", "message"),
        [
            (
                _completed(128, stderr="fatal: bad ref", stdout="ignored"),
                "fatal: bad ref",
            ),
            (_completed(128, stdout="output only\n"), "output only"),
            (_completed(128), "git show-ref failed"),
        ],
        ids=["stderr-preferred", "stdout-fallback", "default-message"],
    )
    def test_an_error_reports_the_available_output(
        self, result: subprocess.CompletedProcess[str], message: str
    ) -> None:
        """Any status other than 0 or 1 is an undetermined answer."""
        with mock.patch.object(git_mod, "run", return_value=result):
            ok, err = git_mod.ref_exists(REPO, "refs/heads/main")

        assert ok is False, (
            "TestRefExists::test_an_error_reports_the_available_output contract"
        )
        assert err is not None, (
            "TestRefExists::test_an_error_reports_the_available_output contract"
        )
        assert (err.operation, err.message) == ("ref_exists", message), (
            "TestRefExists::test_an_error_reports_the_available_output contract"
        )


# ---------------------------------------------------------------------------
# verify_ref
# ---------------------------------------------------------------------------


class TestVerifyRef:
    """Tests for verify_ref()."""

    def test_a_resolvable_ref_uses_the_exact_command(self) -> None:
        """A ref that resolves is reported with no error."""
        with mock.patch.object(git_mod, "run", return_value=_completed(0)) as run:
            ok, err = git_mod.verify_ref(REPO, "origin/main")

        assert (ok, err) == (True, None), (
            "TestVerifyRef::test_a_resolvable_ref_uses_the_exact_command contract"
        )
        run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--quiet", "origin/main"], REPO
        )

    @pytest.mark.parametrize("returncode", [1, 128], ids=["missing", "error"])
    def test_an_unresolvable_ref_is_reported_exactly(self, returncode: int) -> None:
        """Every non-zero status is the same undetermined answer."""
        with mock.patch.object(
            git_mod, "run", return_value=_completed(returncode)
        ) as run:
            ok, err = git_mod.verify_ref(REPO, "origin/main")

        assert ok is False, f"status {returncode} must not resolve the ref"
        assert err is not None, (
            "TestVerifyRef::test_an_unresolvable_ref_is_reported_exactly contract"
        )
        assert (err.operation, err.message) == (
            "verify_ref",
            "Cannot resolve origin/main",
        ), "TestVerifyRef::test_an_unresolvable_ref_is_reported_exactly contract"
        run.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--quiet", "origin/main"], REPO
        )
