"""Exercise configuration loading."""

from __future__ import annotations

import math
import os
import select
import string
import sys
import threading
import time
import tomllib
import typing as typ
from pathlib import Path

import pytest
from hook_support import _chdir_with_package_stub
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from post_turn_quality_stop_hook import config as config_mod
from post_turn_quality_stop_hook.config import (
    MAX_FETCH_TIMEOUT_SECONDS,
    Config,
    ConfigError,
    load_config,
)

"""Exercise configuration loading."""


#: The users' guide promises this default; changing it is a breaking change.
DOCUMENTED_FAILURE_LIMIT = 10
#: Integer timeout used to prove both TOML number types load.
INTEGER_TIMEOUT_SECONDS = 5


@pytest.fixture(autouse=True)
def _isolated_config_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep every test in this module off the developer's own XDG config.

    ``load_config`` reads the user XDG file before the temporary repository
    file, so an unrelated setting in a developer's home could change a
    negative test's failure or make a valid configuration raise. Pointing
    ``XDG_CONFIG_HOME`` at an empty temporary directory makes each test's
    input the only configuration that applies.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-isolated"))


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


def test_max_consecutive_failures_defaults_to_ten() -> None:
    """The failure-streak breaker trips after ten blocks unless configured."""
    assert Config().max_consecutive_failures == DOCUMENTED_FAILURE_LIMIT


@pytest.mark.parametrize("value", [0, 3])
def test_max_consecutive_failures_is_loaded(tmp_path: Path, value: int) -> None:
    """Zero (disabled) and positive limits are accepted from TOML."""
    override = tmp_path / "override.toml"
    override.write_text(f"max_consecutive_failures = {value}\n", encoding="utf-8")

    config = load_config(tmp_path, override=override)

    assert config.max_consecutive_failures == value


@pytest.mark.parametrize("value", ["-1", "true", "2.5", "'10'"])
def test_invalid_max_consecutive_failures_raises_config_error(
    tmp_path: Path, value: str
) -> None:
    """Negative, boolean, fractional, and string limits are rejected."""
    override = tmp_path / "override.toml"
    override.write_text(f"max_consecutive_failures = {value}\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="max_consecutive_failures"):
        load_config(tmp_path, override=override)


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


#: Bounded wait the configuration reader may use, in milliseconds. The reader
#: converts its 0.2 s wait, so anything at or below one second is bounded.
_MAX_BOUNDED_POLL_MS = 1000
#: Deadline for both sides of the FIFO handshake, in seconds.
_FIFO_DEADLINE_SECONDS = 10
#: The platform's real poll constructor, captured before a test patches the
#: ``select`` module attribute. Patching replaces it process-wide, so a test
#: poller that called ``select.poll`` would re-enter itself.
#:
#: The capture is conditional because Windows has no ``select.poll``: reading
#: the attribute unconditionally raises ``AttributeError`` at collection time,
#: before any skip marker can run, which would also stop this module's ordinary
#: configuration tests from running there. ``None`` is what the skip condition
#: below tests, and the platform capability decides it rather than a name.
_REAL_POLL = getattr(select, "poll", None)


class _CountingPoller:
    """Wrap a real poller to count waits and release the writer once.

    Only constructed by the skip-guarded test above, so ``_REAL_POLL`` is not
    ``None`` here.

    Releasing the writer only after an empty poll is what proves the reader
    retries rather than relying on the data being immediately readable.
    """

    def __init__(
        self,
        timeouts: list[int],
        reader_ready: threading.Event,
        writer_may_send: threading.Event,
    ) -> None:
        """Store the bookkeeping shared with the test and its writer."""
        assert _REAL_POLL is not None, "the FIFO test must skip without a poller"
        self._real = _REAL_POLL()
        self._timeouts = timeouts
        self._reader_ready = reader_ready
        self._writer_may_send = writer_may_send

    def register(self, descriptor: int, eventmask: int) -> None:
        """Register the descriptor on the real poller."""
        self._real.register(descriptor, eventmask)

    def poll(self, timeout: int | None = None) -> list[tuple[int, int]]:
        """Record the bounded wait, releasing the writer on an empty first poll."""
        assert timeout is not None, "the reader must use a bounded wait"
        self._timeouts.append(timeout)
        ready = self._real.poll(timeout)
        if not ready:
            self._reader_ready.set()
            self._writer_may_send.wait(timeout=_FIFO_DEADLINE_SECONDS)
        return ready


@pytest.mark.skipif(
    _REAL_POLL is None or sys.platform == "win32",
    reason="needs select.poll and a FIFO",
)
def test_a_stalled_config_read_polls_instead_of_blocking(tmp_path: Path) -> None:
    """A stalled FIFO read returns to the interpreter so handlers can run.

    A blocking read would defer a Python signal handler whose C handler ran
    just before the read was entered. The reader therefore waits with a
    bounded ``select.poll``, which the wrapper below counts. Both sides of the
    handshake are bounded: the reader runs under a deadline so a regression to
    a blocking read fails rather than wedges the test, and the writer opens
    non-blocking with its own deadline and is always closed in ``finally``.
    The writer is held until the reader's first poll reports no readable
    descriptor, so an immediately ready first poll cannot make the test pass.
    """
    fifo = tmp_path / "config.toml"
    os.mkfifo(fifo)
    timeouts: list[int] = []
    reader_ready = threading.Event()
    writer_may_send = threading.Event()

    def write_when_ready() -> None:
        """Open the FIFO non-blocking, wait for the empty poll, then write."""
        deadline = time.monotonic() + 5
        descriptor = -1
        try:
            while True:
                try:
                    descriptor = os.open(
                        fifo, os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
                    )
                except OSError:
                    # No reader yet, or the reader is not waiting: retry until
                    # the deadline rather than blocking forever in ``open``.
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.01)
                    continue
                break
            if not reader_ready.wait(timeout=5):
                return
            writer_may_send.set()
            os.write(descriptor, b"log_retention_days = 3\n")
        finally:
            writer_may_send.set()
            if descriptor >= 0:
                os.close(descriptor)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            config_mod.select,
            "poll",
            lambda: _CountingPoller(timeouts, reader_ready, writer_may_send),
        )
        writer = threading.Thread(target=write_when_ready, daemon=True)
        writer.start()
        try:
            text = _under_deadline(
                lambda: config_mod._read_config_text(fifo),
                seconds=_FIFO_DEADLINE_SECONDS,
            )
        finally:
            writer.join(timeout=5)

    assert text == "log_retention_days = 3\n"
    assert timeouts, "the reader must poll rather than block in one read"
    assert all(0 < timeout <= _MAX_BOUNDED_POLL_MS for timeout in timeouts), timeouts


