"""Drive captured output through the real classifier into the pipeline."""

from __future__ import annotations

import json
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import typing as typ
from unittest import mock

import pytest
from quality_support import GIT_FACTS, REPO, _unused_upstream_source

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod

if typ.TYPE_CHECKING:
    from pathlib import Path


class TestClassifierThroughPipeline:
    """Captured output reaches the decision through the real classifier."""

    def _run(self, stdout: str = "", stderr: str = "") -> int:
        """Run the pipeline with the real adapter and a stubbed process."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        passing = pipeline_mod.BranchStateGateDecision(gate="test", outcome="pass")

        def fake_run(cmd: list[str], _repo: Path) -> subprocess.CompletedProcess[str]:
            """Return the supplied output with a failed exit status."""
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout=stdout, stderr=stderr
            )

        with (
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(REPO, None)),
            mock.patch.object(
                pipeline_mod, "collect_git_facts", return_value=GIT_FACTS
            ),
            mock.patch.object(
                pipeline_mod, "ensure_base_ref", return_value=(True, None, False)
            ),
            mock.patch.object(
                pipeline_mod, "merge_base", return_value=("abc123", None)
            ),
            mock.patch.object(
                pipeline_mod, "changed_files", return_value=(["src/app.py"], None)
            ),
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(pipeline_mod, "get_build_targets", return_value={"lint"}),
            mock.patch.object(exec_mod, "run", fake_run),
            mock.patch.object(
                pipeline_mod, "uncommitted_changes_gate", return_value=passing
            ),
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=passing
            ),
            mock.patch.object(pipeline_mod, "pr_rebase_check", return_value=0),
        ):
            return pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _unused_upstream_source,
            )

    def test_captured_exhaustion_output_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A real ENOSPC stream is classified and allows the stop."""
        rc = self._run(stderr="write failed: No space left on device\n")

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_captured_npm_error_code_output_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The npm "code ENOSPC" form reaches the indeterminate decision."""
        rc = self._run(stderr="npm ERR! code ENOSPC\n")

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_captured_split_watch_limit_output_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A split watch-limit report is not exhaustion and blocks."""
        rc = self._run(
            stderr=(
                "npm ERR! code ENOSPC\n"
                "npm ERR! System limit for number of file watchers reached\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_inotify_path_allows_a_genuine_report(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A path naming inotify_add_watch does not suppress the npm report."""
        rc = self._run(
            stderr=(
                "npm ERR! code ENOSPC\nnpm ERR! path /repo/inotify_add_watch/cache\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_captured_watch_errno_line_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bare OSError line after a watch error belongs to the watch."""
        rc = self._run(
            stderr=(
                "inotify_add_watch failed\n"
                "OSError: [Errno 28] No space left on device\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_recovered_watch_warning_allows_a_disk_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A recovered watch warning beside a write failure allows the stop."""
        rc = self._run(
            stderr=(
                "warning: System limit for number of file watchers reached; "
                "using polling\n"
                "compiler: error writing /repo/target: No space left on device\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_captured_split_inotify_error_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A split watch error is not disk exhaustion."""
        rc = self._run(stderr="inotify_add_watch failed\nNo space left on device\n")

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_split_stream_watch_limit_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A watch limit split across streams is not exhaustion."""
        rc = self._run(
            stdout="npm ERR! code ENOSPC\n",
            stderr="npm ERR! System limit for number of file watchers reached\n",
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_coloured_watch_limit_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Colour in the watch-limit reason does not bypass the exclusion."""
        rc = self._run(
            stderr=(
                "Error: ENOSPC: System limit for number of file "
                "\x1b[31mwatchers\x1b[0m reached\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_coloured_exhaustion_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Colour inside a genuine exhaustion phrase still allows the stop."""
        rc = self._run(
            stderr="OSError: [Errno 28] No space left on \x1b[31mdevice\x1b[0m\n"
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_captured_unknown_rule_code_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A lint diagnostic naming a rule code does not allow the stop."""
        rc = self._run(stderr="lint: unknown rule code ENOSPC\n")

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_captured_watch_limit_output_still_blocks(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A watch-limit diagnostic is not exhaustion and blocks."""
        rc = self._run(
            stderr="Error: ENOSPC: System limit for number of file watchers reached\n"
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )
        assert "Command failed (exit 1)" in payload["reason"], (
            f"expected the command failure in the reason but got {payload['reason']!r}"
        )

    def test_captured_prerequisite_marker_masks_the_target_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The documented within-invocation exception, end to end.

        The combined stream contains a recovered marker and an unrelated
        failure. The classifier cannot attribute them, so the invocation is
        indeterminate; this pins the acknowledged exception.
        """
        rc = self._run(
            stderr=(
                "prerequisite: recovered from No space left on device\n"
                "src/app.py:1:1: E501 line too long\n"
            )
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )
