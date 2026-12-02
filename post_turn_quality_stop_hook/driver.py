"""Build-driver discovery and manifest parsing.

Discovers available build targets from Make and Netsuke manifests,
selects the appropriate build driver based on repository contents,
and parses build-tool output.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook.capture import run as run_bounded
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.execution import truncate
from post_turn_quality_stop_hook.exhaustion import (
    classified_error as hook_error,
)
from post_turn_quality_stop_hook.launch_status import LAUNCH_FAILURE_STATUS
from post_turn_quality_stop_hook.process import (
    command_launched,
    is_executable_available,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from post_turn_quality_stop_hook.state import StopCheckOptions

SUPPORTED_BUILD_DRIVERS = {"auto", "netsuke", "make"}

#: Output retained from ``netsuke generate``. Target discovery is parsed as
#: the manifest streams, so this budget covers the failure report and the
#: evidence needed to classify it, not the manifest itself.
_NETSUKE_ENUMERATION_OUTPUT_CHARS = 12000

#: Longest manifest token retained while parsing. A real target name is far
#: shorter; a long malformed token is discarded rather than buffered without
#: bound.
_NETSUKE_TARGET_LIMIT = 4096

#: Fixed reasons recorded for a driver selected by configuration. The text is
#: bounded and path-free, so a record never carries an executable path or an
#: environment value.
EXPLICIT_DRIVER_REASON = "selected by configuration"


@dataclasses.dataclass(slots=True, frozen=True)
class BuildDriver:
    """Quality-gate build driver.

    Attributes
    ----------
    name
        Human-readable driver name.
    executable
        Executable path or command name.
    manifest
        Repository manifest file that identifies the driver.
    selection_reason
        Fixed explanation of why this driver was selected, filled by
        :func:`select_build_driver`. It never carries a path or an environment
        value, so it is safe to record.

    """

    name: str
    executable: str
    manifest: str
    selection_reason: str = ""


def _automatic_driver_reason(driver: BuildDriver) -> str:
    """Return the fixed explanation for an automatically selected driver."""
    return f"selected automatically from the {driver.manifest}"


@dataclasses.dataclass(slots=True, frozen=True)
class DriverAvailability:
    """Available build-driver manifests and executables."""

    netsuke: BuildDriver
    make: BuildDriver
    has_netsukefile: bool
    has_makefile: bool
    has_netsuke: bool
    has_make: bool
    has_unusable_netsukefile: bool


def parse_makefile(path: Path) -> set[str]:
    """Parse declared targets directly from Makefile rules."""
    targets: set[str] = set()
    # Codec-name re-casing is equivalent and encoding=None only differs under
    # a non-UTF-8 locale, so this read is a mutation boundary.
    contents = path.read_text(encoding="utf-8")  # pragma: no mutate
    for line in _logical_makefile_lines(contents):
        targets.update(_make_rule_target_names(line))
    return targets


def _logical_makefile_lines(contents: str) -> list[str]:
    """Join Make backslash continuations before reading rule target lists."""
    logical_lines: list[str] = []
    continued_line = ""
    for physical_line in contents.splitlines():
        line = (
            continued_line + physical_line.lstrip() if continued_line else physical_line
        )
        trailing_backslashes = len(line) - len(line.rstrip("\\"))
        if trailing_backslashes % 2:
            continued_line = line[:-1] + " "
            continue
        logical_lines.append(line)
        continued_line = ""
    if continued_line:
        logical_lines.append(continued_line)
    return logical_lines


def _make_rule_target_names(line: str) -> set[str]:
    """Return all target words before the first unescaped rule separator."""
    if line.startswith("\t"):
        return set()
    line = line.lstrip()
    if not line or line.startswith("#"):
        return set()

    separator = _make_rule_separator_index(line)
    if separator is None:
        return set()
    return _split_make_target_words(line[:separator])


def _make_rule_separator_index(line: str) -> int | None:
    """Find a rule separator outside escapes and variable references."""
    reference_depth = 0
    escaped = False
    for index, character in enumerate(line):
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif _starts_make_reference(line, index):
            reference_depth += 1
        elif reference_depth:
            reference_depth += character in "({"
            reference_depth -= character in ")}"
        elif character in "#=":
            return None
        elif character == ":":
            return _make_colon_separator_index(line, index)
    return None


def _make_colon_separator_index(line: str, index: int) -> int | None:
    """Ignore assignment operators that contain a colon."""
    if line.startswith(":=", index) or line.startswith("::=", index):
        return None
    return index


def _starts_make_reference(line: str, index: int) -> bool:
    """Whether a dollar sign begins a parenthesised or braced reference."""
    return line[index] == "$" and index + 1 < len(line) and line[index + 1] in "({"


def _split_make_target_words(target_list: str) -> set[str]:
    """Split a target list, preserving escaped whitespace and delimiters."""
    targets: set[str] = set()
    current_target: list[str] = []
    escaped = False
    for character in target_list:
        if escaped:
            current_target.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character.isspace():
            if current_target:
                targets.add("".join(current_target))
                current_target.clear()
        else:
            current_target.append(character)
    if escaped:
        current_target.append("\\")
    if current_target:
        targets.add("".join(current_target))
    return targets


class _NetsukeManifestParser:
    """Parse build edges incrementally from a manifest stream.

    The bounded capture runner delivers chunks and segments an oversized line.
    Treating each segment as a complete line would miss targets after the first
    segment, so this parser walks characters and keeps only the small state a
    build edge needs: the line prefix, the token being read, and whether the
    output list has ended. Memory is bounded even for an enormous edge.
    """

    __slots__ = (
        "_before_colon",
        "_is_build",
        "_prefix",
        "_skip_line",
        "_token",
        "_token_overflow",
        "targets",
    )

    def __init__(self) -> None:
        """Start at the beginning of a line with no targets."""
        self.targets: set[str] = set()
        self._prefix = ""
        self._is_build = False
        self._before_colon = True
        self._skip_line = False
        self._token: list[str] = []
        self._token_overflow = False

    def feed(self, text: str) -> None:
        """Consume one chunk of manifest text."""
        for character in text:
            if character == "\n":
                self._finish_line()
            elif not self._skip_line:
                self._consume(character)

    def _consume(self, character: str) -> None:
        """Consume one character of the current line."""
        if not self._is_build:
            self._prefix += character
            if self._prefix == "build ":
                self._is_build = True
                self._prefix = ""
            elif not "build ".startswith(self._prefix):
                self._skip_line = True
            return
        if not self._before_colon:
            return
        if character == ":":
            self._flush_token()
            self._before_colon = False
        elif character.isspace():
            self._flush_token()
        elif len(self._token) < _NETSUKE_TARGET_LIMIT:
            self._token.append(character)
        else:
            self._token_overflow = True

    def _flush_token(self) -> None:
        """Record the current output token unless it is a skipped form."""
        if self._token and not self._token_overflow:
            token = "".join(self._token)
            if not token.startswith(("$", "|")):
                self.targets.add(token)
        self._token.clear()
        self._token_overflow = False

    def finish(self) -> None:
        """Finish a final line that arrived without a newline."""
        self._finish_line()

    def _finish_line(self) -> None:
        """Finish the current line and reset all per-line state."""
        if self._is_build and self._before_colon:
            self._flush_token()
        self._prefix = ""
        self._is_build = False
        self._before_colon = True
        self._skip_line = False
        self._token.clear()
        self._token_overflow = False


def parse_netsuke_targets(manifest_stdout: str) -> set[str]:
    """Parse generated Ninja build edges from ``netsuke generate``.

    Parameters
    ----------
    manifest_stdout
        Generated Ninja manifest printed by Netsuke.

    Returns
    -------
    set[str]
        Parsed explicit build target names.

    """
    parser = _NetsukeManifestParser()
    parser.feed(manifest_stdout)
    parser.finish()
    return parser.targets


@dataclasses.dataclass(slots=True, frozen=True)
class TargetEnumeration:
    """Declared build targets, with the status of the command that read them.

    Attributes
    ----------
    available
        Declared target names, or the failure that prevented reading them.
    exit_status
        Exit status the enumerating command reported. A Makefile is parsed
        without running a command, so that read reports ``0`` and emits no
        command record.
    launched
        Whether the enumerating command actually started. ``False`` marks a
        read whose executable could not be launched at all, so there is no
        child status to report.

    """

    available: frozenset[str] | HookError
    exit_status: int = 0
    launched: bool = True

    @property
    def recorded_exit_status(self) -> int:
        """Status a command record should carry for this read.

        A command that never started has no child status. Recording the shared
        launch-failure value keeps it distinct from a status the child itself
        returned.
        """
        return self.exit_status if self.launched else LAUNCH_FAILURE_STATUS


def get_make_targets(repo: Path) -> TargetEnumeration:
    """Collect available Make targets from a repository.

    A Makefile is read directly, so no command runs and no child status
    exists; the enumeration reports ``0`` and records no command.

    Parameters
    ----------
    repo
        Repository root path.

    Returns
    -------
    TargetEnumeration
        Declared target names, or a read failure.

    """
    makefile = repo / "Makefile"
    if not makefile.is_file():
        return TargetEnumeration(available=frozenset(), launched=False)
    try:
        return TargetEnumeration(
            available=frozenset(parse_makefile(makefile)), launched=False
        )
    except (OSError, UnicodeError) as exc:
        return TargetEnumeration(
            available=hook_error(
                "get_make_targets", f"could not read {makefile}: {exc}"
            ),
            launched=False,
        )


def get_netsuke_targets(
    repo: Path,
    executable: str = "netsuke",
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> TargetEnumeration:
    """Collect available Netsuke targets from a repository.

    ``netsuke generate`` is a blocking command, so its own exit status is
    carried with the answer. A launch failure has no child status and reports
    the shared launch-failure value instead.

    Parameters
    ----------
    repo
        Repository root path.
    executable
        Netsuke executable to run.
    environ
        Environment the enumeration runs with. A composed run supplies the
        snapshot it read, so the launch sees the same ``PATH`` the probe that
        selected this driver saw. ``None`` resolves this process's environment,
        which keeps a direct caller working.
    home
        Home directory the child's tool directories are added beneath.
        ``None`` uses the ``HOME`` the supplied environment names.

    Returns
    -------
    TargetEnumeration
        Generated target names, the generation failure, and the status of the
        command that read them.

    """
    parser = _NetsukeManifestParser()
    try:
        p = run_bounded(
            [executable, "generate"],
            repo,
            _NETSUKE_ENUMERATION_OUTPUT_CHARS,
            environ=environ,
            home=home,
            on_stdout_chunk=parser.feed,
        )
    except FileNotFoundError:
        return TargetEnumeration(
            available=hook_error(
                "get_netsuke_targets", f"{executable} not found on PATH"
            ),
            launched=False,
        )
    except OSError as exc:
        # Every other launch error must become the launch-failure result
        # rather than escape: ``execve`` reports a missing shebang or execute
        # bit as ``ENOEXEC``, and a refused working directory as
        # ``EACCES``. No child ran in any of those cases, so the answer
        # carries the launch-failure status rather than a child status. The
        # operating system's own ``filename`` names the element that failed,
        # which is either the executable or the working directory.
        detail = _launch_failure_detail(exc, repo, executable)
        return TargetEnumeration(
            available=hook_error("get_netsuke_targets", detail),
            launched=False,
        )

    launched = command_launched(p)
    if p.returncode != 0:
        combined = f"{p.stderr.strip()}\n{p.stdout.strip()}".strip()
        message = truncate(
            combined or f"{executable} generate failed",
            _NETSUKE_ENUMERATION_OUTPUT_CHARS,
        )
        captured_exhaustion = getattr(p, "disk_exhausted", None)
        error = (
            hook_error(
                "get_netsuke_targets",
                message,
                stdout=p.stdout,
                stderr=p.stderr,
            )
            if captured_exhaustion is None
            else HookError(
                "get_netsuke_targets",
                message,
                disk_exhausted=captured_exhaustion,
            )
        )
        return TargetEnumeration(
            available=error,
            exit_status=p.returncode,
            launched=launched,
        )

    parser.finish()
    targets = parser.targets
    # A stubbed runner in a test may not invoke the streaming callback. When the
    # callback found nothing, parse the retained window so such a caller keeps
    # working. A real stream with targets is trusted: the window is only a
    # bounded subset, and parsing a truncated edge line could invent a target.
    if not targets:
        targets.update(parse_netsuke_targets(p.stdout))
    return TargetEnumeration(
        available=frozenset(targets), exit_status=0, launched=launched
    )


def get_build_targets(
    repo: Path,
    driver: BuildDriver,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> TargetEnumeration:
    """Collect available build targets for a selected driver.

    Parameters
    ----------
    repo
        Repository root path.
    driver
        Build driver to use for target enumeration.
    environ
        Environment the enumeration runs with, forwarded to a driver that
        starts a command. ``None`` resolves this process's environment.
    home
        Home directory the child's tool directories are added beneath.

    Returns
    -------
    TargetEnumeration
        Target set or enumeration failure, with the status of the command that
        read it.

    """
    if driver.name == "netsuke":
        return get_netsuke_targets(repo, driver.executable, environ=environ, home=home)
    return get_make_targets(repo)


def _launch_failure_detail(exc: OSError, repo: Path, executable: str) -> str:
    """Return the explanation for a launch that never produced a child.

    ``execve`` names the element that failed in ``filename``, which is either
    the executable or the working directory. The three cases are distinct
    because the operator's next step differs: a refused working directory is
    not a missing tool.
    """
    failed = exc.filename
    if failed is not None and failed == str(repo):
        return f"{repo} could not be used as the working directory: {exc}"
    if failed is not None:
        return f"{failed} cannot be executed: {exc}"
    return f"{executable} could not be launched: {exc}"


def _driver_error(driver: BuildDriver, *, reason: str) -> HookError:
    """Format a build-driver selection error."""
    return hook_error("select_build_driver", f"Cannot use {driver.name}: {reason}")


def select_build_driver(
    repo: Path, options: StopCheckOptions
) -> BuildDriver | HookError | None:
    """Select the build driver for repository quality gates.

    The availability probes run with the invocation's environment snapshot:
    a ``PATH`` the process changes after the hook captured its environment
    must not reject an executable the captured ``PATH`` still names.

    Parameters
    ----------
    repo
        Repository root path.
    options
        Stop-hook runtime options, including the captured environment.

    Returns
    -------
    BuildDriver | HookError | None
        The selected driver, a selection failure, or ``None`` when automatic
        selection finds neither supported manifest and quality targets should
        be skipped.

    """
    environ = options.environ
    home = options.environment_home
    requested_driver = options.build_driver.strip().lower()
    if requested_driver not in SUPPORTED_BUILD_DRIVERS:
        supported = ", ".join(sorted(SUPPORTED_BUILD_DRIVERS))
        return hook_error(
            "select_build_driver",
            f"Unsupported build driver '{options.build_driver}'. Use {supported}.",
        )

    netsuke = BuildDriver("netsuke", options.netsuke_bin, "Netsukefile")
    make = BuildDriver("make", options.make_bin, "Makefile")
    availability = DriverAvailability(
        netsuke=netsuke,
        make=make,
        has_netsukefile=(repo / netsuke.manifest).is_file(),
        has_makefile=(repo / make.manifest).is_file(),
        has_netsuke=is_executable_available(
            netsuke.executable, environ=environ, home=home
        ),
        has_make=is_executable_available(make.executable, environ=environ, home=home),
        has_unusable_netsukefile=(repo / netsuke.manifest).is_file()
        and not is_executable_available(netsuke.executable, environ=environ, home=home),
    )
    if requested_driver == "netsuke":
        result = _select_required_driver(repo, netsuke, environ=environ, home=home)
    elif requested_driver == "make":
        result = _select_required_driver(repo, make, environ=environ, home=home)
    else:
        result = _select_auto_driver(availability)

    return result


def _select_auto_driver(
    availability: DriverAvailability,
) -> BuildDriver | HookError | None:
    """Select a build driver using automatic discovery.

    Parameters
    ----------
    availability
        Driver availability information for the repository.

    Returns
    -------
    BuildDriver | HookError | None
        The selected driver, a selection failure, or ``None`` when neither
        supported manifest exists and quality targets should be skipped.

    """
    selected: BuildDriver | None = None
    error: HookError | None = None

    if availability.has_netsukefile and availability.has_netsuke:
        selected = dataclasses.replace(
            availability.netsuke,
            selection_reason=_automatic_driver_reason(availability.netsuke),
        )
    elif availability.has_makefile and availability.has_make:
        selected = dataclasses.replace(
            availability.make,
            selection_reason=_automatic_driver_reason(availability.make),
        )
    elif not availability.has_netsukefile and not availability.has_makefile:
        selected = None
    elif availability.has_unusable_netsukefile and not availability.has_makefile:
        error = _driver_error(
            availability.netsuke,
            reason=f"{availability.netsuke.executable} not found",
        )
    else:
        error = hook_error(
            "select_build_driver",
            "No supported build driver available. Add a Netsukefile with netsuke "
            "on PATH, or add a Makefile with make on PATH.",
        )

    return selected if error is None else error


def _select_required_driver(
    repo: Path,
    driver: BuildDriver,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> BuildDriver | HookError:
    """Select an explicitly requested driver or explain why it cannot run.

    Parameters
    ----------
    repo
        Repository root path.
    driver
        Requested build driver.
    environ
        Environment the executable probe runs with. ``None`` reads the live
        process, which keeps a direct caller working.
    home
        Home directory the probe's tool directories are added beneath.

    Returns
    -------
    BuildDriver | HookError
        Selected driver, or a selection failure.

    """
    if not (repo / driver.manifest).is_file():
        return _driver_error(driver, reason=f"{driver.manifest} is missing")
    if not is_executable_available(driver.executable, environ=environ, home=home):
        return _driver_error(driver, reason=f"{driver.executable} not found")
    return dataclasses.replace(driver, selection_reason=EXPLICIT_DRIVER_REASON)
