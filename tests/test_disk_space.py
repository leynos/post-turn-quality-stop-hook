"""Exercise the free-space policy used by the stop hook."""

from __future__ import annotations

import errno
import os
import types
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import disk_probe as probe_mod
from post_turn_quality_stop_hook import disk_space as policy_mod
from post_turn_quality_stop_hook import formatting as formatting_mod


def unavailable_temp_dir() -> str:
    """Fail platform temporary-directory selection the way CPython does."""
    message = "No usable temporary directory found"
    raise FileNotFoundError(message)


def _usage(free: int) -> types.SimpleNamespace:
    """Build the part of ``shutil.disk_usage``'s result the policy reads."""
    return types.SimpleNamespace(total=free, used=0, free=free)


# ---------------------------------------------------------------------------
# resolve_temp_dir
# ---------------------------------------------------------------------------


class TestResolveTempDirs:
    """Tests for the pure environment query resolve_temp_dirs()."""

    def test_both_named_directories_are_returned_in_probe_order(self) -> None:
        """Both variables are returned, Claude Code's first."""
        environ = {
            "CLAUDE_CODE_TMPDIR": "/claude/tmp",
            "TMPDIR": "/configured/scratch",
        }

        assert probe_mod.resolve_temp_dirs(environ) == (
            Path("/claude/tmp"),
            Path("/configured/scratch"),
        ), (
            "expected both named directories but got "
            f"{probe_mod.resolve_temp_dirs(environ)!r}"
        )

    def test_significant_spaces_in_a_directory_are_preserved(self) -> None:
        """A trailing space is legal in a path and must not be stripped."""
        environ = {"TMPDIR": "/mnt/build-tmp "}

        assert probe_mod.resolve_temp_dirs(environ) == (Path("/mnt/build-tmp "),), (
            "expected the trailing space to survive"
        )

    def test_equal_directories_are_reported_once(self) -> None:
        """A launch that points both variables at one directory returns it once."""
        environ = {
            "CLAUDE_CODE_TMPDIR": "/same/tmp",
            "TMPDIR": "/same/tmp",
        }

        assert probe_mod.resolve_temp_dirs(environ) == (Path("/same/tmp"),), (
            "expected one deduplicated directory"
        )

    def test_tmpdir_is_used_when_claude_code_value_is_blank(self) -> None:
        """A whitespace-only Claude Code value falls through to TMPDIR."""
        environ = {"CLAUDE_CODE_TMPDIR": "   ", "TMPDIR": "/configured/runtime"}

        assert probe_mod.resolve_temp_dirs(environ) == (Path("/configured/runtime"),), (
            "expected TMPDIR when the Claude value is blank"
        )

    def test_empty_mapping_returns_no_named_directories(self) -> None:
        """An isolated empty mapping yields no candidates and reads no process."""
        assert probe_mod.resolve_temp_dirs({}) == (), (
            "expected no named directories for an isolated mapping"
        )

    def test_absent_mapping_reads_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Omitting the mapping reads ``os.environ``."""
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/from/process")
        monkeypatch.delenv("TMPDIR", raising=False)

        assert probe_mod.resolve_temp_dirs() == (Path("/from/process"),), (
            "expected the process environment value"
        )

    def test_an_absolute_value_with_trailing_space_is_returned_as_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The query does not strip a value before returning it."""
        actual = tmp_path / "scratch "
        monkeypatch.setenv("TMPDIR", str(actual))
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert probe_mod.resolve_temp_dirs() == (actual,), (
            "expected the value to be returned byte for byte"
        )


