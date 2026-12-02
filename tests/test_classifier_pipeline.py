"""Drive captured output through the real classifier into the pipeline."""

from __future__ import annotations

import json
import typing as typ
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
    enumerated,
    repository_factory,
)

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import execution as exec_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.exhaustion import streams_report_exhaustion

if typ.TYPE_CHECKING:
    from pathlib import Path


class TestClassifierThroughPipeline:
    """Captured output reaches the decision through the real classifier."""

    def _run(self, stdout: str = "", stderr: str = "") -> int:
        """Run the pipeline with the real adapter and a stubbed process."""
        driver = driver_mod.BuildDriver("make", "make", "Makefile")
        passing = pipeline_mod.BranchStateGateDecision(gate="test", outcome="pass")

        def fake_run(
            cmd: list[str], _repo: Path, _max_chars: int, **_kwargs: object
        ) -> process_mod.LaunchedProcess:
            """Return the supplied output with a failed exit status."""
            return process_mod.LaunchedProcess(
                args=cmd,
                returncode=1,
                stdout=stdout,
                stderr=stderr,
                disk_exhausted=streams_report_exhaustion(stdout, stderr),
            )

        with (
            mock.patch.object(pipeline_mod, "select_build_driver", return_value=driver),
            mock.patch.object(
                pipeline_mod, "get_build_targets", return_value=enumerated({"lint"})
            ),
            mock.patch.object(exec_mod, "run_bounded", fake_run),
            mock.patch.object(
                pipeline_mod, "uncommitted_changes_gate", return_value=passing
            ),
            mock.patch.object(
                pipeline_mod, "unpushed_commits_gate", return_value=passing
            ),
            mock.patch.object(pipeline_mod, "pr_rebase_gate", return_value=None),
        ):
            return pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                state_mod.StopCheckOptions(always_fetch=False, max_out=12000),
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=("src/app.py",))
                ),
                warn=no_warnings,
            )

    @pytest.mark.parametrize(
        ("stdout", "stderr"),
        [
            pytest.param(
                "",
                "write failed: No space left on device\n",
                id="enospc-stderr",
            ),
            pytest.param("", "npm ERR! code ENOSPC\n", id="npm-error-code"),
            pytest.param(
                "",
                "npm ERR! code ENOSPC\nnpm ERR! path /repo/inotify_add_watch/cache\n",
                id="inotify-path-in-report",
            ),
            pytest.param(
                "",
                "warning: System limit for number of file watchers reached; "
                "using polling\n"
                "compiler: error writing /repo/target: No space left on device\n",
                id="recovered-watch-warning",
            ),
            pytest.param(
                "",
                "OSError: [Errno 28] No space left on \x1b[31mdevice\x1b[0m\n",
                id="coloured-exhaustion",
            ),
            pytest.param(
                "",
                "compiler: error writing /repo/output: No space left on device; "
                "worker recovered from an earlier startup error\n",
                id="disk-failure-before-recovery",
            ),
            pytest.param(
                "",
                "compiler: error writing /repo/output; code: ENOSPC\n",
                id="write-error-code-in-later-clause",
            ),
            pytest.param(
                "",
                "warning: watch limit reached; using polling; "
                "compiler: error writing /repo/output: No space left on device\n",
                id="write-failure-beside-same-line-watch-warning",
            ),
            pytest.param(
                "",
                "warning: watch limit reached; using polling; "
                "compiler: error writing /repo/output; code: ENOSPC\n",
                id="write-code-beside-same-line-watch-warning",
            ),
            pytest.param(
                "",
                "watch limit reached: No space left on device; "
                "error writing /repo/cache: ENOSPC\n",
                id="independent-enospc-beside-watch-phrase",
            ),
        ],
    )
    def test_captured_exhaustion_output_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str], stdout: str, stderr: str
    ) -> None:
        """Output that reports real exhaustion is classified and allows the stop."""
        rc = self._run(stdout=stdout, stderr=stderr)

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    @pytest.mark.parametrize(
        ("stdout", "stderr"),
        [
            pytest.param(
                "",
                "npm ERR! code ENOSPC\n"
                "npm ERR! System limit for number of file watchers reached\n",
                id="split-watch-limit",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed\n"
                "OSError: [Errno 28] No space left on device\n",
                id="watch-errno-line",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed\nNo space left on device\n",
                id="split-inotify-line",
            ),
            pytest.param(
                "npm ERR! code ENOSPC\n",
                "npm ERR! System limit for number of file watchers reached\n",
                id="watch-limit-split-stream",
            ),
            pytest.param(
                "",
                "Error: ENOSPC: System limit for number of file "
                "\x1b[31mwatchers\x1b[0m reached\n",
                id="coloured-watch-limit",
            ),
            pytest.param(
                "",
                "lint: unknown rule code ENOSPC\n",
                id="unknown-rule-code",
            ),
            pytest.param(
                "",
                "compiler: write failed; ENOSPC is not defined\n",
                id="write-error-identifier-mention",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed: No space left on device; "
                "writing diagnostics to stderr\n",
                id="watch-failure-with-unrelated-write-verb",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed: ENOSPC; writing diagnostics to stderr\n",
                id="watch-enospc-with-unrelated-write-verb",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed while creating a watch; error: ENOSPC\n",
                id="watch-creation-clause-with-enospc",
            ),
            pytest.param(
                "",
                "inotify_add_watch failed while creating a watch: "
                "No space left on device\n",
                id="watch-creation-clause-with-phrase",
            ),
            pytest.param(
                "",
                "prerequisite: recovered from write failure: "
                "No space left on device; lint failed\n",
                id="recovered-write-object-before-lint",
            ),
            pytest.param(
                "worker: recovered from startup error; inotify_add_watch failed\n",
                "OSError: [Errno 28] No space left on device\n",
                id="watch-failure-after-recovery",
            ),
            pytest.param(
                "worker: inotify_add_watch failed; "
                "recovered from an earlier startup error\n",
                "OSError: [Errno 28] No space left on device\n",
                id="watch-failure-before-recovery",
            ),
        ],
    )
    def test_captured_non_exhaustion_output_still_blocks(
        self, capsys: pytest.CaptureFixture[str], stdout: str, stderr: str
    ) -> None:
        """Output that mentions ENOSPC without exhaustion evidence blocks."""
        rc = self._run(stdout=stdout, stderr=stderr)

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        payload = json.loads(captured.out)
        assert payload["decision"] == "block", (
            f"expected a blocking decision but got {payload['decision']!r}"
        )

    def test_a_watch_limit_block_reports_the_command_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The blocking reason names the failed command for a watch limit."""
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

    def test_a_recovered_prerequisite_block_writes_no_skip_notice(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An explicit recovery message is not exhaustion evidence."""
        rc = self._run(
            stderr=(
                "prerequisite: recovered from No space left on device\n"
                "src/app.py:1:1: E501 line too long\n"
            )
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
        assert captured.err == "", f"expected no skip notice but got {captured.err!r}"
