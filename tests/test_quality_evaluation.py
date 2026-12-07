"""Quality-evaluation selection, commands and observation tests."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from observer_support import RecordingObserver
from quality_support import enumerated

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import quality as quality_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError

REPO = Path("/fake/repo")


_EVALUATION_DRIVER = driver_mod.BuildDriver(
    "make",
    "/opt/tools/make",
    "Makefile",
    selection_reason="selected by the test",
)

_EVALUATION_MAX_OUT = 4321

_PROPERTY_SETTINGS = settings(deadline=2000, max_examples=50)

_FAILED_EXIT_CODE = 2

_FAILED_READ_PUBLICATIONS = 2


def _make_result(
    request: exec_mod.BuildTargetRequest,
    *,
    exit_code: int = 0,
    launched: bool = True,
) -> exec_mod.CommandResult:
    """Build the command result one target request would return."""
    target = request.targets[0]
    return exec_mod.CommandResult(
        kind=request.kind,
        cmd=f"{_EVALUATION_DRIVER.executable} {target}",
        exit_code=exit_code,
        stdout="" if exit_code == 0 else "boom",
        stderr="",
        launched=launched,
        targets=(target,),
    )


@dataclasses.dataclass(slots=True)
class _PartialRun:
    """One partial-selection evaluation and the requests it issued."""

    evaluation: quality_mod.QualityEvaluation
    requests: list[tuple[Path, exec_mod.BuildTargetRequest, int]]
    observer: RecordingObserver
    selection: state_mod.CategorySelection


def _run_partial_selection() -> _PartialRun:
    """Evaluate a code-and-Markdown change with one target missing each."""
    selection = quality_mod.select_categories(("src/app.py", "docs/guide.md"))
    requests: list[tuple[Path, exec_mod.BuildTargetRequest, int]] = []

    def run_commands(
        repo: Path,
        request: exec_mod.BuildTargetRequest,
        max_out: int,
    ) -> exec_mod.CommandResult:
        """Record each request and return a not-launched result."""
        requests.append((repo, request, max_out))
        return _make_result(request, launched=False)

    observer = RecordingObserver()
    stage = quality_mod.QualityStage(
        repo=REPO,
        driver=_EVALUATION_DRIVER,
        max_out=_EVALUATION_MAX_OUT,
        enumerate_targets=lambda _repo, _driver: enumerated(
            {"check-fmt", "markdownlint"}, launched=False
        ),
        run_commands=run_commands,
        observer=observer,
    )
    evaluation = quality_mod.evaluate_changes(stage, selection)
    return _PartialRun(
        evaluation=evaluation,
        requests=requests,
        observer=observer,
        selection=selection,
    )


class TestEvaluateChanges:
    """The evaluation retains every selected and observed value."""

    def test_no_requested_targets_returns_the_categories_and_driver(
        self,
    ) -> None:
        """A selection without targets never enumerates or runs a command."""
        observer = RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: pytest.fail(
                "a targetless selection must not enumerate"
            ),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "a targetless selection must not run a command"
            ),
            observer=observer,
        )
        selection = state_mod.CategorySelection(categories=frozenset({"code"}))

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_EVALUATION_DRIVER.name,
        ), f"expected the bare evaluation, got {evaluation!r}"
        assert observer.events == [], (
            f"a targetless selection reports nothing, got {observer.events!r}"
        )

    def test_a_partial_selection_returns_the_complete_evaluation(self) -> None:
        """The evaluation retains requested, present, skipped and commands."""
        run = _run_partial_selection()

        assert run.evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code", "markdown"}),
            build_driver=_EVALUATION_DRIVER.name,
            targets_requested=(
                "check-fmt",
                "lint",
                "typecheck",
                "markdownlint",
                "nixie",
            ),
            targets_present=("check-fmt", "markdownlint"),
            targets_skipped=("lint", "typecheck", "nixie"),
            commands=(
                _make_result(
                    exec_mod.BuildTargetRequest(
                        _EVALUATION_DRIVER, "code", ["check-fmt"]
                    ),
                    launched=False,
                ),
                _make_result(
                    exec_mod.BuildTargetRequest(
                        _EVALUATION_DRIVER, "markdown", ["markdownlint"]
                    ),
                    launched=False,
                ),
            ),
            worktree_may_have_changed=False,
        ), f"expected the complete partial evaluation, got {run.evaluation!r}"

    def test_a_partial_selection_requests_one_invocation_per_target(self) -> None:
        """Present targets run once each, in code-then-Markdown order."""
        run = _run_partial_selection()

        assert run.requests == [
            (
                REPO,
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, "code", ["check-fmt"]),
                _EVALUATION_MAX_OUT,
            ),
            (
                REPO,
                exec_mod.BuildTargetRequest(
                    _EVALUATION_DRIVER, "markdown", ["markdownlint"]
                ),
                _EVALUATION_MAX_OUT,
            ),
        ], f"expected one request per present target, got {run.requests!r}"

    def test_a_partial_selection_publishes_three_record_snapshots(self) -> None:
        """The pre-enumeration, enumerated and final facts are published."""
        run = _run_partial_selection()

        assert run.observer.selections == [
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": [],
                "targets_available_count": 0,
                "targets_skipped": [],
                "targets_run": [],
            },
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": ["check-fmt", "markdownlint"],
                "targets_available_count": 2,
                "targets_skipped": ["lint", "typecheck", "nixie"],
                "targets_run": [],
            },
            {
                "build_driver": "make",
                "build_driver_reason": "selected by the test",
                "targets_requested": list(run.selection.targets_requested),
                "targets_available": ["check-fmt", "markdownlint"],
                "targets_available_count": 2,
                "targets_skipped": ["lint", "typecheck", "nixie"],
                "targets_run": [],
            },
        ], (
            "expected the pre-, post-enumeration and final snapshots, got "
            f"{run.observer.selections!r}"
        )

    @pytest.mark.parametrize(
        ("enumeration_launched", "command_launched", "expected"),
        [
            (False, False, False),
            (True, False, True),
            (False, True, True),
        ],
        ids=["quiet", "enumeration", "command"],
    )
    def test_the_worktree_flag_covers_the_enumeration_and_each_command(
        self,
        enumeration_launched: bool,
        command_launched: bool,
        expected: bool,
    ) -> None:
        """A mutation is reported when either a read or a command launched."""
        selection = quality_mod.select_categories(("src/app.py",))

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Return the one target result with the requested launch flag."""
            return _make_result(request, launched=command_launched)

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(
                {"check-fmt"}, launched=enumeration_launched
            ),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.worktree_may_have_changed is expected, (
            "expected the worktree flag to cover every launched operation, got "
            f"{evaluation.worktree_may_have_changed!r}"
        )
        assert evaluation.commands == (
            _make_result(
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, "code", ["check-fmt"]),
                launched=command_launched,
            ),
        ), f"expected the one command, got {evaluation.commands!r}"

    def test_the_worktree_flag_accumulates_across_commands(self) -> None:
        """An earlier launch keeps the flag true after a later quiet target."""
        selection = quality_mod.select_categories(("src/app.py",))
        available = {"check-fmt", "lint"}
        launch_by_target = {"check-fmt": True, "lint": False}

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Launch only the first target of the pair."""
            target = request.targets[0]
            return _make_result(request, launched=launch_by_target[target])

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(
                available, launched=False
            ),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.worktree_may_have_changed is True, (
            "an earlier launched command must keep the flag true even when the "
            f"last command did not launch, got {evaluation!r}"
        )
        assert [command.launched for command in evaluation.commands] == [
            True,
            False,
        ], f"expected one launched and one quiet command, got {evaluation.commands!r}"
        assert [command.targets for command in evaluation.commands] == [
            ("check-fmt",),
            ("lint",),
        ], f"expected the code targets in order, got {evaluation.commands!r}"

    def test_a_failed_code_target_does_not_stop_the_markdown_group(
        self,
    ) -> None:
        """Both groups run and the failures are retained in request order."""
        selection = quality_mod.select_categories(("src/app.py", "docs/guide.md"))
        available = {
            "check-fmt",
            "lint",
            "typecheck",
            "markdownlint",
            "nixie",
        }
        failures = {"lint"}

        def run_commands(
            _repo: Path,
            request: exec_mod.BuildTargetRequest,
            _max_out: int,
        ) -> exec_mod.CommandResult:
            """Fail the lint target and pass every other target."""
            target = request.targets[0]
            return _make_result(
                request, exit_code=_FAILED_EXIT_CODE if target in failures else 0
            )

        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(available),
            run_commands=run_commands,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation.blocked is True, (
            f"expected the failed target to block, got {evaluation!r}"
        )
        assert evaluation.commands == tuple(
            _make_result(
                exec_mod.BuildTargetRequest(_EVALUATION_DRIVER, kind, [target]),
                exit_code=_FAILED_EXIT_CODE if target in failures else 0,
            )
            for kind, target in (
                ("code", "check-fmt"),
                ("code", "lint"),
                ("code", "typecheck"),
                ("markdown", "markdownlint"),
                ("markdown", "nixie"),
            )
        ), f"expected both groups in order, got {evaluation.commands!r}"

    def test_an_enumeration_failure_retains_the_requested_targets(
        self,
    ) -> None:
        """A read failure records the categories, driver and launched read."""
        error = HookError("get_make_targets", "permission denied")
        selection = quality_mod.select_categories(("src/app.py",))
        observer = RecordingObserver()
        stage = quality_mod.QualityStage(
            repo=REPO,
            driver=_EVALUATION_DRIVER,
            max_out=_EVALUATION_MAX_OUT,
            enumerate_targets=lambda _repo, _driver: enumerated(error, launched=True),
            run_commands=lambda _repo, _request, _max_out: pytest.fail(
                "no command runs after an enumeration failure"
            ),
            observer=observer,
        )

        evaluation = quality_mod.evaluate_changes(stage, selection)

        assert evaluation == state_mod.QualityEvaluation(
            categories=frozenset({"code"}),
            build_driver=_EVALUATION_DRIVER.name,
            targets_requested=("check-fmt", "lint", "typecheck"),
            error=error,
            worktree_may_have_changed=True,
        ), f"expected the complete failure, got {evaluation!r}"
        assert observer.warnings == [
            (
                "Could not enumerate build targets (get_make_targets): "
                "the declared targets are unavailable"
            )
        ], f"expected one fixed warning, got {observer.warnings!r}"
        assert len(observer.selections) == _FAILED_READ_PUBLICATIONS, (
            "the stage must publish before and after the failed read, got "
            f"{observer.selections!r}"
        )
        assert all(
            fields["targets_available"] == []
            and fields["targets_available_count"] == 0
            and fields["targets_run"] == []
            for fields in observer.selections
        ), f"a failed read has no targets, got {observer.selections!r}"


_REQUESTED_CODE_TARGETS = ("check-fmt", "lint", "typecheck")


@_PROPERTY_SETTINGS
@given(available=st.sets(st.sampled_from(_REQUESTED_CODE_TARGETS)))
def test_present_and_skipped_partition_the_requested_targets(
    available: set[str],
) -> None:
    """Availability partitions the request in request order."""
    selection = quality_mod.select_categories(("src/app.py",))
    stage = quality_mod.QualityStage(
        repo=REPO,
        driver=_EVALUATION_DRIVER,
        max_out=_EVALUATION_MAX_OUT,
        enumerate_targets=lambda _repo, _driver: enumerated(available),
        run_commands=lambda _repo, request, _max_out: _make_result(request),
    )

    evaluation = quality_mod.evaluate_changes(stage, selection)

    present = tuple(
        target for target in selection.targets_requested if target in available
    )
    skipped = tuple(
        target for target in selection.targets_requested if target not in available
    )
    assert evaluation.targets_present == present, (
        f"expected the present targets in request order, got {evaluation!r}"
    )
    assert evaluation.targets_skipped == skipped, (
        f"expected the skipped targets in request order, got {evaluation!r}"
    )
    assert set(present).isdisjoint(skipped), (
        f"a target cannot be both present and skipped, got {evaluation!r}"
    )
    assert set(present) | set(skipped) == set(selection.targets_requested), (
        f"present and skipped must cover the request, got {evaluation!r}"
    )
    assert tuple(command.targets[0] for command in evaluation.commands) == present, (
        f"one command must run per present target, got {evaluation!r}"
    )


@_PROPERTY_SETTINGS
@given(launch_flags=st.lists(st.booleans(), min_size=3, max_size=3))
def test_the_worktree_flag_matches_any_launched_command(
    launch_flags: list[bool],
) -> None:
    """The flag is the disjunction of every generated launch result."""
    selection = quality_mod.select_categories(("src/app.py",))
    flags = iter(launch_flags)

    def run_commands(
        _repo: Path,
        request: exec_mod.BuildTargetRequest,
        _max_out: int,
    ) -> exec_mod.CommandResult:
        """Return the next generated launch result."""
        return _make_result(request, launched=next(flags))

    stage = quality_mod.QualityStage(
        repo=REPO,
        driver=_EVALUATION_DRIVER,
        max_out=_EVALUATION_MAX_OUT,
        enumerate_targets=lambda _repo, _driver: enumerated(
            set(_REQUESTED_CODE_TARGETS), launched=False
        ),
        run_commands=run_commands,
    )

    evaluation = quality_mod.evaluate_changes(stage, selection)

    assert tuple(command.launched for command in evaluation.commands) == tuple(
        launch_flags
    ), f"expected every launch result in order, got {evaluation!r}"
    assert evaluation.worktree_may_have_changed is any(launch_flags), (
        f"expected the flag to be the disjunction, got {evaluation!r}"
    )
