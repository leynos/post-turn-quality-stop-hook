"""Exercise the quality stage's immutable units and pipeline integration.

The tests cover category detection, target selection, command execution, and
the orchestrator's use of the immutable quality records. Branch-state gates and
the PR-rebase check remain covered by ``test_pipeline.py``.
"""

from __future__ import annotations

import contextlib
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from quality_support import command as _command

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook import upstream as upstream_mod
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from post_turn_quality_stop_hook.git_facts import GitFacts

REPO = Path("/fake/repo")


def _usage(free: int) -> types.SimpleNamespace:
    """Build the part of ``shutil.disk_usage``'s result the policy reads."""
    return types.SimpleNamespace(total=free, used=0, free=free)


#: Free space the shared autouse fixture reports: one tebibyte, far above any
#: sane threshold.
TESTING_FREE_BYTES = 1024**4


def _unused_upstream_source(
    _repo: Path, _facts: GitFacts | None
) -> upstream_mod.GitUpstreamHeadSource:
    """Build a port that these paths must never consult."""
    return upstream_mod.GitUpstreamHeadSource(
        _repo,
        _facts,
        refresh_upstream=True,
        fetch_timeout_seconds=10.0,
    )


def _enter_patchers(
    patches: cabc.Iterable[contextlib.AbstractContextManager[object]],
) -> contextlib.ExitStack:
    """Enter every patcher and return the stack that owns them.

    A failure part way through unwinds the patchers already entered, so one
    bad patch target cannot leak into later tests.
    """
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        return stack.pop_all()


_DRIVER = driver_mod.BuildDriver("make", "make", "Makefile")


def _no_targets(_repo: Path, _driver: driver_mod.BuildDriver) -> set[str]:
    """Return a driver with no declared targets."""
    return set()


def _never_runs(
    _repo: Path, _request: exec_mod.BuildTargetRequest, _max_out: int
) -> exec_mod.CommandResult:
    """Fail if a test path unexpectedly runs a build command."""
    pytest.fail("run_commands must not be called")


def _stage(
    *,
    enumerate_targets: cabc.Callable[
        [Path, driver_mod.BuildDriver], set[str] | HookError
    ] = _no_targets,
    run_commands: cabc.Callable[
        [Path, exec_mod.BuildTargetRequest, int], exec_mod.CommandResult
    ] = _never_runs,
) -> quality_mod.QualityStage:
    """Build a quality stage whose ports are supplied explicitly."""
    return quality_mod.QualityStage(
        repo=REPO,
        driver=_DRIVER,
        max_out=12000,
        enumerate_targets=enumerate_targets,
        run_commands=run_commands,
    )