def _under_deadline(operation: typ.Callable[[], str], *, seconds: float) -> str:
    """Run ``operation`` on a worker and fail the test if it does not finish.

    A blocking-read regression would never return, so the worker is a daemon
    and the test fails at the deadline instead of hanging the whole session.
    """
    outcome: dict[str, str] = {}

    def run() -> None:
        """Call the operation and keep its answer for the waiting caller."""
        outcome["value"] = operation()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=seconds)
    assert not worker.is_alive(), (
        f"the read did not finish within {seconds} seconds, so it is blocking"
    )
    return outcome["value"]


def test_an_unresolvable_home_reads_no_user_configuration(tmp_path: Path) -> None:
    """The empty home path must not become a relative user-config path.

    ``ProcessSnapshot`` answers an unresolvable home with ``Path()``. Joined
    into ``.config/...`` that becomes a path relative to the process working
    directory, so a file beside the repository could disable a gate. The empty
    home means "no user configuration" instead.
    """
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / ".config" / "post-turn-quality-stop-hook").mkdir(parents=True)
    (repository / ".config" / "post-turn-quality-stop-hook" / "config.toml").write_text(
        "log_enabled = false\n", encoding="utf-8"
    )

    with pytest.MonkeyPatch.context() as patch:
        _chdir_with_package_stub(patch, repository)
        config = config_mod.load_config(repository, environ={}, home=Path())

    assert config.log_enabled is True, (
        "a file under the working directory is not the user's configuration"
    )


def test_a_regular_config_file_reads_normally(tmp_path: Path) -> None:
    """The polling reader still returns an ordinary file's contents."""
    path = tmp_path / "config.toml"
    path.write_text("log_enabled = false\n", encoding="utf-8")

    assert config_mod._read_config_text(path) == "log_enabled = false\n"


def test_a_lone_carriage_return_still_separates_lines(tmp_path: Path) -> None:
    r"""The byte-reading path keeps the newline translation a text read does.

    ``Path.read_text`` translates ``\r`` to ``\n``; the polling reader works
    on bytes, so it must translate too, or a file that loaded before the
    polling change would now be rejected by ``tomllib``.
    """
    path = tmp_path / "config.toml"
    path.write_bytes(b"log_enabled = false\rlog_retention_days = 3\r\n")

    text = config_mod._read_config_text(path)

    assert text == "log_enabled = false\nlog_retention_days = 3\n"
    assert tomllib.loads(text) == {
        "log_enabled": False,
        "log_retention_days": 3,
    }


