"""Configuration loading for post-turn quality stop-hook gates."""

from __future__ import annotations

import dataclasses
import math
import os
import tomllib
import typing as typ
from pathlib import Path

CONFIG_FILENAME = ".post-turn-quality.toml"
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
    unpushed_commits_refresh_upstream: bool = True
    unpushed_commits_fetch_timeout_seconds: float = 10.0
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES


class ConfigError(ValueError):
    """Raised when a configuration file cannot be accepted."""


def load_config(repo_root: Path, *, override: Path | None = None) -> Config:
    """Load stop-hook configuration from defaults, XDG, repo, and override files."""
    merged = dataclasses.asdict(Config())
    for path in _candidate_paths(repo_root, override=override):
        if path.exists():
            merged.update(_read_config_file(path))
    _validate_value_types(merged)
    _normalise_values(merged)
    try:
        return Config(**merged)
    except (TypeError, ValueError) as err:
        message = "invalid configuration: failed to construct Config"
        raise ConfigError(message) from err


def _candidate_paths(repo_root: Path, *, override: Path | None) -> list[Path]:
    """Return config paths in increasing precedence, with the override last."""
    paths = [_xdg_config_path(), repo_root / CONFIG_FILENAME]
    if override is not None:
        paths.append(override)
    return paths


def _xdg_config_path() -> Path:
    """Return the user config path under XDG_CONFIG_HOME or the home directory."""
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home:
        return Path(config_home) / XDG_CONFIG_SUBPATH
    return Path.home() / ".config" / XDG_CONFIG_SUBPATH


def _read_config_file(path: Path) -> dict[str, object]:
    """Parse a TOML config file and return its table after key validation.

    Raise ConfigError when the TOML is invalid or sets unknown keys.
    """
    try:
        # Codec-name re-casing is equivalent and encoding=None only differs
        # under a non-UTF-8 locale, so this read is a mutation boundary.
        data = tomllib.loads(path.read_text(encoding="utf-8"))  # pragma: no mutate
    except tomllib.TOMLDecodeError as exc:
        message = f"Invalid configuration file {path}: {exc}"
        raise ConfigError(message) from exc

    if not isinstance(data, dict):
        message = f"Configuration file {path} did not contain a TOML table"
        raise ConfigError(message)

    _validate_keys(data, path)
    # typ.cast's first argument is inert at runtime (equivalent mutants).
    return typ.cast("dict[str, object]", data)  # pragma: no mutate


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
    _validate_failure_limit(data)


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
