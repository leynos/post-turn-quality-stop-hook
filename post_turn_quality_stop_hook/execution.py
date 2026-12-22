"""Build execution and output capture.

Runs build targets and captures, sanitizes, and truncates their output. The
target-selection policy and the result types live in `quality_policy`; this
module is the adapter that turns subprocess results into those types.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook.capture import run as run_bounded
from post_turn_quality_stop_hook.exhaustion import strip_ansi
from post_turn_quality_stop_hook.process import (
    LaunchedProcess,
    command_launched,
    resolve_executable,
)
from post_turn_quality_stop_hook.quality_policy import (
    BuildTargetRequest,
    CommandResult,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    #: The bounded runner seam: a callable with ``run_bounded``'s shape.
    BoundedRunner = cabc.Callable[..., LaunchedProcess]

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


def run_build_targets(  # ruff:ignore[too-many-parameters]  # the request, its limit, the environment, its home and the runner are distinct inputs.
    repo: Path,
    request: BuildTargetRequest,
    max_out: int,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
    runner: BoundedRunner | None = None,
) -> CommandResult:
    """Run build targets and capture output.

    Parameters
    ----------
    repo
        Repository root path.
    request
        Target request: the driver, its category, and the one target it runs.
    max_out
        Maximum number of output characters to capture.
    environ
        Environment the build command runs with. A composed run supplies the
        snapshot it read, so the launch sees the same ``PATH`` the driver
        probe saw. ``None`` resolves this process's environment, which keeps a
        direct caller working.
    home
        Home directory the child's tool directories are added beneath.
        ``None`` uses the ``HOME`` the supplied environment names.
    runner
        Bounded process runner. ``None`` uses :func:`capture.run`; a test can
        supply a fake without patching this module.

    Returns
    -------
    CommandResult
        Immutable record of execution metadata and captured, sanitized output.

    """
    if not request.targets:
        # No executable was started, so this sentinel reports ``launched`` as
        # false as well: a group with no targets must not be claimed as run.
        return CommandResult(
            kind=request.kind,
            cmd="",
            exit_code=0,
            stdout="",
            stderr="",
            launched=False,
        )

    # Launch the absolute path the probe resolved, so a Windows child cannot
    # resolve a bare name against a different ``PATH`` than the one supplied.
    executable = resolve_executable(
        request.driver.executable, environ=environ, home=home
    )
    if executable is None:
        # The probe said this tool resolves; resolution now disagrees. The
        # command never ran, so it is reported as a launch failure rather than
        # falling back to a bare name Windows would resolve against the
        # parent's ``PATH``.
        return CommandResult(
            kind=request.kind,
            cmd="",
            exit_code=127,
            stdout="",
            stderr=f"{request.driver.executable} could not be started",
            launched=False,
            targets=tuple(request.targets),
        )
    cmd = build_command(
        dataclasses.replace(request.driver, executable=executable), request.targets
    )
    bounded = run_bounded if runner is None else runner
    try:
        p = bounded(cmd, repo, max_out, environ=environ, home=home)
    except OSError as exc:
        # Every launch failure is reported the same way, not only a missing
        # executable: an executable that loses its execute bit raises
        # ``PermissionError``, and one without a usable interpreter raises
        # ``ENOEXEC``. ``launched`` keeps all of these apart from a child that
        # started and exited with 127 itself, and only the unstarted group is
        # excluded from the targets a record reports as run.
        return CommandResult(
            kind=request.kind,
            cmd=" ".join(cmd),
            exit_code=127,
            stdout="",
            stderr=f"{request.driver.executable} could not be started: {exc}",
            launched=False,
            targets=tuple(request.targets),
        )
    exit_code = int(p.returncode)
    # Both bounded-runner results carry the full-stream classification: a
    # CapturedProcess from a started child, or a LaunchedProcess whose
    # synthetic result leaves the field false.
    disk_exhausted = exit_code != 0 and p.disk_exhausted
    return CommandResult(
        kind=request.kind,
        cmd=" ".join(cmd),
        exit_code=exit_code,
        # The window was bounded during capture, before sanitization. It is
        # already at or below the limit, so ``truncate`` has nothing left to
        # remove; keeping the call documents the budget and covers a runner
        # that returns more than it promised.
        stdout=truncate(strip_ansi(p.stdout), max_out),
        stderr=truncate(strip_ansi(p.stderr), max_out),
        disk_exhausted=disk_exhausted,
        # The invocation names the targets it ran, so a record can report the
        # ones that started instead of every target in the group.
        targets=tuple(request.targets),
        # ``run`` answers a launch failure with a synthetic result as well, so
        # the flag is carried through rather than assumed. Anything that is not
        # one of those results started.
        launched=command_launched(p),
    )


def build_command(driver: BuildDriver, targets: list[str]) -> list[str]:
    """Return the command used to build targets with a driver."""
    if driver.name == "netsuke":
        return [driver.executable, "build", *targets]
    return [driver.executable, "--no-print-directory", *targets]