@pytest.mark.parametrize("xdg_config_home", [None, ""], ids=["unset", "empty"])
def test_the_home_config_fallback_is_used_without_a_usable_xdg_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xdg_config_home: str | None,
) -> None:
    """An absent or empty ``XDG_CONFIG_HOME`` falls back to ``~/.config``.

    The fallback is the only path segment that selects the user configuration
    when XDG names no directory, so the file is written under the patched
    home and never under the repository.
    """
    home = tmp_path / "home"
    fallback = home / ".config" / "post-turn-quality-stop-hook" / "config.toml"
    fallback.parent.mkdir(parents=True)
    fallback.write_text("base_branch_default = 'develop'\n", encoding="utf-8")
    if xdg_config_home is None:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", xdg_config_home)
    monkeypatch.setattr(config_mod.Path, "home", lambda: home)
    repository = tmp_path / "repo"
    repository.mkdir()

    config = load_config(repository)

    assert config.base_branch_default == "develop", (
        "the file under ~/.config must be loaded when XDG names no directory"
    )


def test_an_explicit_home_supplies_the_config_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supplied home wins over the live home when XDG names nothing.

    ``main`` passes the home it snapshotted at startup, so discovery must not
    fall back to a later ``Path.home()`` read. The live home deliberately
    holds a different value, which makes the two sources distinguishable.
    """
    supplied_home = tmp_path / "supplied-home"
    supplied_config = (
        supplied_home / ".config" / "post-turn-quality-stop-hook" / "config.toml"
    )
    supplied_config.parent.mkdir(parents=True)
    supplied_config.write_text("base_branch_default = 'supplied'\n", encoding="utf-8")
    live_home = tmp_path / "live-home"
    live_config = live_home / ".config" / "post-turn-quality-stop-hook" / "config.toml"
    live_config.parent.mkdir(parents=True)
    live_config.write_text("base_branch_default = 'live'\n", encoding="utf-8")
    monkeypatch.setattr(config_mod.Path, "home", lambda: live_home)
    repository = tmp_path / "repo"
    repository.mkdir()

    config = load_config(repository, environ={}, home=supplied_home)

    assert config.base_branch_default == "supplied", (
        "configuration discovery must use the supplied home, not the live one"
    )


@pytest.mark.parametrize(
    ("document", "field"),
    [
        ('gate_quality_checks = "yes"\n', "gate_quality_checks"),
        ('gate_uncommitted_changes = "yes"\n', "gate_uncommitted_changes"),
        ('gate_unpushed_commits = "yes"\n', "gate_unpushed_commits"),
        ('gate_pr_rebase = "yes"\n', "gate_pr_rebase"),
        ('log_enabled = "yes"\n', "log_enabled"),
        (
            'unpushed_commits_refresh_upstream = "yes"\n',
            "unpushed_commits_refresh_upstream",
        ),
        ("primary_remote = 123\n", "primary_remote"),
        ("base_branch_default = 123\n", "base_branch_default"),
        ("protected_branches = 'main'\n", "protected_branches"),
        ("protected_branches = ['main', 123]\n", "protected_branches"),
        ("github_timeout_seconds = true\n", "github_timeout_seconds"),
        ('github_timeout_seconds = "3"\n', "github_timeout_seconds"),
        (
            "unpushed_commits_fetch_timeout_seconds = true\n",
            "unpushed_commits_fetch_timeout_seconds",
        ),
        (
            'unpushed_commits_fetch_timeout_seconds = "10"\n',
            "unpushed_commits_fetch_timeout_seconds",
        ),
        (
            "unpushed_commits_fetch_timeout_seconds = 0\n",
            "unpushed_commits_fetch_timeout_seconds",
        ),
        (
            "unpushed_commits_fetch_timeout_seconds = 86401\n",
            "unpushed_commits_fetch_timeout_seconds",
        ),
        ("log_retention_days = 1.5\n", "log_retention_days"),
        ("log_retention_days = -1\n", "log_retention_days"),
        ("max_consecutive_failures = 1.5\n", "max_consecutive_failures"),
    ],
    ids=[
        "gate-quality-checks",
        "gate-uncommitted-changes",
        "gate-unpushed-commits",
        "gate-pr-rebase",
        "log-enabled",
        "refresh-upstream",
        "primary-remote",
        "base-branch-default",
        "protected-branches-not-a-list",
        "protected-branches-member-not-a-string",
        "github-timeout-boolean",
        "github-timeout-string",
        "fetch-timeout-boolean",
        "fetch-timeout-string",
        "fetch-timeout-zero",
        "fetch-timeout-too-large",
        "log-retention-float",
        "log-retention-negative",
        "failure-limit-float",
    ],
)
def test_each_invalid_value_names_its_field_exactly(
    tmp_path: Path, document: str, field: str
) -> None:
    """Every rejected setting names its field in the exact documented message."""
    (tmp_path / ".post-turn-quality.toml").write_text(document, encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert str(excinfo.value) == f"Invalid configuration value for {field}", (
        f"expected the exact message for {field} but got {str(excinfo.value)!r}"
    )


@pytest.mark.parametrize(
    ("github_timeout", "expected_type"),
    [(INTEGER_TIMEOUT_SECONDS, int), (2.5, float)],
    ids=["integer", "float"],
)
def test_numeric_timeouts_are_accepted(
    tmp_path: Path, github_timeout: float, expected_type: type
) -> None:
    """Numeric timeouts of both TOML number types load successfully."""
    (tmp_path / ".post-turn-quality.toml").write_text(
        f"github_timeout_seconds = {github_timeout}\n"
        "unpushed_commits_fetch_timeout_seconds = 2.5\n",
        encoding="utf-8",
    )

    config = load_config(tmp_path)

    assert config.github_timeout_seconds == github_timeout
    assert type(config.github_timeout_seconds) is expected_type, (
        "the configured TOML number type must survive validation, got"
        f" {type(config.github_timeout_seconds)!r}"
    )
    assert config.unpushed_commits_fetch_timeout_seconds == pytest.approx(2.5)


def test_unknown_keys_name_the_file_in_sorted_order(tmp_path: Path) -> None:
    """Unknown keys are reported in sorted order with the repo-local path."""
    path = tmp_path / ".post-turn-quality.toml"
    path.write_text("zeta = 1\nalpha = 2\n", encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert str(excinfo.value) == (
        f"Unknown configuration key(s) in {path}: alpha, zeta"
    ), f"expected the exact sorted message but got {str(excinfo.value)!r}"


def test_unknown_keys_name_the_override_file(tmp_path: Path) -> None:
    """The path in the unknown-key message is the file that supplied the key."""
    override = tmp_path / "override.toml"
    override.write_text("zeta = 1\n", encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path, override=override)

    assert str(excinfo.value) == (
        f"Unknown configuration key(s) in {override}: zeta"
    ), f"expected the override path but got {str(excinfo.value)!r}"


def test_malformed_toml_names_the_file_and_chains_the_parser_error(
    tmp_path: Path,
) -> None:
    """Malformed TOML reports the file and chains the parser's own error."""
    path = tmp_path / ".post-turn-quality.toml"
    text = "gate_pr_rebase = [\n"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(tomllib.TOMLDecodeError) as parser_error:
        tomllib.loads(text)

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert str(excinfo.value) == (
        f"Invalid configuration file {path}: {parser_error.value}"
    ), f"expected the exact parser message but got {str(excinfo.value)!r}"
    assert isinstance(excinfo.value.__cause__, tomllib.TOMLDecodeError), (
        "the parser error must be chained as the cause"
    )
    assert str(excinfo.value.__cause__) == str(parser_error.value), (
        "the chained cause must be the error tomllib raised for this file"
    )


