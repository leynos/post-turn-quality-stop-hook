"""Snapshot the user-facing blocking output of the stop hook.

Every scenario prints the ``{"decision": "block", "reason": ...}`` payload the
hook hands to Claude Code. The outer JSON contract is asserted directly, so a
structural regression fails with a clear message; the raw standard output and
the decoded reason are then compared with committed Amber snapshots, which pin
key order, escaping, the trailing newline, and the exact message layout.

Three rendering families are covered separately. The quality-failure path
renders through ``format_reason()``. The legacy ``compush_check()``
compatibility helper prints a fixed one-line reminder directly, and the active
branch-state gates render their reason from a bundled Jinja template; neither
of those two calls ``format_reason()``.

The temporary repository path appears inside a decoded string, where a
property filter cannot reach it, so a matcher rewrites it to ``<tmp_path>``.
"""

from __future__ import annotations

import dataclasses
import json
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from branch_support import FakeBranchState
from observer_support import RecordingObserver
from quality_support import FakeRepositoryOperations
from syrupy.assertion import SnapshotAssertion

from post_turn_quality_stop_hook import compush as compush_mod
from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import formatting as formatting_mod
from post_turn_quality_stop_hook import output as output_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream_port as upstream_port_mod
from post_turn_quality_stop_hook.git_facts import GitFacts
from post_turn_quality_stop_hook.quality_policy import CommandResult
from post_turn_quality_stop_hook.upstream_port import UpstreamComparison

if typ.TYPE_CHECKING:
    from syrupy.types import PropertyPath, SerializableData

REPO = Path("/fake/repo")

#: Exit status the hook returns when it intentionally blocks a turn.
BLOCKED_STATUS = 0

#: The upstream configured for the branch-state snapshot scenarios.
UPSTREAM_REF = "origin/feature"

#: Relative location of the committed Amber snapshot file.
SNAPSHOT_FILE = (
    Path(__file__).parent / "__snapshots__" / "test_blocking_output_snapshots.ambr"
)


def _command(
    *,
    kind: str = "code",
    cmd: str = "make check-fmt",
    exit_code: int = 0,
) -> CommandResult:
    """Build one captured command result with no output."""
    return CommandResult(
        kind=kind,
        cmd=cmd,
        exit_code=exit_code,
        stdout="",
        stderr="",
    )


def _failing_state() -> state_mod.HookState:
    """Build deterministic repository facts for the failure snapshots."""
    return state_mod.HookState(
        base_ref="origin/main",
        base_commit="abc1234",
        changed_files=(
            "docs/users-guide.md",
            "post_turn_quality_stop_hook/formatting.py",
            "tests/test_formatting.py",
        ),
    )


def _failing_report() -> state_mod.QualityReport:
    """Build the reporting half of a deterministic failed quality run.

    The formatted reason renders the detected change types, the target
    summary, and every failing command, so each of those sections is
    populated here. The final command passed, which proves a successful
    command is omitted from the report.
    """
    return state_mod.QualityReport(
        categories=frozenset({"code", "markdown"}),
        build_driver="make",
        targets_requested=("check-fmt", "lint", "typecheck"),
        targets_present=("check-fmt", "lint", "typecheck"),
        targets_run=("check-fmt", "lint", "typecheck"),
        targets_skipped=("spelling",),
        commands=(
            CommandResult(
                kind="code",
                cmd="make --no-print-directory check-fmt lint typecheck",
                exit_code=2,
                stdout="ruff format --check\n1 file would be reformatted\n",
                stderr="make: *** [Makefile:111: check-fmt] Error 1\n",
            ),
            _command(
                kind="markdown",
                cmd="make --no-print-directory markdownlint",
                exit_code=1,
            ),
            _command(kind="code", cmd="make --no-print-directory typecheck"),
        ),
    )


