"""Build execution and output capture.

Runs build targets and captures, sanitises, and truncates their output. The
target-selection policy and the result types live in `quality_policy`; this
module is the adapter that turns subprocess results into those types.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook.exhaustion import (
    streams_report_exhaustion,
    strip_ansi,
)
from post_turn_quality_stop_hook.process import run
from post_turn_quality_stop_hook.quality_policy import (
    BuildTargetRequest,
    CommandResult,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.driver import BuildDriver


def truncate(text: str, max_chars: int) -> str:
    """Truncate text to a maximum length.

    Parameters
    ----------
    text
        Text to truncate.
    max_chars
        Maximum number of characters to keep.

    Returns
    -------
    str
        Truncated text with a placeholder if needed.

    """
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "\n... (output truncated) ...\n"
    if max_chars <= len(marker):
        return text[:max_chars]
    remaining = max_chars - len(marker)
    head = remaining // 2
    tail = remaining - head
    return text[:head] + marker + text[-tail:]


def run_build_targets(
    repo: Path,
    request: BuildTargetRequest,
    max_out: int,
) -> CommandResult:
    """Run build targets and capture output.

    Parameters
    ----------
    repo
        Repository root path.
    request
        Grouped build-target request.
    max_out
        Maximum number of output characters to capture.

    Returns
    -------
    CommandResult
        Immutable record of execution metadata and captured, sanitized output.

    """
    if not request.targets:
        return CommandResult(
            kind=request.kind,
            cmd="",
            exit_code=0,
            stdout="",
            stderr="",
        )

    cmd = build_command(request.driver, request.targets)
    try:
        p = run(cmd, repo)
    except FileNotFoundError as exc:
        return CommandResult(
            kind=request.kind,
            cmd=" ".join(cmd),
            exit_code=127,
            stdout="",
            stderr=f"{request.driver.executable} not found on PATH: {exc}",
        )
    exit_code = int(p.returncode)
    return CommandResult(
        kind=request.kind,
        cmd=" ".join(cmd),
        exit_code=exit_code,
        stdout=truncate(strip_ansi(p.stdout), max_out),
        stderr=truncate(strip_ansi(p.stderr), max_out),
        disk_exhausted=exit_code != 0 and streams_report_exhaustion(p.stdout, p.stderr),
    )


def build_command(driver: BuildDriver, targets: list[str]) -> list[str]:
    """Return the command used to build targets with a driver."""
    if driver.name == "netsuke":
        return [driver.executable, "build", *targets]
    return [driver.executable, "--no-print-directory", *targets]