class TestProbeTempDir:
    """Tests for the explicit write probe probe_temp_dir()."""

    def test_a_usable_directory_is_reported(self, tmp_path: Path) -> None:
        """A writable directory yields a usable probe with no error."""
        probe = probe_mod.probe_temp_dir(tmp_path)

        assert probe.outcome == "usable", f"expected usable but got {probe!r}"
        assert probe.error is None, f"expected no error but got {probe.error!r}"

    def test_a_probe_that_cannot_write_data_counts_as_full(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Creating an empty file is not proof; the probe must write data."""
        created: list[Path] = []
        real_mkstemp = probe_mod.tempfile.mkstemp

        def mkstemp(**_kwargs: object) -> tuple[int, str]:
            """Create a real probe file so cleanup can be observed."""
            descriptor, name = real_mkstemp(dir=tmp_path)
            created.append(Path(name))
            return descriptor, name

        def failing_write(_descriptor: int, _data: bytes) -> int:
            """Fail the data write the way a full filesystem does."""
            message = "No space left on device"
            raise OSError(errno.ENOSPC, message)

        monkeypatch.setattr(probe_mod.tempfile, "mkstemp", mkstemp)
        monkeypatch.setattr(probe_mod.os, "write", failing_write)

        probe = probe_mod.probe_temp_dir(tmp_path)

        assert probe.outcome == "full", f"expected full but got {probe!r}"
        assert probe.error is not None, "expected the probe error to be reported"
        assert created, "expected the probe to create a file"
        assert not created[0].exists(), "expected the probe file to be removed"


class TestProbeCleanup:
    """Cleanup failures are reported without masking an established outcome."""

    @staticmethod
    def _patch_mkstemp(
        monkeypatch: pytest.MonkeyPatch,
        directory: Path,
        descriptors: list[int],
    ) -> None:
        """Create real probe files and record their descriptors for cleanup."""
        real_mkstemp = probe_mod.tempfile.mkstemp

        def mkstemp(**_kwargs: object) -> tuple[int, str]:
            """Create a real probe file and remember its descriptor."""
            descriptor, name = real_mkstemp(dir=directory)
            descriptors.append(descriptor)
            return descriptor, name

        monkeypatch.setattr(probe_mod.tempfile, "mkstemp", mkstemp)

    def test_a_close_failure_is_reported(self, tmp_path: Path) -> None:
        """The unlink still runs and the close error is returned."""
        probe_path = tmp_path / "probe"
        descriptor = os.open(probe_path, os.O_CREAT | os.O_WRONLY)
        real_close = os.close
        error = PermissionError("close denied")
        try:
            with mock.patch.object(probe_mod.os, "close", side_effect=error):
                returned = probe_mod._close_and_remove(descriptor, str(probe_path))
        finally:
            # The injected failure leaves the descriptor open, so release the
            # real one without going through the patched module attribute.
            real_close(descriptor)

        assert returned is error, f"expected the close error but got {returned!r}"
        assert not probe_path.exists(), "expected the probe file to be removed"

    def test_a_missing_probe_file_is_a_cleanup_failure(self, tmp_path: Path) -> None:
        """Tempfile rejects a candidate whose probe file disappeared."""
        probe_path = tmp_path / "probe"
        descriptor = os.open(probe_path, os.O_CREAT | os.O_WRONLY)

        returned = probe_mod._close_and_remove(descriptor, str(probe_path) + ".gone")

        assert isinstance(returned, FileNotFoundError), (
            f"expected the missing file to be a cleanup failure but got {returned!r}"
        )

    def test_another_unlink_failure_is_reported(self, tmp_path: Path) -> None:
        """A removal the filesystem refuses is a cleanup failure."""
        probe_path = tmp_path / "probe"
        descriptor = os.open(probe_path, os.O_CREAT | os.O_WRONLY)
        unlink_error = PermissionError("unlink denied")

        with mock.patch.object(probe_mod.Path, "unlink", side_effect=unlink_error):
            returned = probe_mod._close_and_remove(descriptor, str(probe_path))
        probe_path.unlink()

        assert returned is unlink_error, (
            f"expected the unlink error but got {returned!r}"
        )

    def test_cleanup_error_marks_a_usable_probe_unusable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A cleanup failure is unknown, never a usable or low volume."""
        cleanup = PermissionError("unlink denied")
        descriptors: list[int] = []
        self._patch_mkstemp(monkeypatch, tmp_path, descriptors)
        monkeypatch.setattr(
            probe_mod, "_close_and_remove", lambda _descriptor, _name: cleanup
        )

        try:
            probe = probe_mod.probe_temp_dir(tmp_path)
        finally:
            # The replaced cleanup never closes what the probe created.
            for descriptor in descriptors:
                os.close(descriptor)

        assert probe.outcome == "unusable", f"expected unusable but got {probe!r}"
        assert probe.error is None, f"expected no write error but got {probe.error!r}"
        assert probe.cleanup_error is cleanup, (
            f"expected the cleanup error but got {probe.cleanup_error!r}"
        )
        assert probe.selectable is False, (
            "expected tempfile to reject a directory with failed cleanup"
        )
        assert probe.write_succeeded is True, (
            "expected the successful write to remain observable"
        )

    def test_cleanup_error_does_not_mask_a_full_probe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An established ENOSPC outcome is preserved over a cleanup failure."""
        cleanup = PermissionError("unlink denied")
        descriptors: list[int] = []
        self._patch_mkstemp(monkeypatch, tmp_path, descriptors)
        monkeypatch.setattr(
            probe_mod, "_close_and_remove", lambda _descriptor, _name: cleanup
        )

        write_error = OSError(errno.ENOSPC, "No space left on device")

        def failing_write(_descriptor: int, _data: bytes) -> int:
            """Fail the data write the way a full filesystem does."""
            raise write_error

        monkeypatch.setattr(probe_mod.os, "write", failing_write)

        try:
            probe = probe_mod.probe_temp_dir(tmp_path)
        finally:
            # The replaced cleanup never closes what the probe created.
            for descriptor in descriptors:
                os.close(descriptor)

        assert probe.outcome == "full", f"expected full but got {probe!r}"
        assert probe.error is write_error, (
            f"expected the write error to be preserved but got {probe.error!r}"
        )
        assert probe.cleanup_error is cleanup, (
            f"expected the cleanup error beside the full outcome but got "
            f"{probe.cleanup_error!r}"
        )


class TestSelectConventionalTempDirs:
    """Tests for the conventional volumes a build or gate can use."""

    def test_an_unusable_directory_is_skipped_for_a_usable_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The build skips an inaccessible /tmp and uses the next candidate."""
        inaccessible = tmp_path / "tmp"
        usable = tmp_path / "var-tmp"
        inaccessible.mkdir()
        usable.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (inaccessible, usable))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe(
                "unusable" if path == inaccessible else "usable"
            ),
        )

        assert probe_mod.probe_conventional_temp_dirs(environ={}).paths == (usable,), (
            "expected the usable candidate to be the only volume"
        )

    def test_a_full_candidate_is_skipped_for_a_writable_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """The build skips a full /tmp and uses the writable /var/tmp."""
        full = tmp_path / "tmp"
        writable = tmp_path / "var-tmp"
        full.mkdir()
        writable.mkdir()
        write_error = OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (full, writable))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe(
                "full" if path == full else "usable",
                write_error if path == full else None,
            ),
        )

        selected = probe_mod.probe_conventional_temp_dirs(environ={})

        assert selected.paths == (full, writable), (
            f"expected the full and writable volumes but got {selected!r}"
        )
        assert [error.error for error in selected.errors] == [write_error], (
            f"expected the full candidate's error but got {selected.errors!r}"
        )

    @pytest.mark.parametrize(
        "cleanup",
        [
            pytest.param(PermissionError("unlink denied"), id="permission-error"),
            pytest.param(FileNotFoundError("probe removed"), id="missing-probe"),
        ],
    )
    def test_a_cleanup_failure_is_measured_without_ending_the_search(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        cleanup: OSError,
    ) -> None:
        """Tempfile rejects a failed cleanup, but its volume is still measured."""
        rejected = tmp_path / "tmp"
        selected_dir = tmp_path / "var-tmp"
        rejected.mkdir()
        selected_dir.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (rejected, selected_dir))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe(
                "unusable" if path == rejected else "usable",
                None,
                cleanup if path == rejected else None,
            ),
        )

        selected = probe_mod.probe_conventional_temp_dirs(environ={})

        assert selected.paths == (rejected, selected_dir), (
            f"expected the rejected and selected volumes but got {selected!r}"
        )
        assert [error.error for error in selected.errors] == [cleanup], (
            f"expected the cleanup error but got {selected.errors!r}"
        )

    def test_a_full_candidate_with_a_cleanup_error_is_reported(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A full candidate's cleanup failure is logged, not discarded."""
        candidate = tmp_path / "tmp"
        candidate.mkdir()
        write_error = OSError(errno.ENOSPC, "No space left on device")
        cleanup = PermissionError("unlink denied")
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (candidate,))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda _path: probe_mod.TempDirProbe("full", write_error, cleanup),
        )

        selected = probe_mod.probe_conventional_temp_dirs(environ={})

        assert selected.paths == (candidate,), (
            f"expected the full candidate to be returned but got {selected!r}"
        )
        assert [error.error for error in selected.errors] == [
            write_error,
            cleanup,
        ], f"expected both probe errors but got {selected.errors!r}"

    def test_a_full_directory_is_still_selected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A full conventional directory is relevant even if the build skips it."""
        full = tmp_path / "tmp"
        full.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (full,))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda _path: probe_mod.TempDirProbe("full"),
        )

        assert probe_mod.probe_conventional_temp_dirs(environ={}).paths == (full,), (
            "expected the full candidate to be selected"
        )

    def test_a_full_later_candidate_is_found_after_an_inaccessible_first(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An inaccessible /tmp does not hide a full /var/tmp."""
        inaccessible = tmp_path / "tmp"
        full = tmp_path / "var-tmp"
        inaccessible.mkdir()
        full.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (inaccessible, full))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe("full" if path == full else "unusable"),
        )

        assert probe_mod.probe_conventional_temp_dirs(environ={}).paths == (full,), (
            "expected the later full candidate to be selected"
        )

    def test_temp_is_used_before_platform_directories(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """TEMP is the build's first fallback, as tempfile treats it."""
        temp = tmp_path / "temp"
        platform = tmp_path / "platform"
        temp.mkdir()
        platform.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (platform,))

        assert probe_mod.probe_conventional_temp_dirs(
            environ={"TEMP": str(temp)}
        ).paths == (temp,), "expected TEMP to be selected before platform directories"

    def test_tmp_is_used_when_temp_is_inaccessible(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """TMP follows TEMP when TEMP cannot be used."""
        temp = tmp_path / "temp"
        tmp = tmp_path / "tmp-env"
        platform = tmp_path / "platform"
        temp.mkdir()
        tmp.mkdir()
        platform.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (platform,))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe(
                "unusable" if path == temp else "usable"
            ),
        )

        assert probe_mod.probe_conventional_temp_dirs(
            environ={"TEMP": str(temp), "TMP": str(tmp)}
        ).paths == (tmp,), "expected TMP to be selected after an inaccessible TEMP"

    def test_a_tilde_temp_value_is_not_expanded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Tempfile treats a tilde literally; the selector must too."""
        repo = tmp_path / "repo"
        (repo / "~" / "scratch").mkdir(parents=True)
        platform = tmp_path / "platform"
        platform.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (platform,))

        assert probe_mod.probe_conventional_temp_dirs(
            base=repo, environ={"TEMP": "~/scratch"}
        ).paths == (repo / "~/scratch",), "expected a literal tilde component"

    def test_a_relative_temp_value_is_anchored_to_the_build_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A relative TEMP resolves where the build runs, not the launcher."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "scratch").mkdir()
        platform = tmp_path / "platform"
        platform.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (platform,))

        assert probe_mod.probe_conventional_temp_dirs(
            base=repo, environ={"TEMP": "scratch"}
        ).paths == (repo / "scratch",), (
            "expected the relative TEMP to resolve against the build directory"
        )

    def test_probe_errors_are_reported_for_unusable_candidates(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A candidate that cannot be probed names the failure in a warning."""
        unusable = tmp_path / "unusable"
        usable = tmp_path / "usable"
        unusable.mkdir()
        usable.mkdir()
        write_error = PermissionError("write denied")
        cleanup_error = PermissionError("unlink denied")
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (unusable, usable))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda path: probe_mod.TempDirProbe(
                "unusable" if path == unusable else "usable",
                write_error if path == unusable else None,
                cleanup_error if path == unusable else None,
            ),
        )

        selected = probe_mod.probe_conventional_temp_dirs(environ={})

        assert selected.paths == (usable,), (
            f"expected the usable candidate but got {selected!r}"
        )
        assert [error.path for error in selected.errors] == [unusable, unusable], (
            "expected both errors on the unusable candidate but got "
            f"{selected.errors!r}"
        )
        assert [error.error for error in selected.errors] == [
            write_error,
            cleanup_error,
        ], f"expected both recorded errors but got {selected.errors!r}"

    def test_no_existing_candidate_returns_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No conventional directory at all yields no fallback."""
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (tmp_path / "missing",))

        assert probe_mod.probe_conventional_temp_dirs(environ={}).paths == (), (
            "expected no fallback candidate"
        )

    def test_every_candidate_inaccessible_returns_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When every candidate exists but is inaccessible, there is no fallback."""
        first = tmp_path / "tmp"
        second = tmp_path / "var-tmp"
        first.mkdir()
        second.mkdir()
        monkeypatch.setattr(probe_mod, "_STANDARD_TEMP_DIRS", (first, second))
        monkeypatch.setattr(
            probe_mod,
            "probe_temp_dir",
            lambda _path: probe_mod.TempDirProbe("unusable"),
        )

        assert probe_mod.probe_conventional_temp_dirs(environ={}).paths == (), (
            "expected no fallback when every candidate is inaccessible"
        )


