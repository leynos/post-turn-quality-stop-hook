"""Subprocess execution with bounded timeout and process-group cleanup.

Commands such as ``git fetch`` can spawn transports that outlive the direct
child, so a timed-out command must be stopped as a process group. This module
owns that supervision, keeping the signalling side effects in one place.
"""

from __future__ import annotations

import contextlib
import functools
import os
import shutil
import signal
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import time
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _live_home() -> Path | None:
    """Return the process's home directory for a caller that supplied no snapshot.

    Only :func:`run` uses this, and only when its caller passed neither an
    environment nor a home. Failing to resolve it must not stop a command: the
    child then runs with the ``PATH`` it was given.
    """
    try:
        return Path.home()
    except OSError, RuntimeError:
        return None


def resolve_environment(
    environ: cabc.Mapping[str, str] | None, home: Path | None
) -> tuple[cabc.Mapping[str, str], Path | None]:
    """Resolve the environment and home one launch should use.

    A direct caller supplies no snapshot, so there is no child environment to
    disagree with: keeping the live home preserves the tool directories that
    caller relied on before composition existed. A supplied snapshot is
    different, and :func:`_home_for` deliberately names no home for it rather
    than offering directories beneath a home its ``HOME`` does not name.

    Parameters
    ----------
    environ
        The caller's environment snapshot, or ``None`` for the live process.
    home
        A home the caller resolved explicitly, if any.

    Returns
    -------
    tuple[cabc.Mapping[str, str], Path | None]
        The environment the child receives and the home its tool directories
        are resolved under.

    """
    resolved_environ = os.environ if environ is None else environ
    resolved_home = home
    is_direct_call = environ is None and not resolved_environ.get("HOME")
    if resolved_home is None and is_direct_call:
        resolved_home = _live_home()
    return resolved_environ, resolved_home


def _home_for(environ: cabc.Mapping[str, str], home: Path | None) -> Path | None:
    """Return the home directory the child's environment describes, or ``None``.

    ``Path.home()`` reads the live process environment, which can name a home
    the supplied snapshot does not describe. A child given the snapshot's
    ``HOME`` could then be offered tool directories beneath a different home
    and select an executable its own environment never named. The home
    therefore comes from the environment the child receives, or from a home
    the caller resolved explicitly; when neither names one, no tool
    directories are added rather than a live lookup being made.
    """
    if home is not None:
        return home
    configured = environ.get("HOME")
    return Path(configured) if configured else None


#: User-scoped tool directories, relative to the child's home, that the hook
#: adds to ``PATH``. They are listed in the order the stable ``PATH`` should
#: carry them; the builder below inserts each at the front, so the last entry
#: here ends up first. That preserves the historical ordering.
_TOOL_DIR_PARTS = (
    (".local", "bin"),
    (".bun", "bin"),
    (".cargo", "bin"),
    (".lody", "bin"),
    ("go", "bin"),
)


@functools.cache
def _cached_enriched_path(original: str, home: str) -> str:
    """Return the memoized answer for one absolute home."""
    return _compute_enriched_path(original, Path(home))


def _compute_enriched_path(original: str, home_path: Path) -> str:
    """Return ``original`` with the home's existing tool directories prepended."""
    entries = original.split(os.pathsep)
    for parts in _TOOL_DIR_PARTS:
        candidate = home_path.joinpath(*parts)
        text = str(candidate)
        if candidate.is_dir() and text not in entries:
            entries.insert(0, text)
    return os.pathsep.join(entries)


def _enriched_path(original: str, home: str) -> str:
    """Return ``original`` with the home's existing tool directories prepended.

    Enrichment makes several filesystem probes for every subprocess the hook
    starts, and those directories do not change while one invocation runs.
    An absolute home is therefore cached on the exact inputs it depends on:
    the raw ``PATH`` and the home the child's environment names. A relative
    home is resolved against the working directory, so it is probed afresh
    rather than sharing an answer with a different directory.

    Parameters
    ----------
    original
        The child's ``PATH`` as supplied. An unset ``PATH`` arrives as the
        empty string, preserving the historical trailing empty entry.
    home
        Home directory to resolve the tool directories under.

    Returns
    -------
    str
        The enriched ``PATH``.

    """
    home_path = Path(home)
    if home_path.is_absolute():
        return _cached_enriched_path(original, home)
    return _compute_enriched_path(original, home_path)


