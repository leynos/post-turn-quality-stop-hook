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
    """Tests for resolve_temp_dirs()."""

    def test_both_named_directories_are_returned_in_probe_order(self) -> None:
        """Both variables are measured, Claude Code's first."""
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
        """A launch that points both variables at one directory probes once."""
        environ = {
            "CLAUDE_CODE_TMPDIR": "/same/tmp",
            "TMPDIR": "/same/tmp",
        }

        assert disk_mod.resolve_temp_dirs(environ) == (Path("/same/tmp"),)

    def test_tmpdir_is_used_when_claude_code_value_is_blank(self) -> None:
        """A whitespace-only Claude Code value falls through to TMPDIR."""
        environ = {"CLAUDE_CODE_TMPDIR": "   ", "TMPDIR": "/configured/runtime"}

        assert disk_mod.resolve_temp_dirs(environ) == (Path("/configured/runtime"),)

    def test_empty_mapping_never_observes_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An injected mapping is the only source for an isolated call."""
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: "/platform")
        monkeypatch.setenv("TMPDIR", "/from/process")
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/from/process")

        assert disk_mod.resolve_temp_dirs({}) == ()

    @pytest.mark.parametrize("value", ["", "  "], ids=["empty", "blank"])
    def test_blank_overrides_use_the_platform_default_for_the_process(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
    ) -> None:
        """A process read with blank overrides falls back to the platform."""
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", ())
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", value)
        monkeypatch.setenv("TMPDIR", value)

        assert disk_mod.resolve_temp_dirs() == (tmp_path,)

    def test_unusable_platform_default_yields_no_candidates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A full disk can make gettempdir raise; the guard must survive."""

        def unavailable() -> str:
            """Fail the way CPython does when no candidate is writable."""
            message = "No usable temporary directory found"
            raise FileNotFoundError(message)

        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", unavailable)
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", ())
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == ()

    def test_a_full_conventional_directory_is_measured_alongside_the_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A writable fallback does not hide a conventional directory that is full."""
        conventional = tmp_path / "tmp"
        fallback = tmp_path / "var-tmp"
        conventional.mkdir()
        fallback.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional, fallback))
        # tempfile chose the writable fallback because the conventional
        # directory is full; both must still be measured.
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(fallback))
        monkeypatch.setattr(disk_mod, "_probe_temp_dir", lambda _path: "full")
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (fallback, conventional)

    def test_an_inaccessible_conventional_directory_is_not_measured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A conventional directory skipped for permission is not a disk case."""
        conventional = tmp_path / "tmp"
        fallback = tmp_path / "var-tmp"
        conventional.mkdir()
        fallback.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional, fallback))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(fallback))
        monkeypatch.setattr(disk_mod, "_probe_temp_dir", lambda _path: "unusable")
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (fallback,)

    def test_an_unused_fallback_volume_is_not_probed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Only the selected directory and the conventional one are relevant."""
        conventional = tmp_path / "tmp"
        unused = tmp_path / "var-tmp"
        conventional.mkdir()
        unused.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional, unused))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(conventional))
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (conventional,)

    def test_an_unusable_conventional_directory_is_skipped_for_a_usable_one(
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
            "_probe_temp_dir",
            lambda path: "unusable" if path == inaccessible else "usable",
        )

        assert disk_mod.conventional_temp_dirs() == (usable,)

    def test_a_full_conventional_directory_is_still_selected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A full conventional directory is relevant even if the build skips it."""
        full = tmp_path / "tmp"
        full.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (full,))
        monkeypatch.setattr(disk_mod, "_probe_temp_dir", lambda _path: "full")

        assert disk_mod.conventional_temp_dirs() == (full,)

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

        assert disk_mod._probe_temp_dir(tmp_path) == "full"
        assert created, "expected the probe to create a file"
        assert not created[0].exists(), "expected the probe file to be removed"

    def test_an_unusable_conventional_directory_without_a_selection_is_excluded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A permission failure is not evidence that /tmp is relevant."""
        conventional = tmp_path / "tmp"
        conventional.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional,))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", unavailable_temp_dir)
        monkeypatch.setattr(disk_mod, "_probe_temp_dir", lambda _path: "unusable")
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == ()

    def test_a_usable_conventional_directory_without_a_selection_is_included(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A usable conventional directory is a sensible fallback."""
        conventional = tmp_path / "tmp"
        conventional.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional,))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", unavailable_temp_dir)
        monkeypatch.setattr(disk_mod, "_probe_temp_dir", lambda _path: "usable")
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (conventional,)

    def test_a_full_later_candidate_is_found_after_an_inaccessible_first(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An inaccessible /tmp does not hide a full /var/tmp."""
        inaccessible = tmp_path / "tmp"
        full = tmp_path / "var-tmp"
        inaccessible.mkdir()
        full.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (inaccessible, full))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", unavailable_temp_dir)
        monkeypatch.setattr(
            disk_mod,
            "_probe_temp_dir",
            lambda path: "full" if path == full else "unusable",
        )
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (full,)

    def test_an_unusable_tmpdir_still_measures_the_platform_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A missing TMPDIR lets tempfile fall back, so that volume is measured."""
        missing = tmp_path / "missing-tmp"
        fallback = tmp_path / "fallback"
        fallback.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (fallback,))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(fallback))
        monkeypatch.setenv("TMPDIR", str(missing))
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (missing, fallback)

    def test_an_absolute_tmpdir_with_trailing_space_is_probed_as_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Stripping the value must not judge a different directory."""
        actual = tmp_path / "scratch "
        actual.mkdir()
        conventional = tmp_path / "conventional"
        conventional.mkdir()
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", (conventional,))
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(conventional))
        monkeypatch.setenv("TMPDIR", str(actual))
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (actual,)

    def test_relative_tmpdir_does_not_add_a_process_relative_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative TMPDIR is anchored later, not resolved by tempfile."""
        monkeypatch.setenv("TMPDIR", "scratch")
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (Path("scratch"),)

    def test_absent_mapping_reads_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A process read includes the platform default and named variables."""
        monkeypatch.setattr(disk_mod.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(disk_mod, "_STANDARD_TEMP_DIRS", ())
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/from/process")
        monkeypatch.delenv("TMPDIR", raising=False)

        assert disk_mod.resolve_temp_dirs() == (
            Path("/from/process"),
            tmp_path,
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
