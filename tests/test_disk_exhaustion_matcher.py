"""Exercise the textual disk-exhaustion matcher."""

from __future__ import annotations

from unittest import mock

import pytest
from mutmut_support import MUTMUT_INSTRUMENTED

from post_turn_quality_stop_hook import exhaustion as disk_mod


@pytest.mark.parametrize(
    "text",
    [
        "No space left on device",
        "write failed: no space left on device",
        "OSError: [Errno 28] No space left on device",
        "error: ENOSPC",
        "ERROR ENOSPC",
        "error code ENOSPC",
        "recovered after No space left on device; error writing /repo/cache: ENOSPC",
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
        "OSError: [Errno 28] No space left on device: '/repo/max_user_watches/cache'",
        (
            "compiler: error writing /repo/output: No space left on device; "
            "worker recovered from an earlier startup error"
        ),
        "compiler: error writing /repo/output; code: ENOSPC",
        (
            "warning: watch limit reached; using polling; "
            "compiler: error writing /repo/output: No space left on device"
        ),
        (
            "warning: watch limit reached; using polling; "
            "compiler: error writing /repo/output; code: ENOSPC"
        ),
        (
            "watch limit reached: No space left on device; "
            "error writing /repo/cache: ENOSPC"
        ),
        (
            "warning: System limit for number of file watchers reached; using polling\n"
            "compiler: error writing /repo/target: No space left on device"
        ),
        "warning: watch limit reached\nerror writing /repo/cache: ENOSPC",
        "INFO fs.inotify.max_user_watches=524288\nNo space left on device",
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
        "prerequisite: recovered from No space left on device",
        (
            "recovered from No space left on device; write completed; "
            "lint: error ENOSPC is not defined"
        ),
        'assert message == "System limit for number of file watchers reached"',
        "compiler: write failed; ENOSPC is not defined",
        (
            "inotify_add_watch failed: No space left on device; "
            "writing diagnostics to stderr"
        ),
        "inotify_add_watch failed: ENOSPC; writing diagnostics to stderr",
        "inotify_add_watch failed while creating a watch; error: ENOSPC",
        ("inotify_add_watch failed while creating a watch: No space left on device"),
        ("inotify_add_watch failed\nNo space left on device"),
        (
            "npm ERR! code ENOSPC\n"
            "npm ERR! System limit for number of file watchers reached"
        ),
        (
            '    message = "No space left on device"\n'
            ">       assert message\n"
            "E       AssertionError"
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


def test_a_watch_failure_after_a_recovery_clause_is_evidence() -> None:
    """A later watch-failure clause is not hidden by recovery wording."""
    text = "worker: recovered from startup error; inotify_add_watch failed"

    assert disk_mod.shows_watch_limit(text) is True, (
        f"expected the later watch failure to count in {text!r}"
    )
    assert disk_mod.shows_disk_exhaustion(text) is False, (
        f"expected the recovery line not to report disk exhaustion in {text!r}"
    )


def test_a_watch_failure_before_a_recovery_clause_is_evidence() -> None:
    """An earlier watch-failure clause survives later recovery wording."""
    text = "worker: inotify_add_watch failed; recovered from an earlier startup error"

    assert disk_mod.shows_watch_limit(text) is True, (
        f"expected the earlier watch failure to count in {text!r}"
    )
    assert disk_mod.shows_disk_exhaustion(text) is False, (
        f"expected the recovery line not to report disk exhaustion in {text!r}"
    )


def test_a_recovered_watch_condition_is_not_evidence() -> None:
    """A watch phrase inside the recovered condition stays handled."""
    text = "worker: recovered from inotify_add_watch failed"

    assert disk_mod.shows_watch_limit(text) is False, (
        f"expected the recovered condition not to be evidence in {text!r}"
    )


def test_a_long_line_with_evidence_uses_a_bounded_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long line with write evidence does not rescan the report shape."""
    line = '{"error":null},' * 2000 + " write failed: ENOSPC"
    counter = mock.Mock(wraps=disk_mod._ENOSPC_REPORT)
    monkeypatch.setattr(disk_mod, "_ENOSPC_REPORT", counter)

    assert disk_mod.shows_disk_exhaustion(line)
    assert counter.search.call_count <= 1, (
        f"expected at most one report scan but got {counter.search.call_count}"
    )


@pytest.mark.skipif(
    MUTMUT_INSTRUMENTED,
    reason="mutmut's per-call trampoline makes 20,000 lines far too slow",
)
def test_many_blank_lines_do_not_report_exhaustion() -> None:
    """A blank-heavy stream contains no exhaustion evidence."""
    blank = "\n" * 20000

    assert not disk_mod.shows_disk_exhaustion(blank)


# ---------------------------------------------------------------------------
# format_bytes
# ---------------------------------------------------------------------------