def _subprocess_env(
    unset: typ.Iterable[str] = (),
    *,
    environ: cabc.Mapping[str, str],
    home: Path | None = None,
) -> dict[str, str]:
    """Return a sanitized environment for subprocess execution.

    The hook may run under a restricted PATH (for example, when launched
    as a Claude Code hook).  Prepend standard user-local tool directories
    so that ``make`` and ``netsuke`` can find ``ruff``, ``ty``,
    ``markdownlint-cli2``, and similar quality tools. The directories are
    resolved under the home the child's own environment names, so a snapshot
    and the ``PATH`` it produces describe the same home. A snapshot that names
    no home adds none: this function never reads the live process environment.
    The enrichment itself is cached on the raw ``PATH`` and home, because the
    probe runs for every subprocess and those directories cannot change during
    one invocation.

    Remove ``FORCE_COLOR`` and ``CLICOLOR_FORCE`` and set ``NO_COLOR`` to
    ``"1"`` to request plain output; a tool may ignore the request, so
    ``run_build_targets`` also strips escape sequences before capture. ANSI
    escapes would otherwise corrupt commands that print paths.

    Parameters
    ----------
    unset
        Names to remove from the supplied environment. A caller whose
        command must not inherit a process-global override (for example, a
        ``GIT_INDEX_FILE`` naming another repository's index) drops it here
        rather than mutating ``os.environ``.
    environ
        Environment to start from. It is required, so the environment a child
        receives is always the one its caller chose. :func:`run` resolves the
        process environment for a direct caller that supplies no snapshot.
    home
        Home directory to add tool directories beneath. ``None`` uses the
        ``HOME`` the supplied environment names, and adds nothing when it
        names none.

    Returns
    -------
    dict[str, str]
        Environment mapping with an extended ``PATH`` and colour output
        disabled.

    """
    env = dict(environ)
    for name in unset:
        env.pop(name, None)
    resolved_home = _home_for(environ, home)
    if resolved_home is not None:
        env["PATH"] = _enriched_path(env.get("PATH", ""), str(resolved_home))
    # Colour codes corrupt captured output, and tools that print paths can
    # turn a coloured path into part of a filesystem path.
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
    env["NO_COLOR"] = "1"
    return env


def subprocess_env(
    unset: typ.Iterable[str] = (),
    *,
    environ: cabc.Mapping[str, str],
    home: Path | None = None,
) -> dict[str, str]:
    """Return the sanitized environment a child command receives.

    This is the public boundary for adapters outside this module, such as the
    bounded capture runner. It delegates to the private builder so the memoized
    PATH helper remains an implementation detail and an adapter cannot depend
    on its cache.

    Parameters
    ----------
    unset
        Names to remove from the supplied environment.
    environ
        Environment to start from.
    home
        Home directory to add tool directories beneath. ``None`` uses the
        ``HOME`` the supplied environment names.

    Returns
    -------
    dict[str, str]
        A fresh environment mapping for one child.

    """
    return _subprocess_env(unset, environ=environ, home=home)


def command_launched(result: subprocess.CompletedProcess[str]) -> bool:
    """Return whether ``result`` describes a command that actually started.

    ``run`` answers a launch failure with a synthetic result whose status is
    ``1``. Every caller that records whether a command ran needs the same
    answer, so the rule lives here once: a result that is not a
    :class:`LaunchedProcess` came from somewhere else and is taken at its word,
    while a synthetic one reports its ``launched`` flag.
    """
    match result:
        case LaunchedProcess(launched=launched):
            return launched
        case _:
            return True


def _which_in(
    executable: str, path: str, environ: cabc.Mapping[str, str]
) -> str | None:
    """Return the executable's path, honouring the supplied ``PATHEXT``.

    ``shutil.which`` reads the live ``PATHEXT`` on Windows even when a search
    path is supplied, so a snapshot that describes a different one could reject
    an executable it names. Windows is therefore walked here with the snapshot's
    own suffixes; other platforms have no such variable and use ``which``.

    A name that already contains a directory is not searched for: it names one
    entry, and joining it into every ``PATH`` element would describe
    directories the caller never named. On Windows an entry is a candidate
    only when its own suffix is one ``PATHEXT`` permits, because the loader
    would not run it otherwise.
    """
    if sys.platform != "win32":
        return shutil.which(executable, path=path)
    suffixes = [
        suffix.lower()
        for suffix in environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        if suffix
    ]
    if _has_directory(executable):
        return _qualified_candidate(executable, suffixes)
    names = _candidate_names(executable, suffixes)
    return _search_path(names, [Path(d or ".") for d in path.split(os.pathsep)])