def test_a_non_table_document_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decoded document that is not a table is rejected with the file name.

    ``tomllib`` always returns a table for valid TOML, so the gate is reached
    through a recording stand-in that returns a list.
    """
    path = tmp_path / ".post-turn-quality.toml"
    text = "gate_pr_rebase = false\n"
    path.write_text(text, encoding="utf-8")
    recorded: list[str] = []

    def fake_loads(document: str) -> object:
        """Record the decoded text and return a non-table document."""
        recorded.append(document)
        return []

    monkeypatch.setattr(config_mod.tomllib, "loads", fake_loads)

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert recorded == [text], (
        f"the whole file must be decoded once but the reader saw {recorded!r}"
    )
    assert str(excinfo.value) == (
        f"Configuration file {path} did not contain a TOML table"
    ), f"expected the exact non-table message but got {str(excinfo.value)!r}"


def test_a_construction_failure_chains_the_constructor_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused construction reports one message and keeps its cause.

    The stand-in accepts the no-argument defaults call that builds the merged
    mapping, then raises the stored error when ``load_config`` constructs the
    validated result with keyword arguments.
    """
    (tmp_path / ".post-turn-quality.toml").write_text(
        "gate_pr_rebase = false\n", encoding="utf-8"
    )
    construction_error = ValueError("the merged values were refused")

    class _RefusingConfig(Config):
        """Config that refuses the keyword construction load_config performs."""

        def __init__(self, **merged: object) -> None:
            """Accept the defaults call and refuse merged keyword arguments."""
            if merged:
                raise construction_error
            super().__init__()

    monkeypatch.setattr(config_mod, "Config", _RefusingConfig)

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert str(excinfo.value) == (
        "invalid configuration: failed to construct Config"
    ), f"expected the exact construction message but got {str(excinfo.value)!r}"
    assert excinfo.value.__cause__ is construction_error, (
        "the constructor's error must be chained by identity"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, False),
        (False, False),
        ("10", False),
        (0, False),
        (-1.0, False),
        (MAX_FETCH_TIMEOUT_SECONDS + 1, False),
        (float("inf"), False),
        (float("nan"), False),
        (1, True),
        (2.5, True),
        (MAX_FETCH_TIMEOUT_SECONDS, True),
    ],
    ids=[
        "true",
        "false",
        "string",
        "zero",
        "negative",
        "above-maximum",
        "infinity",
        "nan",
        "one",
        "fractional",
        "maximum",
    ],
)
def test_the_fetch_timeout_predicate_accepts_only_positive_finite_numbers(
    value: object, expected: bool
) -> None:
    """The predicate rejects booleans, non-numbers, and out-of-range values.

    ``load_config`` calls the predicate only after its own type guard, so the
    predicate's first guard is exercised here directly.
    """
    assert config_mod._is_valid_fetch_timeout(value) is expected, (
        f"expected {expected!r} for {value!r}"
    )


