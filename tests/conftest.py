"""Shared pytest configuration.

Registers a Hypothesis profile for mutation-testing runs. mutmut drives
pytest in-process several times per session (stats collection, a clean
run, then one run per mutant), so Hypothesis observes class-based tests
executed by differing executors and fails its ``differing_executors``
health check. That is inherent to mutmut's runner rather than a defect
in the tests, so the profile suppresses the check — and disables the
example database and deadline — for mutation runs only. mutmut exports
``MUTANT_UNDER_TEST`` in every phase (empty for the clean run), which is
how the profile is selected.
"""

from __future__ import annotations

import importlib
import os
import types
import typing as typ

import pytest
from hook_support import make_repository, write_fake_make
from hypothesis import HealthCheck, settings
from workflow_support import Documents, fresh_documents

from post_turn_quality_stop_hook import disk_probe as disk_probe_mod
from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

#: Free space the default fixture reports: one tebibyte, far above any sane
#: threshold.
TESTING_FREE_BYTES = 1024**4

settings.register_profile(
    "mutmut",
    suppress_health_check=[HealthCheck.differing_executors],
    database=None,
    deadline=None,
    derandomize=True,
)

if "MUTANT_UNDER_TEST" in os.environ:
    settings.load_profile("mutmut")
    # mutmut resolves its configured source paths on every trampoline hit, so
    # a relative entry fails once a test changes the working directory. Pin
    # the paths while the process still sits in the repository root.
    # mutmut 3.10 reads its settings through ``config()``; 3.6 used ``Config.get()``.
    _settings = importlib.import_module("mutmut.configuration")
    _mutmut_config = (getattr(_settings, "config", None) or _settings.Config.get)()
    _mutmut_config.source_paths = [
        path.resolve() for path in _mutmut_config.source_paths
    ]


@pytest.fixture
def documents() -> Documents:
    """Give each contract test its own copy of the workflows to mutate."""
    return fresh_documents()


@pytest.fixture(autouse=True)
def _ample_free_space(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report an ample volume so the free-space probe never short-circuits.

    Tests that exercise the probe override this fixture. Without the default,
    every hook invocation in the suite would measure the volume the suite
    happens to run on, so a nearly full test machine would change what the
    tests exercise.
    """

    def ample(_path: object) -> types.SimpleNamespace:
        """Report the fixture's free space for every probed path."""
        return types.SimpleNamespace(
            total=TESTING_FREE_BYTES, used=0, free=TESTING_FREE_BYTES
        )

    monkeypatch.setattr(disk_probe_mod.shutil, "disk_usage", ample)


@pytest.fixture(autouse=True)
def _fresh_enriched_path_cache() -> typ.Iterator[None]:
    """Clear the memoized PATH enrichment before and after every test.

    The production cache keys on the raw ``PATH`` and home, which are stable
    for one hook invocation. A test that creates tool directories after an
    earlier test, or monkeypatches the filesystem, must not observe a value
    computed from that earlier state.
    """
    process_mod._cached_enriched_path.cache_clear()
    yield
    process_mod._cached_enriched_path.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_temp_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove host TEMP/TMP so fallback selection is deterministic.

    ``tempfile`` reads these variables before the platform directories. A
    developer machine that sets either one would otherwise change which
    temporary volume a test selects.
    """
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("TMP", raising=False)


@pytest.fixture
def directory_symlinks(tmp_path: Path) -> None:
    """Skip a test when the platform cannot create a directory symlink.

    Windows needs Developer Mode or the symlink privilege for this, and a
    plain file-symlink permission is not enough: the alias tests point a link
    at a directory. The probe uses the fixture's own temporary directory, so a
    capable platform still runs every assertion unchanged.
    """
    target = tmp_path / "symlink-probe-target"
    target.mkdir()
    alias = tmp_path / "symlink-probe"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("the platform cannot create directory symlinks")
    finally:
        alias.unlink(missing_ok=True)


@pytest.fixture
def file_symlinks(tmp_path: Path) -> None:
    """Skip a test when the platform cannot create a file symlink.

    Directory-link permission and file-link permission are separate on
    Windows, so a test that points a link at a file must probe that capability
    rather than reusing the directory fixture.
    """
    target = tmp_path / "symlink-probe-file"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "symlink-probe-link"
    try:
        link.symlink_to(target)
    except OSError, NotImplementedError:
        pytest.skip("the platform cannot create file symlinks")
    finally:
        link.unlink(missing_ok=True)


@pytest.fixture
def isolated_xdg_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep all XDG state inside the test's temporary directory.

    ``hook.main`` records both the decision log and the consecutive-failure
    streak under ``XDG_STATE_HOME``, so one fixture owns that variable for
    every in-process run. Two fixtures setting it left the winner dependent on
    fixture ordering, which put the log where a test did not look for it.

    Returns
    -------
    Path
        The state home the run writes under.

    """
    state_home = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    return state_home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Return a clean feature-branch repository with one committed change."""
    return make_repository(tmp_path)


@pytest.fixture
def fake_make(tmp_path: Path) -> Path:
    """Return a stand-in quality command that reports success."""
    return write_fake_make(tmp_path / "fake-make", exit_code=0)


@pytest.fixture(autouse=True)
def isolate_decision_log(
    isolated_xdg_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep decision-log writes inside the test's temporary state directory.

    The hook logs by default, so without this isolation every test that runs
    ``main`` would append to the developer's real XDG state directory. The
    state home itself comes from ``isolated_xdg_state``, so the two features
    that write under it can never disagree about where it is.

    Parameters
    ----------
    isolated_xdg_state
        The state home this test writes under; requested only for its setup.
    monkeypatch
        Used to clear the log's overriding environment variables.

    """
    del isolated_xdg_state
    monkeypatch.delenv("POST_TURN_LOG", raising=False)
    monkeypatch.delenv("POST_TURN_LOG_RETENTION_DAYS", raising=False)