def _has_directory(name: str) -> bool:
    """Whether ``name`` already names a directory component."""
    return os.sep in name or (os.altsep is not None and os.altsep in name)


def _candidate_names(executable: str, suffixes: list[str]) -> list[str]:
    """Return the file names the search may match, in order.

    The name as written is tried only when the suffix it carries is one
    ``PATHEXT`` permits. A suffixless name is not tried at all while suffixes
    are configured, because the Windows loader would not run such a file: an
    extensionless script beside a valid ``make.exe`` must not win the search.
    """
    names: list[str] = []
    if Path(executable).suffix.lower() in suffixes:
        names.append(executable)
    names.extend(executable + suffix for suffix in suffixes)
    return names


def _search_path(names: list[str], directories: list[Path]) -> str | None:
    """Return the first executable match for ``names`` in ``directories``."""
    for directory in directories:
        for name in names:
            full = directory / name
            if full.is_file() and os.access(full, os.X_OK):
                return str(full.absolute())
    return None


def _qualified_candidate(executable: str, suffixes: list[str]) -> str | None:
    """Return the one entry a directory-qualified name designates, if runnable."""
    candidate = Path(executable)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        suffix = candidate.suffix.lower()
        return str(candidate.absolute()) if not suffix or suffix in suffixes else None
    if candidate.suffix:
        return None
    return _search_path(
        [candidate.name + suffix for suffix in suffixes], [candidate.parent or Path()]
    )


