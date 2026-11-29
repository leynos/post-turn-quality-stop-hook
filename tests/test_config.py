"""Exercise configuration loading."""

from __future__ import annotations

import os
import select
import sys
import threading
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

import pytest

from post_turn_quality_stop_hook import config as config_mod
from post_turn_quality_stop_hook.config import (
    MAX_FETCH_TIMEOUT_SECONDS,
    Config,
    ConfigError,
    load_config,
)


def test_defaults_when_no_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default config is returned when neither repo nor XDG files exist."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    config = load_config(tmp_path)

    assert config == Config()
    assert config.protected_branches == ("trunk", "main", "release", "master")


def test_repo_local_override_wins_over_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repo-local values override matching XDG values."""
    xdg_home = tmp_path / "xdg"
    xdg_config = xdg_home / "post-turn-quality-stop-hook" / "config.toml"
    xdg_config.parent.mkdir(parents=True)
    xdg_config.write_text("gate_pr_rebase = false\nprimary_remote = 'upstream'\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".post-turn-quality.toml").write_text("gate_pr_rebase = true\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_home))

    config = load_config(repo)

    assert config.gate_pr_rebase is True
    assert config.primary_remote == "upstream"


def test_an_explicit_environment_selects_the_xdg_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supplied snapshot, not the live process, selects the XDG file.

    The entry point captures the environment before it waits for standard
    input. Passing that snapshot keeps configuration discovery on the values
    the log used, even if the process environment changes mid-run.
    """
    captured = tmp_path / "captured"
    captured_config = captured / "post-turn-quality-stop-hook" / "config.toml"
    captured_config.parent.mkdir(parents=True)
    captured_config.write_text("gate_pr_rebase = false\n")
    live = tmp_path / "live"
    live_config = live / "post-turn-quality-stop-hook" / "config.toml"
    live_config.parent.mkdir(parents=True)
    live_config.write_text("gate_pr_rebase = true\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(live))
    repo = tmp_path / "repo"
    repo.mkdir()

    config = load_config(
        repo,
        environ={"XDG_CONFIG_HOME": str(captured)},
        home=tmp_path / "home",
    )

    assert config.gate_pr_rebase is False, (
        "the captured XDG directory must win over the live one"
    )


def test_xdg_override_used_when_repo_local_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """XDG config applies when the repo-local file is absent."""
    xdg_home = tmp_path / "xdg"
    xdg_config = xdg_home / "post-turn-quality-stop-hook" / "config.toml"
    xdg_config.parent.mkdir(parents=True)
    xdg_config.write_text("gate_uncommitted_changes = false\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_home))

    config = load_config(repo)

    assert config.gate_uncommitted_changes is False


def test_explicit_override_has_highest_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit config overrides both repo-local and XDG values."""
    xdg_home = tmp_path / "xdg"
    xdg_config = xdg_home / "post-turn-quality-stop-hook" / "config.toml"
    xdg_config.parent.mkdir(parents=True)
    xdg_config.write_text("base_branch_default = 'develop'\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".post-turn-quality.toml").write_text("base_branch_default = 'main'\n")
    override = tmp_path / "override.toml"
    override.write_text("base_branch_default = 'release'\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_home))

    config = load_config(repo, override=override)

    assert config.base_branch_default == "release"


def test_unknown_key_errors(tmp_path: Path) -> None:
    """Unknown config keys raise an explicit config error."""
    (tmp_path / ".post-turn-quality.toml").write_text("gate_rebsae = false\n")

    with pytest.raises(ConfigError, match="gate_rebsae"):
        load_config(tmp_path)


def test_invalid_type_raises_config_error(tmp_path: Path) -> None:
    """Wrong TOML value types raise a configuration error."""
    (tmp_path / ".post-turn-quality.toml").write_text('gate_quality_checks = "yes"\n')

    with pytest.raises(ConfigError, match="Invalid configuration value"):
        load_config(tmp_path)


def test_protected_branches_are_loaded_from_config(tmp_path: Path) -> None:
    """Protected branch names are loaded through the TOML config mechanism."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        'protected_branches = ["develop", "stable"]\n'
    )

    config = load_config(tmp_path)

    assert config.protected_branches == ("develop", "stable")


def test_invalid_protected_branch_type_raises_config_error(tmp_path: Path) -> None:
    """Protected branch values must be strings."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        'protected_branches = ["main", 123]\n'
    )

    with pytest.raises(ConfigError, match="protected_branches"):
        load_config(tmp_path)


def test_unpushed_upstream_refresh_settings_are_loaded(tmp_path: Path) -> None:
    """The upstream refresh opt-out and fetch timeout are configurable."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        "unpushed_commits_refresh_upstream = false\n"
        "unpushed_commits_fetch_timeout_seconds = 2.5\n"
    )

    config = load_config(tmp_path)

    assert config.unpushed_commits_refresh_upstream is False
    assert config.unpushed_commits_fetch_timeout_seconds == pytest.approx(2.5)