def _state_with_upstream(branch: str) -> state_mod.HookState:
    """Build hook state whose branch has a configured named upstream."""
    return state_mod.HookState(
        git_facts=GitFacts(
            primary_remote="origin",
            upstream_ref=UPSTREAM_REF,
            pr_base_local_ref=None,
            local_base_commit=None,
            three_way_merge_is_configured=False,
            upstream_remote="origin",
            upstream_branch=branch,
            upstream_merge_ref=f"refs/heads/{branch}",
            branch=branch,
        )
    )


def _assert_block_payload(raw_stdout: str) -> str:
    """Assert the outer blocking contract and return the decoded reason.

    The hook blocks by printing exactly one JSON object. A second line would
    be ignored by Claude Code, and a missing ``decision`` or ``reason`` key
    would silently turn a block into a pass, so both are checked here rather
    than left to the snapshot diff.
    """
    assert raw_stdout.endswith("\n"), (
        f"the blocking payload must end with a newline: {raw_stdout!r}"
    )
    lines = raw_stdout.splitlines()
    assert len(lines) == 1, f"expected one payload line but got {lines!r}"

    payload = json.loads(lines[0])
    assert isinstance(payload, dict), f"expected a JSON object but got {payload!r}"
    assert set(payload) == {"decision", "reason"}, (
        f"expected exactly the decision and reason keys but got {sorted(payload)}"
    )
    assert payload["decision"] == "block", (
        f"a blocking payload must set decision to block: {payload['decision']!r}"
    )
    reason = payload["reason"]
    assert isinstance(reason, str), f"the blocking reason must be a string: {reason!r}"
    assert reason, "the blocking reason must not be empty"
    return reason


