"""Exercise configuration loading."""

from __future__ import annotations

import os
import select
import sys
import threading
import time
import tomllib
import typing as typ
from pathlib import Path

import pytest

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
    # mutmut's stats trampoline resolves its source paths against the live
    # working directory, so the directory this test switches to needs a
    # stand-in package entry.
    (repository / "post_turn_quality_stop_hook").mkdir()
    (repository / ".config" / "post-turn-quality-stop-hook").mkdir(parents=True)
    (repository / ".config" / "post-turn-quality-stop-hook" / "config.toml").write_text(
        "log_enabled = false\n", encoding="utf-8"
    )

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(repository)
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