def test_invalid_unpushed_upstream_refresh_type_raises_config_error(
    tmp_path: Path,
) -> None:
    """The upstream refresh opt-out must be a boolean."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        'unpushed_commits_refresh_upstream = "yes"\n'
    )

    with pytest.raises(ConfigError, match="unpushed_commits_refresh_upstream"):
        load_config(tmp_path)


def test_invalid_unpushed_fetch_timeout_type_raises_config_error(
    tmp_path: Path,
) -> None:
    """The fetch timeout must be numeric, not a boolean."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        "unpushed_commits_fetch_timeout_seconds = true\n"
    )

    with pytest.raises(ConfigError, match="unpushed_commits_fetch_timeout_seconds"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "-1",
        "inf",
        "nan",
        "1e10",
        "86401",
        # A huge TOML integer must not raise OverflowError out of the hook.
        "1" + "0" * 400,
    ],
    ids=[
        "zero",
        "negative",
        "infinity",
        "nan",
        "float-too-large",
        "too-large",
        "huge-int",
    ],
)
def test_invalid_fetch_timeout_raises_config_error(tmp_path: Path, value: str) -> None:
    """Out-of-range fetch timeouts are rejected before any fetch runs."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        f"unpushed_commits_fetch_timeout_seconds = {value}\n"
    )

    with pytest.raises(ConfigError, match="unpushed_commits_fetch_timeout_seconds"):
        load_config(tmp_path)


def test_maximum_fetch_timeout_is_accepted(tmp_path: Path) -> None:
    """The documented upper bound itself is a valid timeout."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        f"unpushed_commits_fetch_timeout_seconds = {MAX_FETCH_TIMEOUT_SECONDS:g}\n"
    )

    config = load_config(tmp_path)

    assert config.unpushed_commits_fetch_timeout_seconds == MAX_FETCH_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "value",
    ["-1", '"14"', "true", "1.5"],
    ids=["negative", "string", "boolean", "float"],
)
def test_invalid_log_retention_days_raise_config_error(
    tmp_path: Path, value: str
) -> None:
    """Only a non-negative integer is a valid retention window.

    The decision log treats the window as a day count, so a negative number, a
    string, a boolean, and a fraction are all rejected before any pruning runs.
    A boolean is rejected explicitly: ``True`` is an ``int`` in Python and
    would otherwise be accepted as a one-day window.
    """
    (tmp_path / ".post-turn-quality.toml").write_text(f"log_retention_days = {value}\n")

    with pytest.raises(ConfigError, match="log_retention_days"):
        load_config(tmp_path)


def test_invalid_log_enabled_type_raises_config_error(tmp_path: Path) -> None:
    """The logging opt-out must be a TOML boolean, not a truthy string."""
    (tmp_path / ".post-turn-quality.toml").write_text('log_enabled = "yes"\n')

    with pytest.raises(ConfigError, match="log_enabled"):
        load_config(tmp_path)


def test_zero_retention_with_logging_disabled_is_accepted(tmp_path: Path) -> None:
    """A zero-day window is valid, and both settings load together.

    Zero is a deliberate choice here: it keeps only today's file. Disabling
    logging as well must not be mistaken for an invalid combination.
    """
    (tmp_path / ".post-turn-quality.toml").write_text(
        "log_retention_days = 0\nlog_enabled = false\n"
    )

    config = load_config(tmp_path)

    assert config.log_retention_days == 0
    assert config.log_enabled is False


@pytest.mark.skipif(sys.platform == "win32", reason="FIFOs are unavailable")
def test_a_stalled_config_read_polls_instead_of_blocking(tmp_path: Path) -> None:
    """A stalled FIFO read returns to the interpreter so handlers can run.

    A blocking read would defer a Python signal handler whose C handler ran
    just before the read was entered. The reader therefore polls with a
    bounded wait, which the wrapper below counts.
    """
    fifo = tmp_path / "config.toml"
    os.mkfifo(fifo)
    calls: list[float] = []
    original = select.select

    def counting(
        rlist: typ.Iterable[object],
        wlist: typ.Iterable[object],
        xlist: typ.Iterable[object],
        timeout: float,
    ) -> object:
        """Record the bounded wait, then perform the real select."""
        calls.append(timeout)
        return original(  # type: ignore[arg-type]
            typ.cast("typ.Iterable[int]", rlist),
            typ.cast("typ.Iterable[int]", wlist),
            typ.cast("typ.Iterable[int]", xlist),
            timeout,
        )

    def write_later() -> None:
        """Provide the configuration after the reader has waited."""
        with fifo.open("w", encoding="utf-8") as handle:
            handle.write("log_retention_days = 3\n")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config_mod.select, "select", counting)
        writer = threading.Thread(target=write_later)
        writer.start()
        text = config_mod._read_config_text(fifo)
        writer.join(timeout=5)

    assert text == "log_retention_days = 3\n"
    assert calls, "the reader must poll rather than block in one read"
    assert all(0 < timeout <= 1 for timeout in calls), calls


def test_a_regular_config_file_reads_normally(tmp_path: Path) -> None:
    """The polling reader still returns an ordinary file's contents."""
    path = tmp_path / "config.toml"
    path.write_text("log_enabled = false\n", encoding="utf-8")

    assert config_mod._read_config_text(path) == "log_enabled = false\n"