class TestQualityUnits:
    """Tests for the split category, target and execution units."""

    driver = driver_mod.BuildDriver("make", "make", "Makefile")

    def test_select_categories_maps_files_to_requested_targets(self) -> None:
        """Detected categories expand into their declared target lists."""
        selection = quality_mod.select_categories([
            "src/app.py",
            "docs/users-guide.md",
        ])

        assert selection.categories == frozenset({"code", "markdown"}), (
            f"expected code and markdown but got {selection.categories!r}"
        )
        assert selection.targets_requested == (
            "check-fmt",
            "lint",
            "typecheck",
            "markdownlint",
            "nixie",
        ), f"expected both target groups but got {selection.targets_requested!r}"

    def test_select_categories_ignores_unrecognized_files(self) -> None:
        """Files without a recognized extension request no targets."""
        selection = quality_mod.select_categories(["LICENSE"])

        assert selection.categories == frozenset(), (
            f"expected no categories but got {selection.categories!r}"
        )
        assert selection.targets_requested == (), (
            f"expected no requested targets but got {selection.targets_requested!r}"
        )

    def test_enumerate_quality_targets_separates_present_and_missing(self) -> None:
        """Requested targets are split into present, skipped and grouped lists."""
        selection = state_mod.CategorySelection(
            categories=frozenset({"code", "markdown"}),
            targets_requested=(
                "check-fmt",
                "lint",
                "typecheck",
                "markdownlint",
                "nixie",
            ),
        )
        stage = _stage(
            enumerate_targets=lambda _repo, _driver: {
                "check-fmt",
                "markdownlint",
            }
        )
        targets = quality_mod.enumerate_quality_targets(stage, selection)

        assert targets == state_mod.TargetSelection(
            targets_requested=(
                "check-fmt",
                "lint",
                "typecheck",
                "markdownlint",
                "nixie",
            ),
            targets_present=("check-fmt", "markdownlint"),
            targets_skipped=("lint", "typecheck", "nixie"),
            code_targets=("check-fmt",),
            markdown_targets=("markdownlint",),
        ), f"unexpected target selection {targets!r}"

    def test_enumerate_quality_targets_skips_all_missing_targets(self) -> None:
        """A driver with no matching targets succeeds with everything skipped."""
        selection = state_mod.CategorySelection(
            categories=frozenset({"code"}),
            targets_requested=("check-fmt", "lint", "typecheck"),
        )
        stage = _stage(enumerate_targets=lambda _repo, _driver: {"build"})
        targets = quality_mod.enumerate_quality_targets(stage, selection)

        match targets:
            case state_mod.TargetSelection():
                pass
            case _:
                pytest.fail(f"expected a target selection but got {targets!r}")
        assert targets.targets_present == (), (
            f"expected no present targets but got {targets.targets_present!r}"
        )
        assert targets.targets_skipped == ("check-fmt", "lint", "typecheck"), (
            f"expected every requested target to be skipped but got "
            f"{targets.targets_skipped!r}"
        )
        assert targets.code_targets == (), (
            f"expected no code targets but got {targets.code_targets!r}"
        )

    def test_enumerate_quality_targets_returns_the_enumeration_error(self) -> None:
        """A driver read failure is returned unchanged."""
        error = HookError("get_make_targets", "permission denied")
        selection = state_mod.CategorySelection(
            categories=frozenset({"code"}),
            targets_requested=("check-fmt",),
        )
        stage = _stage(enumerate_targets=lambda _repo, _driver: error)
        targets = quality_mod.enumerate_quality_targets(stage, selection)

        assert targets is error, (
            f"expected the enumeration error to be returned unchanged but got "
            f"{targets!r}"
        )

    def test_execute_quality_targets_runs_each_target_separately(self) -> None:
        """A failure in one target does not prevent later targets from running."""
        selection = state_mod.TargetSelection(
            code_targets=("check-fmt", "lint"),
            markdown_targets=("markdownlint",),
        )

        def run_target(
            _repo: Path, request: exec_mod.BuildTargetRequest, _max_out: int
        ) -> exec_mod.CommandResult:
            """Fail lint and pass every other target."""
            fail = request.targets == ["lint"]
            return _command(
                kind=request.kind,
                exit_code=1 if fail else 0,
                cmd=" ".join(request.targets),
            )

        stage = _stage(run_commands=run_target)
        commands = quality_mod.execute_quality_targets(stage, selection)

        assert [command.cmd for command in commands] == [
            "check-fmt",
            "lint",
            "markdownlint",
        ], f"expected one result per target in order but got {commands!r}"
        assert [command.exit_code for command in commands] == [0, 1, 0], (
            f"expected only lint to fail but got {commands!r}"
        )

    def test_execute_quality_targets_passes_one_target_per_request(self) -> None:
        """Attribution depends on each request carrying exactly one target."""
        run_targets = mock.Mock(return_value=_command())
        stage = _stage(run_commands=run_targets)
        selection = state_mod.TargetSelection(
            code_targets=("check-fmt", "lint", "typecheck"),
            markdown_targets=("markdownlint", "nixie"),
        )

        quality_mod.execute_quality_targets(stage, selection)

        requests = [call.args[1] for call in run_targets.call_args_list]
        assert [request.targets for request in requests] == [
            ["check-fmt"],
            ["lint"],
            ["typecheck"],
            ["markdownlint"],
            ["nixie"],
        ], f"expected one target per invocation but got {requests!r}"

    def test_execute_quality_targets_skips_empty_groups(self) -> None:
        """Groups with no present targets do not invoke the build driver."""
        run_targets = mock.Mock()
        stage = _stage(run_commands=run_targets)
        commands = quality_mod.execute_quality_targets(
            stage, state_mod.TargetSelection()
        )

        assert commands == (), f"expected no command results but got {commands!r}"
        run_targets.assert_not_called()


class TestQualityExecutionProperties:
    """Hypothesis properties for grouped target execution."""

    @given(
        st.lists(
            st.sampled_from(["check-fmt", "lint", "typecheck"]),
            unique=True,
            max_size=3,
        ),
        st.lists(st.sampled_from(["markdownlint", "nixie"]), unique=True, max_size=2),
        st.lists(st.integers(min_value=0, max_value=1), min_size=1, max_size=5),
    )
    def test_execute_quality_targets_orders_code_before_markdown(
        self,
        code_targets: list[str],
        markdown_targets: list[str],
        exit_codes: list[int],
    ) -> None:
        """Every code command precedes every Markdown command."""
        selection = state_mod.TargetSelection(
            code_targets=tuple(code_targets),
            markdown_targets=tuple(markdown_targets),
        )
        codes = iter(exit_codes)
        driver = driver_mod.BuildDriver("make", "make", "Makefile")

        def fake_run(
            _repo: Path, request: exec_mod.BuildTargetRequest, _max_out: int
        ) -> exec_mod.CommandResult:
            """Build one command result for the requested target group."""
            return _command(
                kind=request.kind,
                exit_code=next(codes, 0),
                cmd=" ".join(request.targets),
            )

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=driver,
            max_out=12000,
            enumerate_targets=_no_targets,
            run_commands=fake_run,
        )
        commands = quality_mod.execute_quality_targets(stage, selection)

        kinds = [command.kind for command in commands]
        assert kinds == sorted(kinds, key=lambda kind: 0 if kind == "code" else 1), (
            f"expected code targets before Markdown targets but got {kinds!r} "
            f"for code={code_targets!r}, markdown={markdown_targets!r}"
        )
