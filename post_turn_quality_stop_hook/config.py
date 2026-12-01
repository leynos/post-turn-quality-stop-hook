"""Configuration loading for post-turn quality stop-hook gates."""

from __future__ import annotations

import dataclasses
import math
import os
import select
import sys
import tomllib
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

CONFIG_FILENAME = ".post-turn-quality.toml"
# Reading a configuration file in bounded waits keeps the hook responsive to
# signals. A blocking read defers a Python signal handler whose C handler ran
# just before the read was entered: the handler then waits for the read to
# return, which never happens for a FIFO with no data. Polling returns to the
# interpreter between waits, so a pending handler always runs.
_CONFIG_POLL_SECONDS = 0.2
_CONFIG_READ_CHUNK = 64 * 1024
_HAS_POLL_ON_FILES = sys.platform != "win32"
XDG_CONFIG_SUBPATH = Path("post-turn-quality-stop-hook") / "config.toml"
DEFAULT_PROTECTED_BRANCHES = ("trunk", "main", "release", "master")
#: Conservative default free-space floor, in mebibytes. Quality gates that
#: write caches and build output fail well below this, and the value is small
#: enough that a healthy machine never trips it.
DEFAULT_MIN_FREE_MB = 100
#: Longest accepted fetch timeout in seconds. ``subprocess`` waits with
#: ``select.poll`` on POSIX, whose timeout is an integer number of
#: milliseconds, so very large values overflow. One day is far beyond any
#: useful fetch and stays well inside the platform limit.
MAX_FETCH_TIMEOUT_SECONDS = 86_400.0
#: Consecutive blocks in one directory before the hook lets a stop through.
DEFAULT_MAX_CONSECUTIVE_FAILURES = 10


@dataclasses.dataclass(slots=True, frozen=True)
class Config:
    """Merged configuration for stop-hook gates."""

    gate_quality_checks: bool = True
    gate_uncommitted_changes: bool = True
    gate_unpushed_commits: bool = True
    gate_pr_rebase: bool = True
    primary_remote: str | None = None
    base_branch_default: str = "main"
    protected_branches: tuple[str, ...] = DEFAULT_PROTECTED_BRANCHES
    github_timeout_seconds: float = 3.0
    log_enabled: bool = True
    log_retention_days: int = 14
    unpushed_commits_refresh_upstream: bool = True
    unpushed_commits_fetch_timeout_seconds: float = 10.0
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES


class ConfigError(ValueError):
    """Raised when a configuration file cannot be accepted."""