@pytest.fixture
def snapshot_redacted(tmp_path: Path, snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Return a snapshot assertion that redacts the temporary repository path.

    The enumeration-error scenario embeds ``tmp_path`` in a decoded reason
    string, and the raw standard output escapes it again inside JSON. Both
    forms are replaced with ``<tmp_path>`` so the snapshot stays stable across
    runs and machines.
    """

    def matcher(data: SerializableData, path: PropertyPath) -> SerializableData:
        """Replace the temporary path in strings and leave other data alone.

        The parameters are positional-or-keyword rather than keyword-only:
        Syrupy declares ``PropertyMatcher`` as ``Callable[..., ...]`` when
        ``mypy_extensions`` is absent, and a keyword-only signature is not
        assignable to it. Syrupy still calls the matcher by keyword.
        """
        del path
        if not isinstance(data, str):
            return data
        # The JSON-escaped form is replaced first: on a plain path it is the
        # same text, but it is what raw standard output actually contains.
        redacted = data.replace(json.dumps(str(tmp_path))[1:-1], "<tmp_path>")
        return redacted.replace(str(tmp_path), "<tmp_path>")

    return snapshot.with_defaults(matcher=matcher)


@dataclasses.dataclass(slots=True, frozen=True)
class _FixedUpstreamSource:
    """Upstream port returning one prepared comparison without transport."""

    comparison: UpstreamComparison

    def refresh_comparison(self) -> UpstreamComparison | None:
        """Return the prepared comparison."""
        return self.comparison


@dataclasses.dataclass(slots=True, frozen=True)
class _CompushCase:
    """The mocked Git answers for one legacy ``compush_check()`` branch."""

    upstream: str | None
    dirty: bool
    ahead: bool


class TestBuildFailureOutput:
    """Snapshots of the quality-failure payload built by ``format_reason()``."""

    def test_reason_renders_every_section(self, snapshot: SnapshotAssertion) -> None:
        """The formatted reason lists the base, files, targets and failures."""
        reason = formatting_mod.format_reason(_failing_state(), _failing_report())

        assert reason == snapshot(name="reason")

    def test_the_adapter_emits_one_block_payload(
        self,
        capsys: pytest.CaptureFixture[str],
        snapshot_redacted: SnapshotAssertion,
    ) -> None:
        """The quality-failure path prints exactly one blocking JSON object."""
        state = _failing_state()
        report = _failing_report()

        decision = formatting_mod.quality_failure_decision(state, report)
        status = output_mod.emit_blocking_decision(decision)
        raw_stdout = capsys.readouterr().out

        assert status == BLOCKED_STATUS, (
            f"the hook must exit zero when it blocks: {status!r}"
        )
        reason = _assert_block_payload(raw_stdout)
        assert reason == formatting_mod.format_reason(state, report), (
            "the printed reason must be the formatted blocking reason"
        )
        assert raw_stdout == snapshot_redacted(name="stdout")
        assert reason == snapshot_redacted(name="reason")


class TestEnumerationErrorOutput:
    """Snapshots of a target-enumeration failure driven through the pipeline.

    The real Make reader turns an unreadable ``Makefile`` into a ``HookError``
    whose message embeds the absolute path, which is the non-deterministic part
    the matcher redacts. Only driver selection is patched, so the failure
    travels the production path from enumeration to printed payload.
    """

    def test_unreadable_makefile_blocks_without_running_targets(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        snapshot_redacted: SnapshotAssertion,
    ) -> None:
        """An unreadable Makefile blocks without running any quality target."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "Makefile").write_bytes(b"check-fmt:\n\t\xff\xfe invalid utf-8\n")

        state = state_mod.HookState(changed_files=("app.py",))
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        observer = RecordingObserver()
        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(pipeline_mod, "run_build_targets") as run_targets,
            mock.patch.object(exec_mod, "run_bounded") as run_command,
        ):
            report = pipeline_mod.run_quality_checks_if_needed(
                state, repo, options, observer=observer
            )

        assert isinstance(report, state_mod.BlockingDecision), (
            f"expected a blocking decision but got {report!r}"
        )
        run_targets.assert_not_called()
        run_command.assert_not_called()
        assert len(observer.warnings) == 1, (
            f"enumeration failure must be reported once: {observer.warnings!r}"
        )
        assert "Could not enumerate build targets" in observer.warnings[0], (
            f"enumeration failure must be reported as a warning: {observer.warnings!r}"
        )

        status = output_mod.emit_blocking_decision(report)
        raw_stdout = capsys.readouterr().out

        assert status == BLOCKED_STATUS, (
            f"the hook must exit zero when it blocks: {status!r}"
        )
        reason = _assert_block_payload(raw_stdout)
        assert f"could not read {tmp_path / 'repo' / 'Makefile'}" in reason, (
            f"the reason must name the unreadable Makefile: {reason!r}"
        )
        assert raw_stdout == snapshot_redacted(name="stdout")
        assert reason == snapshot_redacted(name="reason")

    def test_committed_snapshot_holds_only_the_redacted_path(self) -> None:
        """The committed snapshot names ``<tmp_path>``, never a real directory."""
        if not SNAPSHOT_FILE.exists():
            pytest.skip(
                "the snapshot file is written at session end; "
                "generate it with --snapshot-update first"
            )

        contents = SNAPSHOT_FILE.read_text(encoding="utf-8")

        assert "<tmp_path>/repo/Makefile" in contents, (
            "the enumeration failure must show the redacted repository path"
        )
        assert "/pytest-" not in contents, (
            "no real temporary directory may reach the committed snapshot"
        )


