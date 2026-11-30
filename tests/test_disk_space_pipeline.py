"""Exercise disk-space preparation through the stop-hook pipeline."""

from __future__ import annotations

import contextlib
import types
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from branch_support import gate_ports
from decision_log_support import _make_log, _settings
from fs_support import FakeFilesystem
from observer_support import no_warnings
from pipeline_logging_support import decision_records, finish_record
from preparation_support import FakePreparation, preparation_factory
from quality_support import (
    GIT_FACTS,
    REPO,
    FakeRepositoryOperations,
    UnusedRepositoryFacts,
    _unused_upstream_source,
    repository_factory,
)

from post_turn_quality_stop_hook import disk_probe as probe_mod
from post_turn_quality_stop_hook import disk_space as policy_mod
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.config import Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.recording import InvocationLog

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Free space the shared autouse fixture reports: one tebibyte, far above any
#: sane threshold.
TESTING_FREE_BYTES = 1024**4


def _usage(free: int) -> types.SimpleNamespace:
    """Build the part of ``shutil.disk_usage``'s result the policy reads."""
    return types.SimpleNamespace(total=free, used=0, free=free)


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


class TestPrepareRunStopChecks:
    """Tests for immutable preparation outcomes."""

    def test_low_temporary_space_stops_before_git_facts(self) -> None:
        """A full temporary volume stops preparation with a notice."""
        temp_dir = Path("/small/tmp")

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report a nearly full volume for the temporary directory."""
            free = 0 if path == temp_dir else TESTING_FREE_BYTES
            return _usage(free)

        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (temp_dir,)),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert notice is not None, "expected a skip notice for the operator"
        assert str(temp_dir) in notice, (
            f"expected the filled volume in the notice but got {notice!r}"
        )
        assert "0 B free" in notice, (
            f"expected the measured free space in the notice but got {notice!r}"
        )
        assert "quality gates skipped" in notice, (
            f"expected the notice to say the gates were skipped but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    def test_low_repository_space_stops_before_git_facts(self) -> None:
        """A full repository volume stops preparation with a notice."""
        probed: list[Path] = []

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the repository volume as low."""
            probed.append(path)
            free = 1024 * 1024 if path == REPO else TESTING_FREE_BYTES
            return _usage(free)

        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (Path("/scratch/tmp"),)),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert REPO in probed, (
            f"expected the repository volume to be measured but got {probed!r}"
        )
        assert notice is not None, "expected a skip notice for the operator"
        assert str(REPO) in notice, (
            f"expected the filled volume in the notice but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    def test_relative_temporary_paths_are_anchored_to_the_repository(self) -> None:
        """A relative TMPDIR is measured where the build commands run."""
        probed: list[Path] = []

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the anchored temporary path as full."""
            probed.append(path)
            free = 0 if path == REPO / "scratch" else TESTING_FREE_BYTES
            return _usage(free)

        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (Path("scratch"),)),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert REPO / "scratch" in probed, (
            f"expected the repository-anchored path to be probed but got {probed!r}"
        )
        assert notice is not None, "expected a skip notice for the operator"
        assert str(REPO / "scratch") in notice, (
            f"expected the anchored path in the notice but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    def test_a_missing_anchored_temporary_directory_measures_the_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A relative TMPDIR that is missing at the repository falls back."""
        fallback = tmp_path / "fallback"
        fallback.mkdir()

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the platform fallback as full."""
            return _usage(0 if path == fallback else TESTING_FREE_BYTES)

        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (fallback,))
        monkeypatch.setattr(probe_mod.tempfile, "gettempdir", lambda: str(fallback))
        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(
                    100, (Path("scratch"),), Path("scratch")
                ),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert notice is not None, "expected a skip notice for the operator"
        assert str(fallback) in notice, (
            f"expected the fallback volume in the notice but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    def test_a_trailing_space_build_temp_dir_avoids_an_unrelated_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A usable 'scratch ' does not fall back because 'scratch' is missing."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "scratch ").mkdir()
        conventional = tmp_path / "conventional"
        conventional.mkdir()

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report the unrelated conventional directory as full."""
            return _usage(0 if path == conventional else TESTING_FREE_BYTES)

        probed: list[Path] = []

        def probe(path: Path) -> probe_mod.TempDirProbe:
            """Judge only the space-preserving path as writable."""
            probed.append(path)
            outcome = "usable" if path == repo / "scratch " else "unusable"
            return probe_mod.TempDirProbe(outcome)

        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (conventional,))
        prepared = FakePreparation(root=repo, facts=GIT_FACTS)
        patches = (
            mock.patch.object(
                pipeline_mod,
                "probe_conventional_temp_dirs",
                mock.Mock(return_value=probe_mod.TempDirSelection((conventional,))),
            ),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                repo,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(
                    100, (Path("scratch "),), Path("scratch ")
                ),
                filesystem=FakeFilesystem(usage=disk_usage, probe=probe),
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        assert probed == [repo / "scratch "], (
            f"expected the untrimmed path to be probed but got {probed!r}"
        )
        assert "collect_facts" in prepared.calls, (
            "expected preparation to continue past the probe but got "
            f"{prepared.calls!r}"
        )

    def test_a_full_first_candidate_does_not_hide_the_low_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The build skips a full /tmp, so the low /var/tmp must be measured."""
        full = tmp_path / "tmp"
        fallback = tmp_path / "var-tmp"
        full.mkdir()
        fallback.mkdir()

        def probe(path: Path) -> probe_mod.TempDirProbe:
            """Report the first conventional directory as full."""
            return probe_mod.TempDirProbe("full" if path == full else "usable")

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the writable fallback as low."""
            return _usage(0 if path == fallback else TESTING_FREE_BYTES)

        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (full, fallback))
        monkeypatch.setattr(probe_mod, "probe_temp_dir", probe)
        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert notice is not None, "expected a skip notice for the operator"
        assert str(fallback) in notice, (
            f"expected the writable fallback in the notice but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    def test_a_low_full_candidate_is_measured_beside_a_healthy_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A gate writing to the full /tmp still sees its low volume."""
        low_full = tmp_path / "tmp"
        healthy = tmp_path / "var-tmp"
        low_full.mkdir()
        healthy.mkdir()

        def probe(path: Path) -> probe_mod.TempDirProbe:
            """Report the first conventional directory as full."""
            return probe_mod.TempDirProbe("full" if path == low_full else "usable")

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the full candidate as low."""
            return _usage(0 if path == low_full else TESTING_FREE_BYTES)

        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (low_full, healthy))
        monkeypatch.setattr(probe_mod, "probe_temp_dir", probe)
        patches = (mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),)
        with _enter_patchers(patches):
            prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        assert notice is not None, "expected a skip notice for the operator"
        assert str(low_full) in notice, (
            f"expected the full candidate in the notice but got {notice!r}"
        )
        assert "collect_facts" not in prepared.calls, (
            "a short-circuit must stop before Git facts are collected, got "
            f"{prepared.calls!r}"
        )

    @pytest.mark.parametrize(
        "cleanup",
        [
            pytest.param(PermissionError("unlink denied"), id="permission-error"),
            pytest.param(FileNotFoundError("probe removed"), id="missing-probe"),
        ],
    )
    def test_a_cleanup_failure_measures_the_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
        cleanup: OSError,
    ) -> None:
        """Tempfile rejects TMPDIR after failed cleanup, so fallback is low."""
        fallback = tmp_path / "fallback"
        fallback.mkdir()

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Report only the fallback as low."""
            return _usage(0 if path == fallback else TESTING_FREE_BYTES)

        select = mock.Mock(return_value=probe_mod.TempDirSelection((fallback,)))
        prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
        patches = (
            mock.patch.object(pipeline_mod, "probe_conventional_temp_dirs", select),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (), Path("scratch")),
                filesystem=FakeFilesystem(
                    usage=disk_usage,
                    probe=lambda _path: probe_mod.TempDirProbe(
                        "unusable", None, cleanup
                    ),
                ),
            )

        match preparation:
            case state_mod.PreparationStop(notice=notice):
                pass
            case _:
                pytest.fail(f"expected a quiet stop but got {preparation!r}")
        select.assert_called_once()
        assert "collect_facts" not in prepared.calls, (
            f"expected the probe to stop preparation but got {prepared.calls!r}"
        )
        assert notice is not None, "expected a skip notice for the operator"
        assert str(fallback) in notice, (
            f"expected the fallback volume in the notice but got {notice!r}"
        )
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == pipeline_mod.__name__
        ]
        assert any(str(cleanup) in message for message in messages), (
            f"expected the cleanup error in a warning but got {messages!r}"
        )

    def test_a_missing_claude_scratch_dir_does_not_probe_a_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Only TMPDIR decides whether the build needs a fallback."""
        healthy = tmp_path / "healthy"
        missing = tmp_path / "missing-claude"
        conventional = tmp_path / "conventional"
        healthy.mkdir()
        conventional.mkdir()

        def disk_usage(path: Path) -> types.SimpleNamespace:
            """Fail the missing Claude directory and keep the build healthy."""
            if path == missing:
                raise FileNotFoundError(path)
            return _usage(TESTING_FREE_BYTES)

        select = mock.Mock()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (conventional,))
        prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
        patches = (
            mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),
            mock.patch.object(pipeline_mod, "probe_conventional_temp_dirs", select),
        )
        with _enter_patchers(patches):
            preparation = pipeline_mod.prepare_run_stop_checks(
                REPO,
                "origin/main",
                always_fetch=False,
                config=Config(),
                preparation=prepared,
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                free_space=policy_mod.FreeSpacePolicy(100, (missing, healthy), healthy),
            )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        select.assert_not_called()
        assert "collect_facts" in prepared.calls, (
            "expected preparation to continue past the probe but got "
            f"{prepared.calls!r}"
        )

    def test_preparation_reports_a_build_temp_probe_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
    ) -> None:
        """A probe cleanup failure is visible even when preparation continues."""
        cleanup = PermissionError("unlink denied")
        prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
        prepared = FakePreparation(root=REPO, facts=GIT_FACTS)
        preparation = pipeline_mod.prepare_run_stop_checks(
            REPO,
            "origin/main",
            always_fetch=False,
            config=Config(),
            preparation=prepared,
            repository_operations_for=repository_factory(
                FakeRepositoryOperations(changed=())
            ),
            free_space=policy_mod.FreeSpacePolicy(100, (), Path("scratch")),
            filesystem=FakeFilesystem(
                probe=lambda _path: probe_mod.TempDirProbe("unusable", None, cleanup)
            ),
        )

        match preparation:
            case state_mod.PreparationReady():
                pass
            case _:
                pytest.fail(f"expected preparation to proceed but got {preparation!r}")
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == pipeline_mod.__name__
        ]
        assert any(str(cleanup) in message for message in messages), (
            f"expected the cleanup error in a warning but got {messages!r}"
        )
        assert "collect_facts" in prepared.calls, (
            "expected preparation to continue past the probe but got "
            f"{prepared.calls!r}"
        )

    def test_run_stop_checks_prints_the_notice_and_allows_the_stop(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The orchestrator writes the skip notice to stderr and exits zero."""
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            min_free_mb=100,
            temp_dirs=(Path("/small/tmp"),),
        )
        with mock.patch.object(probe_mod.shutil, "disk_usage", return_value=_usage(0)):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                warn=no_warnings,
            )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )

    def test_a_low_space_stop_records_its_fixed_reason(self, tmp_path: Path) -> None:
        """The durable record names why the stop was allowed.

        Without a reason, an allowed stop with every gate ``not_reached`` reads
        exactly like a run outside a repository, so the operator cannot tell
        why the quality gates never ran.
        """
        log = _make_log(_settings(tmp_path))
        options = state_mod.StopCheckOptions(
            always_fetch=False,
            max_out=12000,
            min_free_mb=100,
            temp_dirs=(Path("/small/tmp"),),
        )
        with mock.patch.object(probe_mod.shutil, "disk_usage", return_value=_usage(0)):
            rc = pipeline_mod.run_stop_checks(
                REPO,
                "origin/main",
                options,
                _unused_upstream_source,
                branch_gate_ports_for=lambda _repo: gate_ports(),
                preparation_for=preparation_factory(FakePreparation(root=REPO)),
                repository_facts_source=UnusedRepositoryFacts(),
                repository_operations_for=repository_factory(
                    FakeRepositoryOperations(changed=())
                ),
                warn=no_warnings,
                invocation=InvocationLog(recorder=log),
            )
        log.finish()

        assert rc == 0
        finish = finish_record(tmp_path / "state")
        gates = typ.cast("list[dict[str, object]]", finish["gates"])
        recorded = {
            entry["gate"]: (entry["outcome"], entry.get("reason")) for entry in gates
        }
        # The quality gate is the one the low-space probe kept from running, so
        # it carries the fixed reason. Without it, an allowed stop with every
        # other gate ``not_reached`` reads like a run outside a repository.
        assert recorded["quality_checks"] == (
            "skip",
            "free space below the configured floor",
        ), f"the low-space stop must name its reason, got {recorded!r}"
        assert recorded["uncommitted_changes"] == ("not_reached", None)
        # The skip belongs to the quality gate, so its telemetry keeps the
        # quality event family rather than the branch-state one. Telemetry is
        # written as progress records, so the sink is what shows the family.
        telemetry = [
            record["event"]
            for record in decision_records(tmp_path / "state")
            if record["record_type"] == "progress" and "event" in record
        ]
        assert "quality_gate_skip" in telemetry, (
            f"the low-space skip must report quality telemetry, got {telemetry!r}"
        )
        assert "branch_state_gate_skip" not in telemetry, (
            f"a quality skip must not use branch-state telemetry, got {telemetry!r}"
        )

    def test_quiet_stop_writes_no_notice(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-repository stop keeps stderr as quiet as stdout."""
        options = state_mod.StopCheckOptions(always_fetch=False, max_out=12000)
        rc = pipeline_mod.run_stop_checks(
            Path("/not-a-repo"),
            "origin/main",
            options,
            _unused_upstream_source,
            branch_gate_ports_for=lambda _repo: gate_ports(),
            preparation_for=preparation_factory(
                FakePreparation(
                    root=None,
                    root_error=HookError("repo_root", "not a git repository"),
                )
            ),
            repository_facts_source=UnusedRepositoryFacts(),
            repository_operations_for=repository_factory(
                FakeRepositoryOperations(changed=())
            ),
            warn=no_warnings,
        )

        captured = capsys.readouterr()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert captured.out == "", "expected no stdout on a quiet stop"
        assert captured.err == "", "expected no notice on a quiet stop"