# ---------------------------------------------------------------------------
# min_free_bytes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("megabytes", "expected"),
    [
        (0, 0),
        (1, 1024 * 1024),
        (100, 100 * 1024 * 1024),
    ],
)
def test_min_free_bytes_converts_mebibytes(megabytes: int, expected: int) -> None:
    """The configured threshold is a mebibyte count converted to bytes."""
    assert policy_mod.min_free_bytes(megabytes) == expected, (
        f"expected {expected} bytes for {megabytes} MiB"
    )


# ---------------------------------------------------------------------------
# check_free_space
# ---------------------------------------------------------------------------


class TestCheckFreeSpace:
    """Tests for check_free_space()."""

    def test_paths_above_the_threshold_report_no_low_space(self) -> None:
        """Ample volumes produce neither low-space findings nor errors."""
        usage = mock.Mock(return_value=_usage(2000))
        with mock.patch.object(probe_mod.shutil, "disk_usage", usage):
            result = probe_mod.check_free_space(
                [Path("/repo"), Path("/scratch")],
                minimum_bytes=1000,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert result == probe_mod.SpaceCheck(), (
            f"expected a clear space check but got {result!r}"
        )
        assert [call.args for call in usage.call_args_list] == [
            (Path("/repo"),),
            (Path("/scratch"),),
        ], f"expected both paths probed in order but got {usage.call_args_list!r}"

    def test_free_space_equal_to_the_threshold_is_not_low(self) -> None:
        """The threshold is a strict lower bound, not an inclusive one."""
        with mock.patch.object(
            probe_mod.shutil, "disk_usage", return_value=_usage(1000)
        ):
            result = probe_mod.check_free_space(
                [Path("/repo")],
                minimum_bytes=1000,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert result.low == (), f"expected no low space but got {result.low!r}"

    def test_free_space_below_the_threshold_is_low(self) -> None:
        """One byte below the threshold is reported with its measurement."""
        with mock.patch.object(
            probe_mod.shutil, "disk_usage", return_value=_usage(999)
        ):
            result = probe_mod.check_free_space(
                [Path("/repo")],
                minimum_bytes=1000,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert result.low == (
            policy_mod.LowSpace(path=Path("/repo"), free_bytes=999),
        ), f"expected the volume to be low but got {result.low!r}"

    def test_duplicate_paths_are_probed_once(self) -> None:
        """A repeated path does not produce a second probe or finding."""
        usage = mock.Mock(return_value=_usage(10))
        with mock.patch.object(probe_mod.shutil, "disk_usage", usage):
            result = probe_mod.check_free_space(
                [Path("/repo"), Path("/repo"), Path("/repo")],
                minimum_bytes=1000,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert usage.call_count == 1, (
            f"expected one probe for the repeated path but got {usage.call_count}"
        )
        assert result.low == (
            policy_mod.LowSpace(path=Path("/repo"), free_bytes=10),
        ), f"expected one low-space finding but got {result.low!r}"

    def test_probe_errors_are_returned_separately(self) -> None:
        """A failed probe is reported with its path and never raised."""
        error = OSError("No such file or directory")
        with mock.patch.object(
            probe_mod.shutil, "disk_usage", side_effect=[error, _usage(10)]
        ):
            result = probe_mod.check_free_space(
                [Path("/missing"), Path("/scratch")],
                minimum_bytes=100,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert result.errors == (
            probe_mod.ProbeError(path=Path("/missing"), error=error),
        ), f"expected the probe error to be returned but got {result.errors!r}"
        expected = (policy_mod.LowSpace(path=Path("/scratch"), free_bytes=10),)
        assert result.low == expected, (
            f"expected the remaining path to be measured but got {result.low!r}"
        )

    def test_low_space_findings_keep_probe_order(self) -> None:
        """Every low volume is reported in the order it was probed."""
        with mock.patch.object(
            probe_mod.shutil,
            "disk_usage",
            side_effect=[_usage(1), _usage(2)],
        ):
            result = probe_mod.check_free_space(
                [Path("/first"), Path("/second")],
                minimum_bytes=10,
                filesystem=probe_mod.SystemTempFilesystem(),
            )

        assert result.low == (
            policy_mod.LowSpace(path=Path("/first"), free_bytes=1),
            policy_mod.LowSpace(path=Path("/second"), free_bytes=2),
        ), f"expected both volumes in probe order but got {result.low!r}"


# ---------------------------------------------------------------------------
# shows_disk_exhaustion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (1, "1 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (1024**2, "1.0 MiB"),
        (1024**3, "1.0 GiB"),
        (1024**4, "1.0 TiB"),
        (1024**5, "1024.0 TiB"),
    ],
)
def test_format_bytes_uses_binary_units(size: int, expected: str) -> None:
    """Byte counts are readable without losing the binary scale."""
    assert formatting_mod.format_bytes(size) == expected, (
        f"expected {expected!r} for {size} bytes"
    )
