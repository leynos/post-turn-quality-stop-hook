"""Exercise the orchestrator's use of the quality stage records."""

from __future__ import annotations

import json
from unittest import mock

import pytest
from branch_support import gate_ports
from observer_support import no_warnings
from preparation_support import FakePreparation, preparation_factory
from quality_support import (
    REPO,
    FakeRepositoryOperations,
    UnusedRepositoryFacts,
    _unused_upstream_source,
    repository_factory,
)
from quality_support import command as _command
from quality_support import (
    run_stop_checks_with_quality as _run_stop_checks_with_quality,
)

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.observer import NullObserver


class TestRunStopChecksQualityIntegration:
    """Integration tests for run_stop_checks with the real quality units."""

    def test_failed_target_blocks_before_branch_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each target runs separately and the failing one blocks."""
        targets = {
            "check-fmt",
            "lint",
            "typecheck",
            "markdownlint",
            "nixie",
        }
        result = _run_stop_checks_with_quality(
            targets,
            [
                _command(kind="code", cmd="check-fmt"),
                _command(kind="code", exit_code=1, cmd="lint"),
                _command(kind="code", cmd="typecheck"),
                _command(kind="markdown", cmd="markdownlint"),
                _command(kind="markdown", cmd="nixie"),
            ],
        )

        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        expected_requests = [
            exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"]),
            exec_mod.BuildTargetRequest(driver, "code", ["lint"]),
            exec_mod.BuildTargetRequest(driver, "code", ["typecheck"]),
            exec_mod.BuildTargetRequest(driver, "markdown", ["markdownlint"]),
            exec_mod.BuildTargetRequest(driver, "markdown", ["nixie"]),
        ]
        actual_requests = [call.args[1] for call in result.run_targets.call_args_list]
        assert actual_requests == expected_requests, (
            f"expected one request per target in order but got {actual_requests!r}"
        )
        payload = json.loads(capsys.readouterr().out)
        reason = payload["reason"]
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "Detected change types: Code, Markdown" in reason, (
            f"expected both detected categories in the reason but got {reason!r}"
        )
        assert (
            "Targets present: check-fmt lint typecheck markdownlint nixie" in reason
        ), f"expected every present target in the reason but got {reason!r}"
        assert "Targets run: check-fmt lint typecheck markdownlint nixie" in reason, (
            f"expected the executed targets in the reason but got {reason!r}"
        )
        assert "Command failed (exit 1): lint" in reason, (
            f"expected only the lint failure in the reason but got {reason!r}"
        )
        assert "Command failed (exit 1): check-fmt" not in reason, (
            f"expected the passing targets to be omitted but got {reason!r}"
        )
        result.uncommitted.assert_not_called()
        result.unpushed.assert_not_called()
        result.rebase.assert_not_called()

    def test_a_watch_limit_enumeration_error_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unclassified watch-limit enumeration error keeps blocking."""
        error = HookError(
            "get_netsuke_targets",
            "Error: ENOSPC: System limit for number of file watchers reached",
            disk_exhausted=False,
        )
        result = _run_stop_checks_with_quality(error, [])

        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        payload = json.loads(capsys.readouterr().out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        result.uncommitted.assert_not_called()

    def test_a_disk_enumeration_error_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A disk-classified enumeration error allows the stop with a notice."""
        error = HookError(
            "get_netsuke_targets",
            "write failed: No space left on device",
            disk_exhausted=True,
        )
        result = _run_stop_checks_with_quality(error, [])

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )
        result.uncommitted.assert_not_called()

    def test_failed_target_reports_only_the_run_targets(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A missing target is reported as skipped, not as run."""
        targets = {"check-fmt", "lint", "typecheck", "markdownlint"}
        result = _run_stop_checks_with_quality(
            targets,
            [
                _command(kind="code", cmd="check-fmt"),
                _command(kind="code", exit_code=1, cmd="lint"),
                _command(kind="code", cmd="typecheck"),
                _command(kind="markdown", cmd="markdownlint"),
            ],
        )

        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        reason = json.loads(capsys.readouterr().out)["reason"]
        assert "Targets run: check-fmt lint typecheck markdownlint" in reason, (
            f"expected only the present targets to run but got {reason!r}"
        )
        assert "Targets run: check-fmt lint typecheck markdownlint nixie" not in (
            reason
        ), f"expected nixie to be excluded from the run line but got {reason!r}"
        assert "Targets skipped (missing): nixie" in reason, (
            f"expected nixie to be reported as skipped but got {reason!r}"
        )

    def test_driver_selection_failure_returns_a_blocking_report(self) -> None:
        """A driver-selection error becomes a report without running checks."""
        error = HookError("select_build_driver", "netsuke not found")
        state = state_mod.HookState(changed_files=("app.py",))
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=error),
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
        ):
            report = pipeline_mod.run_quality_checks_if_needed(
                state,
                REPO,
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                observer=NullObserver(warn=no_warnings),
            )

        assert isinstance(report, state_mod.HookState), (
            f"expected a blocking report but got {report!r}"
        )
        assert report.ok is False, (
            f"expected an unsuccessful report but got {report.ok!r}"
        )
        assert report.error == "netsuke not found", (
            f"expected the selection failure but got {report.error!r}"
        )
        evaluate.assert_not_called()

    def test_driver_selection_failure_blocks_before_branch_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The orchestrator emits the driver-selection block and stops."""
        error = HookError("select_build_driver", "netsuke not found")
        passing = pipeline_mod.BranchStateGateDecision(gate="test", outcome="pass")
        operations = FakeRepositoryOperations(changed=("app.py",))
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=error),
            mock.patch.object(pipeline_mod, "evaluate_changes") as evaluate,
            mock.patch.object(
                pipeline_mod, "uncommitted_changes_gate", return_value=passing
            ) as uncommitted,
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=passing
            ) as unpushed,
            mock.patch.object(pipeline_mod, "pr_rebase_check") as rebase,
        ):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(operations),
                warn=no_warnings,
            )

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "netsuke not found" in payload["reason"], (
            "expected the selection failure in the reason but got "
            f"{payload['reason']!r}"
        )
        evaluate.assert_not_called()
        uncommitted.assert_not_called()
        unpushed.assert_not_called()
        rebase.assert_not_called()

    def test_passing_builds_stay_silent_and_run_branch_gates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Passing quality checks continue to the branch-state gates."""
        result = _run_stop_checks_with_quality(
            {"check-fmt", "lint", "typecheck", "markdownlint", "nixie"},
            [
                _command(kind="code"),
                _command(kind="code"),
                _command(kind="code"),
                _command(kind="markdown"),
                _command(kind="markdown"),
            ],
        )

        captured = capsys.readouterr()
        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert captured.out == "", "expected no stdout on a passing run"
        assert captured.err == "", (
            f"expected no skip notice on a passing run but got {captured.err!r}"
        )
        result.uncommitted.assert_called_once()
        result.unpushed.assert_called_once()
        result.rebase.assert_called_once()

    def test_missing_targets_skip_without_printing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A driver with none of the requested targets stays silent."""
        result = _run_stop_checks_with_quality({"build"}, [])

        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        result.run_targets.assert_not_called()
        assert capsys.readouterr().out == "", (
            "expected no stdout when every target is missing"
        )
        result.uncommitted.assert_called_once()

    def test_enumeration_failure_blocks_with_one_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An enumeration failure emits one warning and one block payload.

        The warning is reported through the run's observer, which is this
        branch's only telemetry channel, so the capture is the channel the
        composition root binds rather than the standard-library logger.
        """
        error = HookError("get_make_targets", "permission denied")
        result = _run_stop_checks_with_quality(error, [])

        assert result.rc == 0, f"expected return 0 but got {result.rc!r}"
        assert result.warnings == [
            (
                "Could not enumerate build targets (get_make_targets): "
                "the declared targets are unavailable"
            )
        ], f"expected exactly one warning but got {result.warnings!r}"
        payload = json.loads(capsys.readouterr().out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "permission denied" in payload["reason"], (
            f"expected the enumeration failure in the reason but got "
            f"{payload['reason']!r}"
        )
        result.uncommitted.assert_not_called()
        result.unpushed.assert_not_called()
        result.rebase.assert_not_called()

    def test_the_quality_gate_reports_the_evaluation_it_settled_on(self) -> None:
        """The orchestrator receives the evaluation, including its mutation flag.

        The flag is how the caller learns whether a build recipe or Netsuke
        enumeration may have invalidated the preparation untracked snapshot.
        """
        observer = NullObserver(warn=no_warnings)
        state = state_mod.HookState(changed_files=("src/app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        evaluation = state_mod.QualityEvaluation(
            commands=(_command(kind="code"),), worktree_may_have_changed=True
        )
        received: list[state_mod.QualityEvaluation] = []
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(
                pipeline_mod, "evaluate_changes", return_value=evaluation
            ),
        ):
            result = pipeline_mod.run_quality_checks_if_needed(
                state,
                REPO,
                options,
                observer=observer,
                on_evaluation=received.append,
            )

        assert result is None, f"expected a passing gate but got {result!r}"
        assert received == [evaluation], (
            f"the callback must receive the evaluation, got {received!r}"
        )
        assert received[0].worktree_may_have_changed is True