#: File lengths that meet or cross the configuration reader's chunk size.
_CHUNK_BOUNDARY_LENGTHS = (
    config_mod._CONFIG_READ_CHUNK - 1,
    config_mod._CONFIG_READ_CHUNK,
    config_mod._CONFIG_READ_CHUNK + 1,
    2 * config_mod._CONFIG_READ_CHUNK,
    2 * config_mod._CONFIG_READ_CHUNK + 1,
)


@given(
    length=st.sampled_from(_CHUNK_BOUNDARY_LENGTHS),
    filler=st.text(alphabet=string.ascii_lowercase, max_size=64),
)
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_a_file_at_any_chunk_boundary_is_reassembled(
    tmp_path: Path, length: int, filler: str
) -> None:
    """The polling reader joins every chunk without inserting or losing bytes.

    Files at one and two chunk lengths, and one byte either side, are the
    only inputs that distinguish a join from a separator between chunks.
    """
    unit = filler or "x"
    document = (unit * (length // len(unit) + 1))[: length - 1] + "\n"
    path = tmp_path / "config.toml"
    path.write_text(document, encoding="utf-8")

    text = config_mod._read_config_text(path)

    assert text == document, "the reader must return the file byte for byte"


def test_a_file_larger_than_one_read_chunk_is_reassembled(tmp_path: Path) -> None:
    """A deterministic multi-chunk file pins the join on its own."""
    document = "x" * (2 * config_mod._CONFIG_READ_CHUNK + 1)
    path = tmp_path / "config.toml"
    path.write_text(document, encoding="utf-8")

    text = config_mod._read_config_text(path)

    assert text == document, "the reader must return the file byte for byte"


@given(st.floats() | st.integers())
@settings(max_examples=50, deadline=None)
def test_the_fetch_timeout_predicate_matches_its_rule(value: float | int) -> None:
    """Every generated number agrees with the documented validity rule.

    The production order checks the range before ``math.isfinite`` so a huge
    TOML integer cannot raise ``OverflowError``; the oracle short-circuits in
    the same order.
    """
    expected = (
        not isinstance(value, bool)
        and 0 < value <= MAX_FETCH_TIMEOUT_SECONDS
        and math.isfinite(value)
    )

    assert config_mod._is_valid_fetch_timeout(value) is expected, (
        f"expected {expected!r} for {value!r}"
    )


@given(
    keys=st.lists(
        st.sampled_from(["alpha", "beta", "gamma", "delta", "epsilon"]),
        min_size=1,
        max_size=5,
        unique=True,
    )
)
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_unknown_keys_are_reported_in_sorted_order(
    tmp_path: Path, keys: list[str]
) -> None:
    """Every unknown-key set is listed once, sorted, against its file."""
    path = tmp_path / ".post-turn-quality.toml"
    path.write_text("".join(f"{key} = 1\n" for key in keys), encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)

    assert str(excinfo.value) == (
        f"Unknown configuration key(s) in {path}: {', '.join(sorted(keys))}"
    ), f"expected the sorted message but got {str(excinfo.value)!r}"