class TestLegacyCompushOutput:
    """Snapshots of the legacy ``compush_check()`` reminder payloads.

    This compatibility helper prints a fixed one-line reason directly. It is
    not part of the active hook run and does not call ``format_reason()``.
    """

    @pytest.mark.parametrize(
        "case",
        [
            pytest.param(
                _CompushCase(UPSTREAM_REF, dirty=True, ahead=False), id="dirty"
            ),
            pytest.param(
                _CompushCase(None, dirty=True, ahead=False), id="dirty-no-upstream"
            ),
            pytest.param(
                _CompushCase(UPSTREAM_REF, dirty=False, ahead=True), id="ahead"
            ),
        ],
    )
    def test_legacy_reminder_payload(
        self,
        case: _CompushCase,
        capsys: pytest.CaptureFixture[str],
        snapshot_redacted: SnapshotAssertion,
    ) -> None:
        """Each legacy branch prints its historical reminder verbatim."""
        upstream = case.upstream
        # The helper's Git queries live in ``compush`` rather than ``pipeline``;
        # the compatibility import path is still the one under test.
        with (
            mock.patch.object(
                compush_mod,
                "get_upstream_ref",
                return_value=(upstream, None if upstream else "no upstream"),
            ),
            mock.patch.object(
                compush_mod,
                "has_uncommitted_changes",
                return_value=(case.dirty, None),
            ),
            mock.patch.object(
                compush_mod,
                "has_unpushed_commits",
                return_value=(case.ahead, None),
            ),
        ):
            status = pipeline_mod.compush_check(REPO)

        raw_stdout = capsys.readouterr().out

        assert status == BLOCKED_STATUS, (
            f"the legacy helper always returns the pass code: {status!r}"
        )
        reason = _assert_block_payload(raw_stdout)
        assert raw_stdout == snapshot_redacted(name="stdout")
        assert reason == snapshot_redacted(name="reason")


class TestActiveBranchGateOutput:
    """Snapshots of the active branch-state gates rendered from templates.

    The reasons come from ``render("uncommitted_required.j2")`` and
    ``render("unpushed_required.j2")`` rather than from ``format_reason()``,
    so the snapshots pin the template wording, including its blank lines.
    """

    def test_uncommitted_gate_renders_the_template(
        self,
        capsys: pytest.CaptureFixture[str],
        snapshot_redacted: SnapshotAssertion,
    ) -> None:
        """A dirty unprotected branch blocks with the commit reminder."""
        repository = FakeRepositoryOperations(branch="feature", dirty=True)
        decision = pipeline_mod.uncommitted_changes_gate(
            repository,
            state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
        )
        blocking = formatting_mod.decision_blocking(decision)
        assert blocking is not None, "the dirty gate must carry a payload"
        output_mod.emit_blocking_decision(blocking)

        raw_stdout = capsys.readouterr().out

        assert decision.should_block is True, (
            f"a dirty tree must block but the decision was {decision.outcome!r}"
        )
        reason = _assert_block_payload(raw_stdout)
        assert "Please commit outstanding changes" in reason, (
            f"the template wording must survive: {reason!r}"
        )
        assert raw_stdout == snapshot_redacted(name="stdout")
        assert reason == snapshot_redacted(name="reason")

    def test_unpushed_gate_renders_the_template(
        self,
        capsys: pytest.CaptureFixture[str],
        snapshot_redacted: SnapshotAssertion,
    ) -> None:
        """An ahead unprotected branch blocks with the push reminder."""
        comparison = UpstreamComparison(
            remote="origin",
            branch="feature",
            remote_names=("origin",),
            ahead=True,
        )
        state = _state_with_upstream("feature")
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        refresh = pipeline_mod.refresh_upstream_head(
            state.git_facts,
            options,
            _FixedUpstreamSource(comparison),
            branch_state=FakeBranchState(branch="feature"),
        )
        assert isinstance(refresh, upstream_port_mod.UpstreamComparison), (
            f"the gate must decide from a refreshed comparison: {refresh!r}"
        )
        decision = pipeline_mod.unpushed_commits_gate(refresh)
        output_mod.emit_blocking_decision(
            formatting_mod.unpushed_blocking_decision(refresh)
        )

        raw_stdout = capsys.readouterr().out

        assert decision.should_block is True, (
            f"an ahead branch must block but the decision was {decision.outcome!r}"
        )
        reason = _assert_block_payload(raw_stdout)
        assert UPSTREAM_REF in reason, (
            f"the label must name the refreshed upstream: {reason!r}"
        )
        assert raw_stdout == snapshot_redacted(name="stdout")
        assert reason == snapshot_redacted(name="reason")
