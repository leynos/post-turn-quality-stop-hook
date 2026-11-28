"""Exercise the free-space policy used by the stop hook."""

from __future__ import annotations

import errno
import types
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import disk_space as disk_mod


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

        assert disk_mod.resolve_temp_dirs(environ) == (
            Path("/claude/tmp"),
            Path("/configured/scratch"),
        )

    def test_significant_spaces_in_a_directory_are_preserved(self) -> None:
        """A trailing space is legal in a path and must not be stripped."""
        environ = {"TMPDIR": "/mnt/build-tmp "}

        assert disk_mod.resolve_temp_dirs(environ) == (Path("/mnt/build-tmp "),)

    def test_equal_directories_are_reported_once(self) -> None:
        """A launch that points both variables at one directory returns it once."""
        environ = {
            "CLAUDE_CODE_TMPDIR": "/same/tmp",
            "TMPDIR": "/same/tmp",
        }

        assert disk_mod.resolve_temp_dirs(environ) == (Path("/same/tmp"),)

    def test_tmpdir_is_used_when_claude_code_value_is_blank(self) -> None:
        """A whitespace-only Claude Code value falls through to TMPDIR."""
        environ = {"CLAUDE_CODE_TMPDIR": "   ", "TMPDIR": "/configured/runtime"}

        assert disk_mod.resolve_temp_dirs(environ) == (Path("/configured/runtime"),)

    def test_empty_mapping_returns_no_named_directories(self) -> None:
        """An isolated empty mapping yields no candidates and reads no process."""
        assert disk_mod.resolve_temp_dirs({}) == ()

    def test_absent_mapping_reads_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Omitting the mapping reads ``os.environ``."""
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/from/process")
        monkeypatch.delenv("TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (Path("/from/process"),)

    def test_an_absolute_value_with_trailing_space_is_returned_as_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The query does not strip a value before returning it."""
        actual = tmp_path / "scratch "
        monkeypatch.setenv("TMPDIR", str(actual))
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (actual,)


class TestProbeTempDir:
    """Tests for the explicit write probe probe_temp_dir()."""

    def test_a_usable_directory_is_reported(self, tmp_path: Path) -> None:
        """A writable directory yields a usable probe with no error."""
        probe = disk_mod.probe_temp_dir(tmp_path)

        assert probe.outcome == "usable", f"expected usable but got {probe!r}"
        assert probe.error is None, f"expected no error but got {probe.error!r}"

    def test_a_probe_that_cannot_write_data_counts_as_full(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Creating an empty file is not proof; the probe must write data."""
        created: list[Path] = []
        real_mkstemp = disk_mod.tempfile.mkstemp

        def mkstemp(**_kwargs: object) -> tuple[int, str]:
            """Create a real probe file so cleanup can be observed."""
            descriptor, name = real_mkstemp(dir=tmp_path)
            created.append(Path(name))
            return descriptor, name

        def failing_write(_descriptor: int, _data: bytes) -> int:
            """Fail the data write the way a full filesystem does."""
            message = "No space left on device"
            raise OSError(errno.ENOSPC, message)

        monkeypatch.setattr(disk_mod.tempfile, "mkstemp", mkstemp)
        monkeypatch.setattr(disk_mod.os, "write", failing_write)

        probe = disk_mod.probe_temp_dir(tmp_path)

        assert probe.outcome == "full", f"expected full but got {probe!r}"
        assert probe.error is not None, "expected the probe error to be reported"
        assert created, "expected the probe to create a file"
        assert not created[0].exists(), "expected the probe file to be removed"


class TestSelectConventionalTempDir:
    """Tests for the explicit fallback selection."""

    def test_an_unusable_directory_is_skipped_for_a_usable_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The build skips an inaccessible /tmp and uses the next candidate."""
        inaccessible = tmp_path / "tmp"
        usable = tmp_path / "var-tmp"
        inaccessible.mkdir()
        usable.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (inaccessible, usable))
        monkeypatch.setattr(
            disk_mod,
            "probe_temp_dir",
            lambda path: disk_mod.TempDirProbe(
                "unusable" if path == inaccessible else "usable"
            ),
        )

        assert disk_mod.select_conventional_temp_dir() == usable

    def test_a_full_directory_is_still_selected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A full conventional directory is relevant even if the build skips it."""
        full = tmp_path / "tmp"
        full.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (full,))
        monkeypatch.setattr(
            disk_mod,
            "probe_temp_dir",
            lambda _path: disk_mod.TempDirProbe("full"),
        )

        assert disk_mod.select_conventional_temp_dir() == full

    def test_a_full_later_candidate_is_found_after_an_inaccessible_first(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An inaccessible /tmp does not hide a full /var/tmp."""
        inaccessible = tmp_path / "tmp"
        full = tmp_path / "var-tmp"
        inaccessible.mkdir()
        full.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (inaccessible, full))
        monkeypatch.setattr(
            disk_mod,
            "probe_temp_dir",
            lambda path: disk_mod.TempDirProbe("full" if path == full else "unusable"),
        )

        assert disk_mod.select_conventional_temp_dir() == full

    def test_no_existing_candidate_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No conventional directory at all yields no fallback."""
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (tmp_path / "missing",))

        assert disk_mod.select_conventional_temp_dir() is None

    def test_every_candidate_inaccessible_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When every candidate exists but is inaccessible, there is no fallback."""
        first = tmp_path / "tmp"
        second = tmp_path / "var-tmp"
        first.mkdir()
        second.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (first, second))
        monkeypatch.setattr(
            disk_mod,
            "probe_temp_dir",
            lambda _path: disk_mod.TempDirProbe("unusable"),
        )

        assert disk_mod.select_conventional_temp_dir() is None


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
    assert disk_mod.min_free_bytes(megabytes) == expected


