"""Exercise build execution, target selection, and output capture."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook import quality_policy as policy_mod
from post_turn_quality_stop_hook.exhaustion import streams_report_exhaustion

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> process_mod.LaunchedProcess:
    """Build a typed result with the given status and classified output."""
    return process_mod.LaunchedProcess(
        args=["unit-test"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        disk_exhausted=streams_report_exhaustion(stdout, stderr),
    )


REPO = Path("/fake/repo")


# ---------------------------------------------------------------------------
# dedup_preserve_order

# ---------------------------------------------------------------------------


class TestDedupPreserveOrder:
    """Tests for dedup_preserve_order()."""

    @pytest.mark.parametrize(
        ("items", "expected"),
        [
            ([], []),
            (["a", "b", "c"], ["a", "b", "c"]),
            (["a", "b", "a", "c", "b"], ["a", "b", "c"]),
        ],
    )
    def test_dedup_preserve_order(self, items: list[str], expected: list[str]) -> None:
        """Check duplicates are removed while the first-seen order is kept."""
        result = policy_mod.dedup_preserve_order(items)
        assert result == expected, f"expected {expected!r} but got {result!r}"


# ---------------------------------------------------------------------------
# build_command

# ---------------------------------------------------------------------------


class TestBuildCommand:
    """Tests for build_command()."""

    def test_make_driver(self) -> None:
        """Check the make driver builds a no-print-directory make command."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        cmd = exec_mod.build_command(driver, ["fmt", "lint"])
        assert cmd == ["make", "--no-print-directory", "fmt", "lint"], (
            f"expected make command but got {cmd!r}"
        )

    def test_netsuke_driver(self) -> None:
        """Check the netsuke driver builds a netsuke build command."""
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        cmd = exec_mod.build_command(driver, ["build"])
        assert cmd == ["netsuke", "build", "build"], (
            f"expected netsuke build command but got {cmd!r}"
        )


# ---------------------------------------------------------------------------
# TestRunBuildTargets

# ---------------------------------------------------------------------------