def is_executable_available(
    executable: str,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> bool:
    """Return whether an executable can be invoked from an environment.

    The enriched ``PATH`` a child command would receive decides availability,
    so the answer matches the command a caller will start. A composed run
    supplies the environment snapshot it read, which keeps a probe and the
    launch that follows it on the same view even if the process environment
    changes between them. ``None`` resolves this process's environment, which
    keeps a direct caller working without a composition step.

    The environment builder adds no tool directories and returns no ``PATH``
    when the environment names no home; the standard search path is then used,
    as :func:`shutil.which` does by default, rather than the lookup failing
    with a missing key. A direct caller that supplies no environment keeps the
    live home, exactly as :func:`run` does for the same caller, so a probe and
    the launch it authorises search the same directories.
    """
    return resolve_executable(executable, environ=environ, home=home) is not None


def resolve_executable(
    executable: str,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> str | None:
    """Return the absolute path a launch should use for ``executable``.

    ``subprocess.run`` resolves a bare name against the *parent's* ``PATH`` on
    Windows even when a different environment is supplied, so a probe and a
    launch could disagree about which tool runs. Resolving here, with the same
    environment the child receives, gives both the one absolute path. A name
    that already contains a directory is returned unchanged.
    """
    # Match what :func:`run` will do for the same caller, including the live
    # home a direct caller keeps. The probe must not reject an executable the
    # launch that follows it can start, or a direct selection would skip the
    # quality checks that command would have run.
    resolved, available_home = resolve_environment(environ, home)
    path = _subprocess_env(environ=resolved, home=available_home).get(
        "PATH", os.defpath
    )
    found = _which_in(executable, path, resolved)
    if found is None:
        return None
    # ``which`` returns a relative answer when ``PATH`` names a relative
    # directory. The launch runs in another working directory, so make the
    # answer absolute here, against the directory the lookup used.
    return str(Path(found).absolute())


#: Seconds a timed-out command is given to exit after ``SIGTERM`` before the
#: whole process group is killed. Git writes ref locks while fetching, so an
#: immediate ``SIGKILL`` can leave a lock behind that blocks later fetches.
_TERMINATION_GRACE_SECONDS = 2.0

#: Process-group signalling is POSIX-only. Windows has neither ``os.getpgid``
#: nor ``os.killpg``, so the direct child is signalled there instead.
_SUPPORTS_PROCESS_GROUPS = hasattr(os, "getpgid") and hasattr(os, "killpg")

#: Decoding for captured output. Git can write bytes that are not valid UTF-8
#: to standard error, for example when a transport fails mid-write. Decoding
#: with replacement keeps a diagnostic available instead of letting a
#: ``UnicodeDecodeError`` abort the hook path that was meant to report it.
_OUTPUT_ENCODING = "utf-8"


def _process_group_id(proc: subprocess.Popen[str]) -> int | None:
    """Return the process group to signal, or ``None`` if it has gone."""
    if not _SUPPORTS_PROCESS_GROUPS:
        return None
    try:
        return os.getpgid(proc.pid)
    except ProcessLookupError, PermissionError:
        return None


def _signal_process(
    proc: subprocess.Popen[str], pgid: int | None, sig: signal.Signals
) -> None:
    """Signal a process group, falling back to the direct child.

    ``subprocess.run`` only signals the direct child. A ``git fetch`` over SSH
    leaves the SSH transport running in the same process group, so the whole
    group is signalled first. The fallback covers a group that vanished before
    it could be signalled, and a child that already exited is ignored.
    """
    if pgid is not None:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError, PermissionError:
            pass
        else:
            return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        proc.send_signal(sig)


def _wait_for_exit(proc: subprocess.Popen[str], timeout: float) -> bool:
    """Wait for a process to exit, returning whether it did so in time."""
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def _close_streams(proc: subprocess.Popen[str]) -> None:
    """Close captured pipes once the child has exited.

    A child that survived both termination signals may still have a reader
    thread blocked on its pipe. Closing the buffered stream then waits for that
    thread's lock without a timeout, which would hang the hook instead of
    reporting the timeout. Leaving a live child's streams to process teardown
    is bounded: the hook exits immediately after reporting the timeout.
    """
    if proc.poll() is None:
        return
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def _process_group_alive(pgid: int | None) -> bool:
    """Return whether any process in a group still exists.

    Signal ``0`` performs the permission and existence checks without sending
    anything. A group outlives its leader while any member remains, which is
    exactly the case a timed-out transport leaves behind.
    """
    if pgid is None:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_group_exit(pgid: int | None, timeout: float) -> bool:
    """Wait for every process in a group to exit, returning whether it did."""
    deadline = time.monotonic() + timeout
    while _process_group_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        # The leader may already be reaped, so poll the group rather than the
        # child. The interval is short enough to observe a fast SIGKILL.
        time.sleep(_TERMINATION_GRACE_SECONDS / 40)
    return True


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Stop a timed-out command and any transport it started.

    ``SIGTERM`` comes first so Git can remove lock files and close transports
    cleanly. Only a command that ignores the grace period is killed outright.
    The direct child exiting is not enough: a descendant that ignores
    ``SIGTERM``, such as a transport or credential helper, would otherwise
    survive, so cleanup continues until the whole group is empty. Every wait is
    bounded, so a wedged process cannot stall the hook.
    """
    pgid = _process_group_id(proc)
    _signal_process(proc, pgid, signal.SIGTERM)
    child_exited = _wait_for_exit(proc, _TERMINATION_GRACE_SECONDS)
    if child_exited and _wait_for_group_exit(pgid, 0):
        return
    sigkill = getattr(signal, "SIGKILL", None)
    if sigkill is None:
        # Windows defines no SIGKILL; ``kill`` is the strongest stop available.
        proc.kill()
    else:
        # The group identifier stays valid while any member remains, so this
        # still reaches descendants after the leader has been reaped.
        _signal_process(proc, pgid, sigkill)
    if not child_exited:
        child_exited = _wait_for_exit(proc, _TERMINATION_GRACE_SECONDS)
    if child_exited and _wait_for_group_exit(pgid, 0):
        return
    if _wait_for_group_exit(pgid, _TERMINATION_GRACE_SECONDS):
        return
    _close_streams(proc)


# Not mutated: without ``start_new_session`` the timeout path signals the
# caller's own process group, which under mutation testing is the CI runner.
def _run_with_timeout(  # ruff:ignore[too-many-parameters]  # command, directory, deadline, unset names, environment and home are distinct inputs.
    cmd: list[str],
    cwd: Path,
    timeout: float,
    unset: typ.Iterable[str] = (),
    *,
    environ: cabc.Mapping[str, str],
    home: Path | None = None,
) -> subprocess.CompletedProcess[str]:  # pragma: no mutate block
    """Run a command in its own process group so a timeout kills transports."""
    proc = subprocess.Popen(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: command and args are controlled (no shell, no user-supplied command strings).
        cmd,
        cwd=str(cwd),
        text=True,
        encoding=_OUTPUT_ENCODING,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subprocess_env(unset, environ=environ, home=home),
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"command timed out after {timeout} seconds",
        )
    return subprocess.CompletedProcess(
        args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr
    )


class LaunchedProcess(subprocess.CompletedProcess[str]):
    """A completed process that records whether the command actually ran.

    ``process.run`` answers a launch failure with a synthetic status so every
    caller can keep its ordinary error handling. A caller that reads status
    ``1`` as a command's own answer would then mistake "Git never started" for
    "Git ran and said no". This class keeps the two apart: ``launched`` is
    ``False`` only for the synthetic result, so a status alone is never
    ambiguous.
    """

    #: Whether the command was started. The synthetic results set it ``False``.
    launched: bool

    #: Whether the captured output reported disk exhaustion. A plain result
    #: from this module has no output classification, so it stays ``False``.
    disk_exhausted: bool

    def __init__(  # ruff:ignore[too-many-parameters]  # mirrors the stdlib result it extends.
        self,
        args: list[str],
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        *,
        launched: bool = True,
        disk_exhausted: bool = False,
    ) -> None:
        """Store the process result and whether the command actually started."""
        super().__init__(args, returncode, stdout, stderr)
        self.launched = launched
        self.disk_exhausted = disk_exhausted


def _launch_failure(cmd: list[str], exc: OSError) -> LaunchedProcess:
    """Return the synthetic result for a command that could not be started."""
    return LaunchedProcess(
        args=cmd, returncode=1, stdout="", stderr=str(exc), launched=False
    )


def invalid_cwd_result(
    cmd: list[str], cwd: Path, exc: OSError
) -> LaunchedProcess | None:
    """Return the synthetic result when ``exc`` names the working directory.

    A missing working directory and a path component that is not a directory
    are setup failures the hook reports like any other command that did not
    start. A missing *executable* also raises ``FileNotFoundError``, but its
    ``filename`` is the executable rather than ``cwd``; that failure belongs to
    the caller's error handling, so this helper returns ``None`` and the caller
    re-raises it.
    """
    if isinstance(exc, FileNotFoundError) and Path(exc.filename or "") != cwd:
        return None
    return _launch_failure(cmd, exc)


def run(  # ruff:ignore[too-many-parameters]  # command, directory, deadline, unset names, environment and home are distinct inputs.
    cmd: list[str],
    cwd: Path,
    *,
    timeout: float | None = None,
    unset: typ.Iterable[str] = (),
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command in the given working directory.

    Parameters
    ----------
    cmd
        Command and arguments to run.
    cwd
        Working directory for the subprocess.
    timeout
        Optional timeout in seconds. With a timeout the command runs in its
        own session, and a command that exceeds the deadline is signalled as a
        whole process group: ``SIGTERM`` first, then ``SIGKILL`` after a short
        grace period. This stops transports such as SSH rather than leaving
        them running. A timed-out command is reported as a failed process with
        return code ``124`` so callers can apply their normal error handling.
    unset
        Names removed from the inherited environment for this command only.
        A query that must read the repository it inspects drops an inherited
        ``GIT_INDEX_FILE`` here instead of changing the environment every
        other command runs with.
    environ
        Environment to start from. It is required for a composed run: the
        entry point supplies the snapshot it read, so every command's child
        sees the same view even if the process environment changes. ``None``
        resolves this process's environment once, at this boundary, which keeps
        a direct caller working without a composition step.
    home
        Home directory the child's tool directories are added beneath.
        ``None`` uses the ``HOME`` the resolved environment names. When no
        snapshot is supplied at all, a direct caller keeps the live home as a
        last resort, but a supplied snapshot never reaches for it: the child
        receives that snapshot, so tool directories beneath a home it does not
        describe could select an executable it cannot run.

    Returns
    -------
    subprocess.CompletedProcess[str]
        Completed process with captured output. A command that could not be
        started is reported as a :class:`LaunchedProcess` whose ``launched`` is
        ``False``, so a caller can tell a launch failure from a status the
        command itself returned.

    """
    # Resolve the process environment once, here rather than inside the
    # environment builder, so the home a child receives always comes from the
    # environment that child is given.
    resolved_environ, resolved_home = resolve_environment(environ, home)
    try:
        if timeout is not None:
            return _run_with_timeout(
                cmd,
                cwd,
                timeout,
                unset,
                environ=resolved_environ,
                home=resolved_home,
            )
        completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: command and args are controlled (no shell, no user-supplied command strings).
            cmd,
            cwd=str(cwd),
            text=True,
            encoding=_OUTPUT_ENCODING,
            errors="replace",
            capture_output=True,
            check=False,
            env=_subprocess_env(unset, environ=resolved_environ, home=resolved_home),
        )
        return LaunchedProcess(
            args=completed.args,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        invalid_cwd = invalid_cwd_result(cmd, cwd, exc)
        if invalid_cwd is None:
            raise
        return invalid_cwd