def load_config(
    repo_root: Path,
    *,
    override: Path | None = None,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Config:
    """Load stop-hook configuration from defaults, XDG, repo, and override files.

    Parameters
    ----------
    repo_root
        Repository the per-repository configuration file is read from.
    override
        Explicit ``--config`` file, applied last.
    environ
        Environment naming ``XDG_CONFIG_HOME``. The composition root supplies
        the snapshot it read, so a value the process changes while the hook
        waits for its payload cannot select a different configuration.
        ``None`` reads the live process, which keeps a direct caller working.
    home
        Home directory used when ``XDG_CONFIG_HOME`` is absent. ``None``
        reads the live home.

    """
    merged = dataclasses.asdict(Config())
    for path in _candidate_paths(
        repo_root, override=override, environ=environ, home=home
    ):
        if path.exists():
            merged.update(_read_config_file(path))
    _validate_value_types(merged)
    _normalise_values(merged)
    try:
        return Config(**merged)
    except (TypeError, ValueError) as err:
        message = "invalid configuration: failed to construct Config"
        raise ConfigError(message) from err


def _candidate_paths(
    repo_root: Path,
    *,
    override: Path | None,
    environ: cabc.Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    """Return config paths in increasing precedence, with the override last."""
    paths = [path for path in (_xdg_config_path(environ, home),) if path is not None]
    paths.append(repo_root / CONFIG_FILENAME)
    if override is not None:
        paths.append(override)
    return paths


def _xdg_config_path(
    environ: cabc.Mapping[str, str] | None = None, home: Path | None = None
) -> Path | None:
    """Return the user config path, or ``None`` when there is no user home.

    ``ProcessSnapshot`` answers an unresolvable home with the empty path. Using
    that here would turn the user configuration into a relative path resolved
    against the process working directory, so a file that merely happens to sit
    under ``.config`` in the repository being tested could disable a gate. The
    empty path therefore means "no user configuration", not "here".
    """
    environment = os.environ if environ is None else environ
    config_home = environment.get("XDG_CONFIG_HOME")
    if config_home:
        return Path(config_home) / XDG_CONFIG_SUBPATH
    resolved_home = Path.home() if home is None else home
    if not resolved_home.parts:
        # ``Path()`` is ``"."`` as a string, so its emptiness is checked
        # through its parts rather than its text.
        return None
    return resolved_home / ".config" / XDG_CONFIG_SUBPATH


def _read_config_file(path: Path) -> dict[str, object]:
    """Parse a TOML config file and return its table after key validation.

    Raise ConfigError when the TOML is invalid or sets unknown keys.
    """
    try:
        # Codec-name re-casing is equivalent and encoding=None only differs
        # under a non-UTF-8 locale, so this read is a mutation boundary.
        text = _read_config_text(path)  # pragma: no mutate
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        message = f"Invalid configuration file {path}: {exc}"
        raise ConfigError(message) from exc

    if not isinstance(data, dict):
        message = f"Configuration file {path} did not contain a TOML table"
        raise ConfigError(message)

    _validate_keys(data, path)
    # typ.cast's first argument is inert at runtime (equivalent mutants).
    return typ.cast("dict[str, object]", data)  # pragma: no mutate


def _read_config_text(path: Path) -> str:
    """Read a configuration file without hiding a pending signal handler.

    The file is opened non-blocking and read in bounded waits, so a signal
    whose C handler ran just before the read is entered still reaches its
    Python handler. The wait uses ``select.poll`` rather than
    ``select.select``: ``select`` cannot watch a descriptor numbered 1024 or
    above on Linux, so a process holding many descriptors would fail to read
    a perfectly valid configuration file. ``poll`` has no such ceiling.
    Windows has no ``poll`` over file descriptors, so it keeps the ordinary
    blocking read there.
    """
    if not _HAS_POLL_ON_FILES:
        return path.read_text(encoding="utf-8")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        poller = select.poll()
        poller.register(descriptor, select.POLLIN)
        timeout_milliseconds = round(_CONFIG_POLL_SECONDS * 1000)
        chunks: list[bytes] = []
        while True:
            if not poller.poll(timeout_milliseconds):
                # No descriptor became readable within the bounded wait.
                # Returning to the interpreter here is what lets a pending
                # signal handler run.
                continue
            chunk = os.read(descriptor, _CONFIG_READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        return _universal_newlines(b"".join(chunks).decode("utf-8"))
    finally:
        os.close(descriptor)


def _universal_newlines(text: str) -> str:
    """Translate the line endings a text-mode read would have translated.

    The POSIX path reads bytes, so it never passes through the newline
    translation ``Path.read_text`` applies. A file whose lines end in a lone
    carriage return therefore used to load and would now reach ``tomllib``
    unchanged. Translating here keeps both paths accepting the same files.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _validate_keys(data: dict[str, object], path: Path) -> None:
    """Raise ConfigError when the file sets keys that Config does not define."""
    allowed_keys = {field.name for field in dataclasses.fields(Config)}
    unknown_keys = sorted(set(data) - allowed_keys)
    if unknown_keys:
        formatted = ", ".join(unknown_keys)
        message = f"Unknown configuration key(s) in {path}: {formatted}"
        raise ConfigError(message)


def _validate_value_types(data: dict[str, object]) -> None:
    """Raise ConfigError for the first merged value with the wrong type."""
    bool_fields = {
        "gate_quality_checks",
        "gate_uncommitted_changes",
        "gate_unpushed_commits",
        "gate_pr_rebase",
        "log_enabled",
        "unpushed_commits_refresh_upstream",
    }
    for field_name in bool_fields:
        if not isinstance(data[field_name], bool):
            message = f"Invalid configuration value for {field_name}"
            raise ConfigError(message)

    primary_remote = data["primary_remote"]
    if primary_remote is not None and not isinstance(primary_remote, str):
        message = "Invalid configuration value for primary_remote"
        raise ConfigError(message)
    if not isinstance(data["base_branch_default"], str):
        message = "Invalid configuration value for base_branch_default"
        raise ConfigError(message)
    protected_branches = data["protected_branches"]
    if not isinstance(protected_branches, list | tuple):
        message = "Invalid configuration value for protected_branches"
        raise ConfigError(message)
    if not all(isinstance(branch, str) for branch in protected_branches):
        message = "Invalid configuration value for protected_branches"
        raise ConfigError(message)
    _validate_timeouts(data)
    _validate_retention_days(data["log_retention_days"])
    _validate_failure_limit(data)


def _validate_retention_days(retention: object) -> None:
    """Require a non-negative integer retention period."""
    if isinstance(retention, bool) or not isinstance(retention, int):
        message = "Invalid configuration value for log_retention_days"
        raise ConfigError(message)
    if retention < 0:
        message = "Invalid configuration value for log_retention_days"
        raise ConfigError(message)


def is_non_negative_int(value: object) -> typ.TypeGuard[int]:
    """Return whether ``value`` is an integer of zero or more.

    ``bool`` subclasses ``int``, so it is excluded explicitly: ``true`` in a
    TOML file or JSON state file must not read as a count of one.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return value >= 0


def _validate_failure_limit(data: dict[str, object]) -> None:
    """Require a non-negative integer limit; zero disables the breaker."""
    limit = data["max_consecutive_failures"]
    if not is_non_negative_int(limit):
        message = "Invalid configuration value for max_consecutive_failures"
        raise ConfigError(message)


def _is_valid_fetch_timeout(value: object) -> bool:
    """Return whether a fetch timeout is positive, finite, and in range.

    The range check runs before ``math.isfinite`` because converting a huge
    TOML integer to ``float`` raises ``OverflowError``.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if not 0 < value <= MAX_FETCH_TIMEOUT_SECONDS:
        return False
    return math.isfinite(value)


def _validate_timeouts(data: dict[str, object]) -> None:
    """Validate numeric timeout settings."""
    for field_name in (
        "github_timeout_seconds",
        "unpushed_commits_fetch_timeout_seconds",
    ):
        timeout = data[field_name]
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            message = f"Invalid configuration value for {field_name}"
            raise ConfigError(message)
        # A non-positive fetch timeout expires immediately, which would turn
        # every unpushed check into a silent fail-open pass; an out-of-range
        # value would overflow the platform wait call instead.
        if field_name == "unpushed_commits_fetch_timeout_seconds" and not (
            _is_valid_fetch_timeout(timeout)
        ):
            message = f"Invalid configuration value for {field_name}"
            raise ConfigError(message)


def _normalise_values(data: dict[str, object]) -> None:
    """Convert the protected_branches value in the merged mapping to a tuple."""
    protected_branches = data["protected_branches"]
    data["protected_branches"] = tuple(
        # typ.cast's first argument is inert at runtime (equivalent mutants).
        typ.cast("list[str] | tuple[str, ...]", protected_branches)  # pragma: no mutate
    )