class TestRunBuildTargets:
    """Tests for run_build_targets()."""

    def test_a_make_success_returns_the_exact_result(self) -> None:
        """A started make command records its exact command and streams."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt", "lint"])

        with (
            mock.patch.object(
                exec_mod, "resolve_executable", return_value="/resolved/make"
            ),
            mock.patch.object(
                exec_mod,
                "run_bounded",
                return_value=_completed(0, stdout="ok\n", stderr="warn\n"),
            ) as mock_run,
        ):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        mock_run.assert_called_once_with(
            ["/resolved/make", "--no-print-directory", "check-fmt", "lint"],
            REPO,
            12000,
            environ=None,
            home=None,
        )
        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="/resolved/make --no-print-directory check-fmt lint",
            exit_code=0,
            stdout="ok\n",
            stderr="warn\n",
            disk_exhausted=False,
            launched=True,
            targets=("check-fmt", "lint"),
        ), f"expected the exact successful result but got {result!r}"

    def test_a_failing_command_returns_the_exact_result(self) -> None:
        """A non-zero child status is carried into the complete result."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["lint"])

        with (
            mock.patch.object(exec_mod, "resolve_executable", return_value="make"),
            mock.patch.object(
                exec_mod,
                "run_bounded",
                return_value=_completed(2, stdout="out\n", stderr="err\n"),
            ),
        ):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="make --no-print-directory lint",
            exit_code=2,
            stdout="out\n",
            stderr="err\n",
            disk_exhausted=False,
            launched=True,
            targets=("lint",),
        ), f"expected the exact failing result but got {result!r}"

    def test_a_netsuke_command_uses_the_resolved_executable(self) -> None:
        """Netsuke dispatch records the resolved command and its targets."""
        driver = driver_mod.BuildDriver("netsuke", "custom-netsuke", "Netsukefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["lint"])

        with (
            mock.patch.object(
                exec_mod,
                "resolve_executable",
                return_value="/resolved/custom-netsuke",
            ),
            mock.patch.object(exec_mod, "run_bounded") as mock_run,
        ):
            mock_run.return_value = _completed(0, stdout="built\n")
            result = exec_mod.run_build_targets(REPO, request, 12000)

        mock_run.assert_called_once_with(
            ["/resolved/custom-netsuke", "build", "lint"],
            REPO,
            12000,
            environ=None,
            home=None,
        )
        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="/resolved/custom-netsuke build lint",
            exit_code=0,
            stdout="built\n",
            stderr="",
            disk_exhausted=False,
            launched=True,
            targets=("lint",),
        ), f"expected the exact netsuke result but got {result!r}"

    def test_the_supplied_environment_and_home_reach_probe_and_runner(self) -> None:
        """Resolution and the launch both use the invocation's environment."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["lint"])
        environ = {"PATH": "/captured/bin", "HOME": "/captured/home"}
        home = Path("/captured/home")

        with (
            mock.patch.object(
                exec_mod, "resolve_executable", return_value="make"
            ) as resolve,
            mock.patch.object(exec_mod, "run_bounded") as bounded,
        ):
            bounded.return_value = _completed(0)
            exec_mod.run_build_targets(REPO, request, 12000, environ=environ, home=home)

        resolve.assert_called_once_with("make", environ=environ, home=home)
        bounded.assert_called_once_with(
            ["make", "--no-print-directory", "lint"],
            REPO,
            12000,
            environ=environ,
            home=home,
        )

    def test_a_launch_failure_returns_the_exact_result(self) -> None:
        """A command that never started names its executable and keeps no output."""
        driver = driver_mod.BuildDriver("make", "custom-make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])

        with (
            mock.patch.object(
                exec_mod, "resolve_executable", return_value="custom-make"
            ),
            mock.patch.object(
                exec_mod, "run_bounded", side_effect=FileNotFoundError("boom")
            ),
        ):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="custom-make --no-print-directory check-fmt",
            exit_code=127,
            stdout="",
            stderr="custom-make could not be started: boom",
            disk_exhausted=False,
            launched=False,
            targets=("check-fmt",),
        ), f"expected the exact launch failure but got {result!r}"

    def test_a_small_output_limit_truncates_both_streams_exactly(self) -> None:
        """Both captured streams are bounded with the literal truncation text."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["lint"])

        with (
            mock.patch.object(exec_mod, "resolve_executable", return_value="make"),
            mock.patch.object(
                exec_mod,
                "run_bounded",
                return_value=_completed(2, stdout="stdout-" * 8, stderr="stderr!" * 8),
            ),
        ):
            result = exec_mod.run_build_targets(REPO, request, 40)

        assert result.stdout == "stdout\n... (output truncated) ...\ntdout-", (
            f"expected the literal truncated stdout but got {result.stdout!r}"
        )
        assert result.stderr == "stderr\n... (output truncated) ...\ntderr!", (
            f"expected the literal truncated stderr but got {result.stderr!r}"
        )

    def test_passes_correct_make_command(self) -> None:
        """Make driver -> [executable, --no-print-directory, targets...]."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt", "lint"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(0, stdout="", stderr="")
            exec_mod.run_build_targets(REPO, request, 12000)
        # The launch uses the absolute path the probe resolved, so a child
        # cannot search a different ``PATH`` than the one the probe saw.
        mock_run.assert_called_once_with(
            [
                mock.ANY,
                "--no-print-directory",
                "check-fmt",
                "lint",
            ],
            REPO,
            12000,
            environ=None,
            home=None,
        )

    def test_passes_correct_netsuke_command(self) -> None:
        """Netsuke driver -> [executable, build, targets...]."""
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt", "lint"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(0, stdout="", stderr="")
            exec_mod.run_build_targets(REPO, request, 12000)
        mock_run.assert_called_once_with(
            [mock.ANY, "build", "check-fmt", "lint"],
            REPO,
            12000,
            environ=None,
            home=None,
        )

    def test_captures_stdout_and_stderr(self) -> None:
        """Non-empty stdout and stderr -> both present in result."""
        driver = driver_mod.BuildDriver("netsuke", "netsuke", "Netsukefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(
                0, stdout="all good\n", stderr="warning: something\n"
            )
            result = exec_mod.run_build_targets(REPO, request, 12000)
        assert result.stdout == "all good\n", (
            f"expected stdout but got {result.stdout!r}"
        )
        assert "warning: something" in result.stderr, (
            f"expected stderr but got {result.stderr!r}"
        )

    def test_strips_ansi_escapes_from_captured_output(self) -> None:
        """A recipe that ignores NO_COLOR cannot inject escapes into output."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["lint"])
        coloured = "\x1b[31merror\x1b[0m in \x1b]8;;file:///a.py\x07a.py\x1b]8;;\x07"
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(1, stdout=coloured, stderr="")
            result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result.stdout == "error in a.py", (
            f"expected escapes stripped but got {result.stdout!r}"
        )
        assert "\x1b" not in result.stdout, "expected no escape bytes in stdout"

    def test_empty_targets_skips_run(self) -> None:
        """Empty target list -> skips subprocess, returns the exact sentinel."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", [])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            result = exec_mod.run_build_targets(REPO, request, 12000)
        mock_run.assert_not_called()
        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="",
            exit_code=0,
            stdout="",
            stderr="",
            disk_exhausted=False,
            launched=False,
            targets=(),
        ), f"expected the exact empty-target sentinel but got {result!r}"

    @pytest.mark.parametrize(
        "launch_error",
        [
            FileNotFoundError(2, "No such file or directory", "make"),
            PermissionError(13, "Permission denied", "make"),
            OSError(8, "Exec format error", "make"),
        ],
        ids=["missing", "not-executable", "bad-format"],
    )
    def test_handles_a_launch_failure(self, launch_error: OSError) -> None:
        """Any launch OSError -> exit_code 127, a reason in stderr, unlaunched.

        A selected executable can disappear, lose its execute bit, or have no
        usable interpreter between the driver probe and the launch. All three
        mean the command never ran, so all three must be reported the same way
        rather than escaping to the caller.
        """
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])
        with mock.patch.object(exec_mod, "run_bounded", side_effect=launch_error):
            result = exec_mod.run_build_targets(REPO, request, 12000)
        enoent_exit = 127
        assert result.exit_code == enoent_exit, (
            f"expected exit_code {enoent_exit} but got {result.exit_code}"
        )
        assert "make could not be started" in result.stderr, (
            f"expected a launch-failure reason but got {result.stderr!r}"
        )
        assert result.launched is False, (
            "an executable that never started must be marked unlaunched so it "
            "is not reported as a run target"
        )

    def test_an_unresolvable_executable_is_a_launch_failure(self) -> None:
        """Resolution that fails after the probe agreed never falls back.

        Passing a bare name on would let Windows resolve it against the
        parent's ``PATH``, which is the disagreement the absolute path exists
        to prevent.
        """
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])
        with (
            mock.patch.object(exec_mod, "resolve_executable", return_value=None),
            mock.patch.object(exec_mod, "run_bounded") as mock_run,
        ):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        mock_run.assert_not_called()
        assert result == policy_mod.CommandResult(
            kind="code",
            cmd="",
            exit_code=127,
            stdout="",
            stderr="make could not be started",
            disk_exhausted=False,
            launched=False,
            targets=("check-fmt",),
        ), f"expected the exact resolution failure but got {result!r}"

    def test_a_child_that_exits_127_is_still_launched(self) -> None:
        """Exit code 127 alone does not mean the executable was missing."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(127, stderr="recipe exited 127")
            result = exec_mod.run_build_targets(REPO, request, 12000)

        child_127 = 127
        assert result.exit_code == child_127, (
            f"expected exit_code {child_127} but got {result.exit_code}"
        )
        assert result.launched is True, (
            "a started command that returns 127 itself must stay launched"
        )

    def test_a_synthetic_launch_failure_from_run_is_carried_through(self) -> None:
        """``process.run``'s own launch-failure result keeps the flag.

        A runner that reports a failed launch with a synthetic result is just
        as unlaunched as one that raises ``FileNotFoundError``, so the flag is
        read from the result rather than assumed.
        """
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", ["check-fmt"])
        synthetic = process_mod.LaunchedProcess(
            args=["make", "check-fmt"],
            returncode=1,
            stdout="",
            stderr="not executable",
            launched=False,
        )
        with mock.patch.object(exec_mod, "run_bounded", return_value=synthetic):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result.launched is False, (
            "a synthetic launch-failure result must not be reported as run"
        )

    def test_empty_targets_report_an_unlaunched_sentinel(self) -> None:
        """A group with no targets started nothing, so it is not reported as run."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        request = exec_mod.BuildTargetRequest(driver, "code", [])

        result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result.launched is False, (
            "no executable started, so the sentinel must not claim otherwise"
        )


# ---------------------------------------------------------------------------
# Disk-exhaustion classification

# ---------------------------------------------------------------------------


class TestDiskExhaustionClassification:
    """The execution adapter marks failures caused by a full disk."""

    driver = driver_mod.BuildDriver("make", "make", "Makefile")

    def _run(
        self,
        returncode: int,
        *,
        stdout: str = "",
        stderr: str = "",
        max_out: int = 12000,
    ) -> exec_mod.CommandResult:
        """Run one lint target against a stubbed process result."""
        request = exec_mod.BuildTargetRequest(self.driver, "code", ["lint"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(returncode, stdout=stdout, stderr=stderr)
            return exec_mod.run_build_targets(REPO, request, max_out)

    def test_success_never_marks_disk_exhaustion(self) -> None:
        """A zero exit stays a success even when its output reports exhaustion."""
        result = self._run(0, stdout="write error: No space left on device\n")

        assert result.disk_exhausted is False, (
            f"expected a successful run not to be marked but got {result!r}"
        )

    def test_failure_without_disk_exhaustion_stays_ordinary(self) -> None:
        """An ordinary failure is not reclassified as disk exhaustion."""
        result = self._run(2, stdout="compilation failed\n", stderr="")

        assert result.disk_exhausted is False, (
            f"expected an ordinary failure but got {result!r}"
        )

    def test_failure_with_disk_exhaustion_in_stdout_is_marked(self) -> None:
        """A full disk reported on stdout marks the command result."""
        result = self._run(
            2, stdout="write error: No space left on device\n", stderr=""
        )

        assert result.disk_exhausted is True, (
            f"expected the failure to be marked but got {result!r}"
        )

    def test_failure_with_disk_exhaustion_in_stderr_is_marked(self) -> None:
        """A full disk reported on stderr marks the command result."""
        result = self._run(1, stderr="error: os error 28\n")

        assert result.disk_exhausted is True, (
            f"expected the failure to be marked but got {result!r}"
        )

    def test_matching_uses_output_before_truncation(self) -> None:
        """Evidence past the capture limit still classifies the failure."""
        marker = "No space left on device"
        # The middle of the captured stream is dropped, so the marker survives
        # only if the classification reads the untruncated output.
        filler = "x" * 20000
        result = self._run(1, stdout=f"{filler}\n{marker}\n{filler}", stderr="")

        assert marker not in result.stdout, (
            f"expected the capture limit to truncate the stream but got "
            f"{result.stdout!r}"
        )
        assert result.disk_exhausted is True, (
            f"expected truncation not to hide the evidence but got {result!r}"
        )

    def test_zero_output_limit_still_classifies_the_failure(self) -> None:
        """A zero capture limit keeps the classification despite empty streams."""
        result = self._run(1, stdout="No space left on device\n", max_out=0)

        assert result.stdout == "", f"expected no captured output but got {result!r}"
        assert result.disk_exhausted is True, (
            f"expected the failure to stay classified but got {result!r}"
        )

    def test_ansi_escapes_do_not_hide_the_evidence(self) -> None:
        """A colour-wrapped message still matches before stripping."""
        coloured = "\x1b[31mNo space left on device\x1b[0m\n"
        result = self._run(1, stdout=coloured, stderr="")

        assert result.disk_exhausted is True, (
            f"expected the coloured evidence to match but got {result!r}"
        )

    def test_an_escape_inside_the_phrase_is_still_matched(self) -> None:
        """An escape splitting the message is removed before the second match."""
        split = "No space left on \x1b[31mdevice\x1b[0m\n"
        result = self._run(1, stdout=split, stderr="")

        assert result.disk_exhausted is True, (
            f"expected the split evidence to match after stripping but got {result!r}"
        )

    def test_an_assertion_quoting_the_phrase_is_not_exhaustion(self) -> None:
        """A failure that only quotes the phrase keeps its ordinary status."""
        result = self._run(
            1,
            stdout='assert message == "No space left on device"\n',
            stderr="",
        )

        assert result.disk_exhausted is False, (
            f"expected the assertion not to be classified but got {result!r}"
        )

    def test_a_traceback_source_line_is_not_disk_exhaustion(self) -> None:
        """A source excerpt naming ENOSPC is not a write failure."""
        traceback = (
            "Traceback (most recent call last):\n"
            '  File "x.py", line 3, in <module>\n'
            "    raise RuntimeError(ENOSPC)\n"
            "NameError: name 'ENOSPC' is not defined\n"
        )
        result = self._run(1, stderr=traceback)

        assert result.disk_exhausted is False, (
            f"expected the traceback not to be classified but got {result!r}"
        )

    def test_an_npm_error_code_report_is_exhaustion(self) -> None:
        """The npm "code ENOSPC" form is recognized."""
        result = self._run(1, stderr="npm ERR! code ENOSPC\n")

        assert result.disk_exhausted is True, (
            f"expected the npm report to classify but got {result!r}"
        )

    def test_an_unknown_rule_code_is_not_exhaustion(self) -> None:
        """A bare code mention in a lint diagnostic does not classify."""
        result = self._run(1, stderr="lint: unknown rule code ENOSPC\n")

        assert result.disk_exhausted is False, (
            f"expected the lint diagnostic not to classify but got {result!r}"
        )

    def test_a_watch_limit_split_across_streams_is_not_exhaustion(self) -> None:
        """The errno on stdout belongs to the reason on stderr."""
        result = self._run(
            1,
            stdout="npm ERR! code ENOSPC\n",
            stderr="npm ERR! System limit for number of file watchers reached\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the split streams not to classify but got {result!r}"
        )

    def test_a_coloured_watch_limit_is_not_exhaustion(self) -> None:
        """Colour inside the watch-limit reason cannot bypass the exclusion."""
        result = self._run(
            1,
            stderr=(
                "Error: ENOSPC: System limit for number of file "
                "\x1b[31mwatchers\x1b[0m reached\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the coloured watch limit not to classify but got {result!r}"
        )

    def test_a_coloured_genuine_report_is_exhaustion(self) -> None:
        """Colour inside an exhaustion phrase is stripped before the second pass."""
        result = self._run(
            1,
            stderr="OSError: [Errno 28] No space left on \x1b[31mdevice\x1b[0m\n",
        )

        assert result.disk_exhausted is True, (
            f"expected the coloured report to classify but got {result!r}"
        )

    def test_a_split_watch_limit_report_is_not_exhaustion(self) -> None:
        """The npm errno line belongs to the watch-limit line below it."""
        result = self._run(
            1,
            stderr=(
                "npm ERR! code ENOSPC\n"
                "npm ERR! System limit for number of file watchers reached\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the split watch limit not to classify but got {result!r}"
        )

    def test_an_error_code_enospc_report_is_exhaustion(self) -> None:
        """The "error code ENOSPC" report form is recognized."""
        result = self._run(1, stderr="error code ENOSPC\n")

        assert result.disk_exhausted is True, (
            f"expected the error-code report to classify but got {result!r}"
        )

    def test_a_genuine_errno_report_is_exhaustion(self) -> None:
        """The error-value forms remain eligible."""
        result = self._run(1, stderr="OSError: [Errno 28] No space left on device\n")

        assert result.disk_exhausted is True, (
            f"expected the errno report to classify but got {result!r}"
        )


class TestRunBuildTargetsGuards:
    """Success and setup paths that must never be marked as exhaustion."""

    driver = driver_mod.BuildDriver("make", "make", "Makefile")

    def test_empty_targets_are_never_marked(self) -> None:
        """The empty-target sentinel is a success with no stream to inspect."""
        request = exec_mod.BuildTargetRequest(self.driver, "code", [])
        result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result.disk_exhausted is False, (
            f"expected the sentinel to stay unmarked but got {result!r}"
        )

    def test_missing_executable_is_never_marked(self) -> None:
        """A missing executable is a setup failure, not disk exhaustion."""
        request = exec_mod.BuildTargetRequest(self.driver, "code", ["check-fmt"])
        with mock.patch.object(
            exec_mod,
            "run_bounded",
            side_effect=FileNotFoundError(2, "No such file or directory", "make"),
        ):
            result = exec_mod.run_build_targets(REPO, request, 12000)

        assert result.disk_exhausted is False, (
            f"expected the launch failure to stay unmarked but got {result!r}"
        )


class _ClassificationBase:
    """Shared runner for captured-stream classification cases."""

    driver = driver_mod.BuildDriver("make", "make", "Makefile")

    def _run(
        self,
        returncode: int,
        *,
        stdout: str = "",
        stderr: str = "",
    ) -> exec_mod.CommandResult:
        """Run one lint target against a stubbed process result."""
        request = exec_mod.BuildTargetRequest(self.driver, "code", ["lint"])
        with mock.patch.object(exec_mod, "run_bounded") as mock_run:
            mock_run.return_value = _completed(returncode, stdout=stdout, stderr=stderr)
            return exec_mod.run_build_targets(REPO, request, 12000)


class TestRecoveryClassification(_ClassificationBase):
    """Recovery wording must not hide disk or watch evidence around it."""

    def test_a_recovered_watch_warning_does_not_hide_a_disk_error(self) -> None:
        """A warning about the watch limit does not suppress a write failure."""
        result = self._run(
            1,
            stderr=(
                "warning: System limit for number of file watchers reached; "
                "using polling\n"
                "compiler: error writing /repo/target: No space left on device\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write failure to classify but got {result!r}"
        )

    def test_a_recovered_prerequisite_message_is_not_exhaustion(self) -> None:
        """An explicit recovery message is a handled condition, not a failure."""
        result = self._run(
            1,
            stderr="prerequisite: recovered from No space left on device\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the recovery message not to classify but got {result!r}"
        )

    def test_a_recovery_message_with_a_write_verb_still_classifies(self) -> None:
        """A write failure reported after a recovery still counts."""
        result = self._run(
            1,
            stderr=(
                "recovered after No space left on device; "
                "error writing /repo/cache: ENOSPC\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write report to classify but got {result!r}"
        )

    def test_a_recovery_line_naming_a_write_object_is_not_exhaustion(self) -> None:
        """A write word inside the recovered condition stays handled."""
        result = self._run(
            1,
            stderr="recovered from write failure: No space left on device\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the recovered condition not to classify but got {result!r}"
        )

    def test_a_later_lint_clause_does_not_make_recovery_evidence(self) -> None:
        """The disk phrase belongs to the recovered condition, not the lint."""
        result = self._run(
            1,
            stderr=(
                "prerequisite: recovered from write failure: "
                "No space left on device; lint failed\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected only the later lint clause to remain but got {result!r}"
        )

    def test_a_quoted_watch_limit_does_not_hide_a_disk_error(self) -> None:
        """An expectation quoting the watch phrase is not watch evidence."""
        result = self._run(
            1,
            stdout=(
                'assert message == "System limit for number of file watchers reached"\n'
            ),
            stderr="OSError: [Errno 28] No space left on device\n",
        )

        assert result.disk_exhausted is True, (
            f"expected the disk report to classify but got {result!r}"
        )

    def test_an_unrelated_write_verb_does_not_make_a_watch_failure_disk(
        self,
    ) -> None:
        """A write verb in another clause does not validate the watch phrase."""
        result = self._run(
            1,
            stderr=(
                "inotify_add_watch failed: No space left on device; "
                "writing diagnostics to stderr\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the watch failure to block but got {result!r}"
        )

    def test_a_watch_creation_clause_does_not_validate_an_enospc(
        self,
    ) -> None:
        """A create verb describing the watch operation is not a disk write."""
        result = self._run(
            1,
            stderr="inotify_add_watch failed while creating a watch; error: ENOSPC\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the watch failure to block but got {result!r}"
        )

    def test_a_watch_creation_clause_does_not_validate_a_phrase(self) -> None:
        """A create verb in the watch clause does not validate the phrase."""
        result = self._run(
            1,
            stderr=(
                "inotify_add_watch failed while creating a watch: "
                "No space left on device\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the watch failure to block but got {result!r}"
        )

    def test_a_watch_enospc_with_an_unrelated_write_verb_does_not_classify(
        self,
    ) -> None:
        """A report in the watch clause cannot borrow a later write verb."""
        result = self._run(
            1,
            stderr=(
                "inotify_add_watch failed: ENOSPC; writing diagnostics to stderr\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the watch report to block but got {result!r}"
        )

    def test_an_independent_enospc_write_beside_a_watch_phrase_classifies(
        self,
    ) -> None:
        """A phrase in the watch clause does not pre-empt a later ENOSPC write."""
        result = self._run(
            1,
            stderr=(
                "watch limit reached: No space left on device; "
                "error writing /repo/cache: ENOSPC\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the independent write report to classify but got {result!r}"
        )

    def test_a_write_error_and_code_beside_a_watch_warning_classify(self) -> None:
        """A code in the next clause still belongs to its write error."""
        result = self._run(
            1,
            stderr=(
                "warning: watch limit reached; using polling; "
                "compiler: error writing /repo/output; code: ENOSPC\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write error and code to classify but got {result!r}"
        )

    def test_a_write_failure_beside_a_watch_warning_on_one_line_classifies(
        self,
    ) -> None:
        """An independent write failure survives a same-line watch warning."""
        result = self._run(
            1,
            stderr=(
                "warning: watch limit reached; using polling; "
                "compiler: error writing /repo/output: No space left on device\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write failure to classify but got {result!r}"
        )

    def test_a_write_error_and_its_code_in_separate_clauses_classify(self) -> None:
        """A reported code stays connected to the write error before it."""
        result = self._run(
            1,
            stderr="compiler: error writing /repo/output; code: ENOSPC\n",
        )

        assert result.disk_exhausted is True, (
            f"expected the reported code to classify but got {result!r}"
        )

    def test_a_write_error_and_an_identifier_mention_do_not_classify(self) -> None:
        """A write clause cannot borrow the name of an undefined identifier."""
        result = self._run(
            1,
            stderr="compiler: write failed; ENOSPC is not defined\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the identifier mention not to classify but got {result!r}"
        )

    def test_a_disk_failure_before_a_recovery_clause_still_classifies(self) -> None:
        """A later recovery concerns its own condition, not the write failure."""
        result = self._run(
            1,
            stderr=(
                "compiler: error writing /repo/output: No space left on device; "
                "worker recovered from an earlier startup error\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write failure to classify but got {result!r}"
        )

    def test_a_watch_failure_before_a_recovery_clause_still_blocks(self) -> None:
        """An earlier watch failure suppresses a bare errno on another stream."""
        result = self._run(
            1,
            stdout=(
                "worker: inotify_add_watch failed; "
                "recovered from an earlier startup error\n"
            ),
            stderr="OSError: [Errno 28] No space left on device\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the watch failure to block but got {result!r}"
        )

    def test_a_watch_failure_after_a_recovery_clause_still_blocks(self) -> None:
        """A later watch failure suppresses a bare errno on another stream."""
        result = self._run(
            1,
            stdout=("worker: recovered from startup error; inotify_add_watch failed\n"),
            stderr="OSError: [Errno 28] No space left on device\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the watch failure to block but got {result!r}"
        )

    def test_a_recovery_line_with_split_later_clauses_is_not_exhaustion(
        self,
    ) -> None:
        """A write-only clause and an identifier clause do not combine."""
        result = self._run(
            1,
            stderr=(
                "recovered from No space left on device; write completed; "
                "lint: error ENOSPC is not defined\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the split clauses not to classify but got {result!r}"
        )


class TestInotifyClassification(_ClassificationBase):
    """Inotify paths and failures must not be confused with disk exhaustion."""

    def test_an_exhaustion_report_with_an_inotify_path_is_classified(self) -> None:
        """A path containing the word inotify does not suppress evidence."""
        result = self._run(
            1,
            stderr=(
                "OSError: [Errno 28] No space left on device: '/repo/inotify/cache'\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the report to classify but got {result!r}"
        )

    def test_an_inotify_watch_limit_is_not_disk_exhaustion(self) -> None:
        """ENOSPC from the inotify watch limit is a different resource."""
        result = self._run(
            1,
            stderr="Error: ENOSPC: System limit for number of file watchers reached\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the watch limit not to be classified but got {result!r}"
        )

    def test_an_inotify_path_does_not_suppress_a_genuine_report(self) -> None:
        """A path component naming inotify_add_watch is not a watch limit."""
        result = self._run(
            1,
            stderr=(
                "npm ERR! code ENOSPC\nnpm ERR! path /repo/inotify_add_watch/cache\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the genuine report to classify but got {result!r}"
        )

    def test_a_bare_errno_line_after_a_watch_error_is_not_exhaustion(self) -> None:
        """Error context alone does not make the watch operation's errno a disk."""
        result = self._run(
            1,
            stderr=(
                "inotify_add_watch failed\n"
                "OSError: [Errno 28] No space left on device\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the watch errno not to classify but got {result!r}"
        )

    def test_an_explicit_enospc_write_beside_a_watch_warning_is_exhaustion(
        self,
    ) -> None:
        """A write report with the errno survives a watch-limit warning."""
        result = self._run(
            1,
            stderr=(
                "warning: watch limit reached\nerror writing /repo/cache: ENOSPC\n"
            ),
        )

        assert result.disk_exhausted is True, (
            f"expected the write report to classify but got {result!r}"
        )

    def test_a_pytest_source_context_line_is_not_exhaustion(self) -> None:
        """Unmarked pytest source context is code, not a failure report."""
        result = self._run(
            1,
            stdout=(
                '    message = "No space left on device"\n'
                ">       assert message\n"
                "E       AssertionError\n"
            ),
        )

        assert result.disk_exhausted is False, (
            f"expected the source context not to classify but got {result!r}"
        )

    def test_traceback_state_does_not_cross_streams(self) -> None:
        """A stdout traceback header must not swallow stderr evidence."""
        result = self._run(
            1,
            stdout="Traceback (most recent call last):",
            stderr="    write error: No space left on device\n",
        )

        assert result.disk_exhausted is True, (
            f"expected the stderr write error to classify but got {result!r}"
        )

    def test_an_indented_write_error_before_a_marker_is_exhaustion(self) -> None:
        """A bare > line is not a pytest frame, so the write line counts."""
        result = self._run(
            1,
            stderr="    write: No space left on device\n> cleanup\n",
        )

        assert result.disk_exhausted is True, (
            f"expected the write error to classify but got {result!r}"
        )

    def test_a_split_inotify_error_is_not_exhaustion(self) -> None:
        """The OS error line belongs to the failed watch operation."""
        result = self._run(
            1,
            stderr="inotify_add_watch failed\nNo space left on device\n",
        )

        assert result.disk_exhausted is False, (
            f"expected the split watch error not to classify but got {result!r}"
        )


class TestStripAnsi:
    """Tests for strip_ansi()."""

    def test_strips_bel_terminated_osc(self) -> None:
        """A BEL-terminated OSC sequence is removed with its payload."""
        assert exec_mod.strip_ansi("\x1b]0;title\x07ok") == "ok"

    def test_stops_osc_at_first_st_terminator(self) -> None:
        """An ST-terminated hyperlink keeps its label and trailing diagnostic."""
        hyperlink = "\x1b]8;;file:///a.py\x1b\\a.py\x1b]8;;\x1b\\:42: error: broken"

        result = exec_mod.strip_ansi(hyperlink)

        assert result == "a.py:42: error: broken", (
            f"expected the label and diagnostic to survive but got {result!r}"
        )

    def test_preserves_text_between_st_terminated_links(self) -> None:
        """Multiple hyperlinks do not erase diagnostics between them."""
        text = (
            "\x1b]8;;a\x1b\\a\x1b]8;;\x1b\\ and \x1b]8;;b\x1b\\b\x1b]8;;\x1b\\: broken"
        )

        result = exec_mod.strip_ansi(text)

        assert result == "a and b: broken", (
            f"expected intervening text to survive but got {result!r}"
        )

    def test_strips_charset_designation(self) -> None:
        """A short ESC sequence such as a charset designation is removed."""
        assert exec_mod.strip_ansi("\x1b(Berror") == "error"

    def test_strips_sos_payload(self) -> None:
        """An SOS string is removed with its payload, not just its introducer."""
        assert exec_mod.strip_ansi("\x1bXhidden\x1b\\visible") == "visible"

    def test_strips_unterminated_osc_to_end_of_output(self) -> None:
        """Output cut off mid-OSC does not leak the control-string payload."""
        assert exec_mod.strip_ansi("\x1b]0;hidden") == ""

    def test_strips_unterminated_csi_to_end_of_output(self) -> None:
        """Output cut off mid-CSI does not leak parameter bytes."""
        assert exec_mod.strip_ansi("\x1b[0;31") == ""

    def test_keeps_bel_inside_sos_payload(self) -> None:
        """BEL belongs to the SOS payload; only ST ends the string."""
        text = "\x1bXbefore\x07hidden\x1b\\visible"

        result = exec_mod.strip_ansi(text)

        assert result == "visible", (
            f"expected the whole SOS string to be removed but got {result!r}"
        )


# ---------------------------------------------------------------------------


class TestTargetsForCategories:
    """Tests for targets_for_categories()."""

    def test_empty_returns_empty(self) -> None:
        """Check no categories yield no targets."""
        result = policy_mod.targets_for_categories(set())
        assert result == [], f"expected empty list but got {result!r}"

    def test_code_returns_targets(self) -> None:
        """Check code changes select the check-fmt, lint, and typecheck targets."""
        cats = {"code"}
        result = policy_mod.targets_for_categories(cats)
        assert result == ["check-fmt", "lint", "typecheck"], (
            f"expected code targets but got {result!r}"
        )

    def test_markdown_returns_targets(self) -> None:
        """Check the markdown category maps to the markdownlint and nixie targets."""
        cats = {"markdown"}
        result = policy_mod.targets_for_categories(cats)
        assert result == ["markdownlint", "nixie"], (
            f"expected markdown targets but got {result!r}"
        )

    def test_include_filter(self) -> None:
        """Check the include set restricts targets to the listed categories."""
        cats = {"code", "markdown"}
        result = policy_mod.targets_for_categories(cats, include={"code"})
        assert result == ["check-fmt", "lint", "typecheck"], (
            f"expected only code targets but got {result!r}"
        )

    @pytest.mark.parametrize(
        "include",
        [{"markdown"}, {"unknown", "markdown"}],
        ids=["markdown-only", "unknown-plus-markdown"],
    )
    def test_an_excluded_category_does_not_stop_markdown_targets(
        self, include: set[str]
    ) -> None:
        """Excluding code skips that category without ending the loop."""
        result = policy_mod.targets_for_categories(
            {"code", "markdown"}, include=include
        )

        assert result == ["markdownlint", "nixie"], (
            f"expected the markdown targets for {include!r} but got {result!r}"
        )

    def test_select_targets_filters_missing_targets(self) -> None:
        """Check targets missing from the available set are dropped."""
        result = policy_mod.select_targets(
            {"code", "markdown"}, {"check-fmt", "typecheck", "nixie"}
        )
        assert result == ["check-fmt", "typecheck", "nixie"]


# ---------------------------------------------------------------------------
# TestDefaultCategories

# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# detect_categories

# ---------------------------------------------------------------------------


class TestDetectCategories:
    """Tests for detect_categories()."""

    def test_empty_file_list(self) -> None:
        """Check an empty file list detects no categories."""
        cats = policy_mod.detect_categories([])
        assert cats == set(), f"expected empty set for empty list but got {cats}"

    def test_py_file(self) -> None:
        """Check a Python file is classified as code."""
        cats = policy_mod.detect_categories(["src/app.py"])
        assert cats == {"code"}

    def test_ts_file(self) -> None:
        """Check a TypeScript file is classified as code."""
        cats = policy_mod.detect_categories(["src/app.ts"])
        assert cats == {"code"}

    def test_md_file(self) -> None:
        """Check a Markdown file is classified as markdown."""
        cats = policy_mod.detect_categories(["docs/readme.md"])
        assert cats == {"markdown"}

    def test_mixed_py_and_md(self) -> None:
        """Check a mix of Python and Markdown files yields both categories."""
        cats = policy_mod.detect_categories(["src/app.py", "docs/readme.md"])
        assert cats == {"code", "markdown"}


# ---------------------------------------------------------------------------
# truncate
# ---------------------------------------------------------------------------


#: A distinct-character string whose boundary slices are readable literals.
_TRUNCATE_TEXT = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


class TestTruncate:
    """Tests for truncate()."""

    @pytest.mark.parametrize(
        ("limit", "expected"),
        [
            (-1, ""),
            (0, ""),
            (1, "a"),
            (27, "abcdefghijklmnopqrstuvwxyzA"),
            (28, "abcdefghijklmnopqrstuvwxyzAB"),
            (29, "\n... (output truncated) ...\n9"),
            (31, "a\n... (output truncated) ...\n89"),
            (40, "abcdef\n... (output truncated) ...\n456789"),
            (61, "abcdefghijklmnop\n... (output truncated) ...\nTUVWXYZ0123456789"),
            (62, _TRUNCATE_TEXT),
        ],
        ids=[
            "negative",
            "zero",
            "one",
            "marker-minus-one",
            "marker-length",
            "marker-plus-one",
            "marker-plus-three",
            "head-and-tail",
            "one-short-of-length",
            "exact-length",
        ],
    )
    def test_each_boundary_returns_the_literal_text(
        self, limit: int, expected: str
    ) -> None:
        """Each limit keeps exactly the documented characters."""
        result = exec_mod.truncate(_TRUNCATE_TEXT, limit)

        assert result == expected, (
            f"expected {expected!r} for limit {limit} but got {result!r}"
        )

    def test_input_shorter_than_max(self) -> None:
        """Check input shorter than the limit is returned unchanged."""
        result = exec_mod.truncate("hello", 10)
        assert result == "hello", f"expected unchanged 'hello' but got {result!r}"


# ---------------------------------------------------------------------------
# strip_ansi properties

# ---------------------------------------------------------------------------


_OSC_ALPHABET = st.characters(blacklist_characters="\x1b\x07")
_STRING_ALPHABET = st.characters(blacklist_characters="\x1b")
_TERMINATED_CSI = st.text(alphabet="0123456789;?", max_size=8).map(
    lambda body: f"\x1b[{body}m"
)
_TERMINATED_OSC_BEL = st.text(alphabet=_OSC_ALPHABET, max_size=8).map(
    lambda body: f"\x1b]{body}\x07"
)
_TERMINATED_OSC_ST = st.text(alphabet=_OSC_ALPHABET, max_size=8).map(
    lambda body: f"\x1b]{body}\x1b\\"
)
_TERMINATED_STRING = st.sampled_from("PX^_").flatmap(
    lambda introducer: st.text(alphabet=_STRING_ALPHABET, max_size=8).map(
        lambda body: f"\x1b{introducer}{body}\x1b\\"
    )
)
_TERMINATED_DOCUMENT = st.lists(
    st.one_of(
        _TERMINATED_CSI,
        _TERMINATED_OSC_BEL,
        _TERMINATED_OSC_ST,
        _TERMINATED_STRING,
        st.text(alphabet=st.characters(blacklist_characters="\x1b"), max_size=8),
    ),
    max_size=10,
).map("".join)

_UNTERMINATED_CSI = st.text(alphabet="0123456789;?", max_size=8).map(
    lambda body: f"\x1b[{body}"
)
_UNTERMINATED_OSC = st.text(alphabet=_OSC_ALPHABET, max_size=8).map(
    lambda body: f"\x1b]{body}"
)
_UNTERMINATED_STRING = st.sampled_from("PX^_").flatmap(
    lambda introducer: st.text(alphabet=_STRING_ALPHABET, max_size=8).map(
        lambda body: f"\x1b{introducer}{body}"
    )
)
_UNTERMINATED_SEQUENCE = st.one_of(
    _UNTERMINATED_CSI, _UNTERMINATED_OSC, _UNTERMINATED_STRING
)


class TestStripAnsiProperties:
    """Hypothesis properties for the escape sanitiser."""

    @given(_TERMINATED_DOCUMENT)
    def test_terminated_documents_have_no_escape_bytes(self, document: str) -> None:
        """Complete control sequences never leave an ESC byte behind."""
        assert "\x1b" not in exec_mod.strip_ansi(document)

    @given(st.text(alphabet=st.characters(blacklist_characters="\x1b")))
    def test_text_without_esc_is_unchanged(self, text: str) -> None:
        """Text with no escape character passes through unchanged."""
        assert exec_mod.strip_ansi(text) == text

    @given(_TERMINATED_DOCUMENT)
    def test_strip_is_idempotent(self, document: str) -> None:
        """Stripping a well-formed document twice equals stripping it once."""
        once = exec_mod.strip_ansi(document)

        assert exec_mod.strip_ansi(once) == once

    @given(_UNTERMINATED_SEQUENCE)
    def test_unterminated_sequences_consume_to_end(self, sequence: str) -> None:
        """A control string cut off by end of output leaves no payload."""
        assert exec_mod.strip_ansi(sequence) == ""