# ---------------------------------------------------------------------------
# check_free_space
# ---------------------------------------------------------------------------


class TestCheckFreeSpace:
    """Tests for check_free_space()."""

    def test_paths_above_the_threshold_report_no_low_space(self) -> None:
        """Ample volumes produce neither low-space findings nor errors."""
        usage = mock.Mock(return_value=_usage(2000))
        with mock.patch.object(disk_mod.shutil, "disk_usage", usage):
            result = disk_mod.check_free_space(
                [Path("/repo"), Path("/scratch")], minimum_bytes=1000
            )

        assert result == disk_mod.SpaceCheck(), (
            f"expected a clear space check but got {result!r}"
        )
        assert [call.args for call in usage.call_args_list] == [
            (Path("/repo"),),
            (Path("/scratch"),),
        ], f"expected both paths probed in order but got {usage.call_args_list!r}"

    def test_free_space_equal_to_the_threshold_is_not_low(self) -> None:
        """The threshold is a strict lower bound, not an inclusive one."""
        with mock.patch.object(
            disk_mod.shutil, "disk_usage", return_value=_usage(1000)
        ):
            result = disk_mod.check_free_space([Path("/repo")], minimum_bytes=1000)

        assert result.low == (), f"expected no low space but got {result.low!r}"

    def test_free_space_below_the_threshold_is_low(self) -> None:
        """One byte below the threshold is reported with its measurement."""
        with mock.patch.object(disk_mod.shutil, "disk_usage", return_value=_usage(999)):
            result = disk_mod.check_free_space([Path("/repo")], minimum_bytes=1000)

        assert result.low == (disk_mod.LowSpace(path=Path("/repo"), free_bytes=999),), (
            f"expected the volume to be low but got {result.low!r}"
        )

    def test_duplicate_paths_are_probed_once(self) -> None:
        """A repeated path does not produce a second probe or finding."""
        usage = mock.Mock(return_value=_usage(10))
        with mock.patch.object(disk_mod.shutil, "disk_usage", usage):
            result = disk_mod.check_free_space(
                [Path("/repo"), Path("/repo"), Path("/repo")], minimum_bytes=1000
            )

        assert usage.call_count == 1, (
            f"expected one probe for the repeated path but got {usage.call_count}"
        )
        assert result.low == (disk_mod.LowSpace(path=Path("/repo"), free_bytes=10),), (
            f"expected one low-space finding but got {result.low!r}"
        )

    def test_probe_errors_are_returned_separately(self) -> None:
        """A failed probe is reported with its path and never raised."""
        error = OSError("No such file or directory")
        with mock.patch.object(
            disk_mod.shutil, "disk_usage", side_effect=[error, _usage(10)]
        ):
            result = disk_mod.check_free_space(
                [Path("/missing"), Path("/scratch")], minimum_bytes=100
            )

        assert result.errors == (
            disk_mod.ProbeError(path=Path("/missing"), error=error),
        ), f"expected the probe error to be returned but got {result.errors!r}"
        expected = (disk_mod.LowSpace(path=Path("/scratch"), free_bytes=10),)
        assert result.low == expected, (
            f"expected the remaining path to be measured but got {result.low!r}"
        )

    def test_low_space_findings_keep_probe_order(self) -> None:
        """Every low volume is reported in the order it was probed."""
        with mock.patch.object(
            disk_mod.shutil,
            "disk_usage",
            side_effect=[_usage(1), _usage(2)],
        ):
            result = disk_mod.check_free_space(
                [Path("/first"), Path("/second")], minimum_bytes=10
            )

        assert result.low == (
            disk_mod.LowSpace(path=Path("/first"), free_bytes=1),
            disk_mod.LowSpace(path=Path("/second"), free_bytes=2),
        ), f"expected both volumes in probe order but got {result.low!r}"


# ---------------------------------------------------------------------------
# shows_disk_exhaustion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "No space left on device",
        "write failed: no space left on device",
        "OSError: [Errno 28] No space left on device",
        "error: ENOSPC",
        "ERROR ENOSPC",
        "error code ENOSPC",
        "npm ERR! code ENOSPC",
        "failed with enospc while writing",
        "OSError: [Errno 28] ENOSPC",
        "write error (ENOSPC)",
        "write failed: ENOSPC: /workspace/unused/cache",
        "write /repo/expected/output: No space left on device",
        '{"error": "No space left on device"}',
        "OSError: [Errno 28] No space left on device: '/repo/inotify/cache'",
        "OSError: [Errno 28] No space left on device: '/repo/inotify/limit/cache'",
        "OSError: [Errno 28] No space left on device: '/repo/watch-limit/cache'",
        (
            "warning: System limit for number of file watchers reached; using polling\n"
            "compiler: error writing /repo/target: No space left on device"
        ),
        ("npm ERR! code ENOSPC\nnpm ERR! path /repo/inotify_add_watch/cache"),
        "rustc: os error 28",
        "OS error 28",
        "ENOSPC",
        (
            "Traceback (most recent call last):\n"
            '  File "x.py", line 3, in <module>\n'
            "    write_file()\n"
            "OSError: [Errno 28] No space left on device"
        ),
    ],
)
def test_shows_disk_exhaustion_recognizes_known_messages(text: str) -> None:
    """Each documented disk-exhaustion spelling is recognized."""
    assert disk_mod.shows_disk_exhaustion(text), (
        f"expected {text!r} to report disk exhaustion"
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "compilation failed",
        "not enough disk space",
        "MYENOSPC",
        "ENOSPCX",
        "os error 280",
        "test_enospc_matches_errors failed",
        "F821 Undefined name `ENOSPC`",
        "error: Undefined name ENOSPC",
        "use of undeclared identifier ENOSPC",
        "ENOSPC is not defined",
        'error: Module "errors" has no attribute "ENOSPC"',
        "The ENOSPC constant is never used",
        'assert message == "No space left on device"',
        "assert 'os error 28' in output",
        "Expected: No space left on device",
        '>       check("No space left on device", missing)',
        "    raise RuntimeError(ENOSPC)",
        "    ENOSPC",
        "Error: ENOSPC: System limit for number of file watchers reached",
        "inotify_add_watch: No space left on device",
        "lint: unknown rule code ENOSPC",
        ("inotify_add_watch failed\nNo space left on device"),
        (
            "npm ERR! code ENOSPC\n"
            "npm ERR! System limit for number of file watchers reached"
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "x.py", line 3, in <module>\n'
            "    raise RuntimeError(ENOSPC)\n"
            "NameError: name 'ENOSPC' is not defined"
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "x.py", line 3, in <module>\n'
            '    check("No space left on device", missing)\n'
            "NameError: name 'missing' is not defined"
        ),
    ],
)
def test_shows_disk_exhaustion_ignores_other_failures(text: str) -> None:
    """Ordinary diagnostics, quotations, and near-misses never short-circuit."""
    assert not disk_mod.shows_disk_exhaustion(text), (
        f"expected {text!r} not to report disk exhaustion"
    )


def test_a_long_line_with_evidence_is_scanned_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long line with write evidence costs one report-shape scan."""
    line = '{"error":null},' * 2000 + " write failed: ENOSPC"
    counter = mock.Mock(wraps=disk_mod._ENOSPC_REPORT)
    monkeypatch.setattr(disk_mod, "_ENOSPC_REPORT", counter)

    assert disk_mod.shows_disk_exhaustion(line)
    assert counter.search.call_count == 1, (
        f"expected exactly one report scan but got {counter.search.call_count}"
    )


def test_many_blank_lines_are_scanned_linearly() -> None:
    """A blank-heavy stream is judged line by line without quadratic scans."""
    blank = "\n" * 20000

    assert not disk_mod.shows_disk_exhaustion(blank)


# ---------------------------------------------------------------------------
# format_bytes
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
    assert disk_mod.format_bytes(size) == expected
