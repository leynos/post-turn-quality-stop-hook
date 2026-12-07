"""Property tests for invariants exercised by the mutation-hardening work."""

from __future__ import annotations

import os
import subprocess  # ruff:ignore[suspicious-subprocess-import]
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook import process as process_mod

REPO = Path("/fake/repo")

_EXTRA_DIR_PARTS = (
    (".local", "bin"),
    (".bun", "bin"),
    (".cargo", "bin"),
    (".lody", "bin"),
    ("go", "bin"),
)

_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789_./-",
    min_size=1,
    max_size=8,
)


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess with the given return code and output."""
    return subprocess.CompletedProcess(
        args=["unit-test"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _lines(names: list[str]) -> str:
    """Render names as the newline-delimited output Git writes."""
    return "".join(f"{name}\n" for name in names)


@given(
    diff=st.lists(_NAME, max_size=6),
    cached=st.lists(_NAME, max_size=6),
    untracked=st.lists(_NAME, max_size=6),
)
def test_changed_files_is_the_sorted_unique_union(
    diff: list[str], cached: list[str], untracked: list[str]
) -> None:
    """For any three listings, the result is their sorted unique union."""
    with mock.patch.object(git_mod, "run") as mock_run:
        mock_run.side_effect = [
            _completed(0, stdout=_lines(diff)),
            _completed(0, stdout=_lines(cached)),
            _completed(0, stdout=_lines(untracked)),
        ]
        files, err = git_mod.changed_files(REPO, "base")

    assert err is None, f"expected no error but got {err!r}"
    assert files == sorted(set(diff) | set(cached) | set(untracked)), (
        f"expected the sorted unique union but got {files!r}"
    )


# Each example stats a freshly created home; under a loaded parallel run the
# first probe can exceed Hypothesis's default 200 ms deadline without any
# semantic failure.
@settings(deadline=None)
@given(indices=st.lists(st.integers(min_value=0, max_value=7), min_size=1, max_size=8))
def test_subprocess_env_preserves_existing_path_and_prepends_missing(
    tmp_path_factory: pytest.TempPathFactory, indices: list[int]
) -> None:
    """Existing entries stay ordered; missing tool dirs are prepended once."""
    tmp_path = tmp_path_factory.mktemp("env")
    for parts in _EXTRA_DIR_PARTS:
        tmp_path.joinpath(*parts).mkdir(parents=True, exist_ok=True)
    extra_dirs = [str(tmp_path.joinpath(*parts)) for parts in _EXTRA_DIR_PARTS]
    pool = [*extra_dirs, "/usr/bin", "/bin", "/opt/tools"]
    path_entries = [pool[index] for index in indices]

    entries = process_mod._subprocess_env(
        environ={"HOME": str(tmp_path), "PATH": os.pathsep.join(path_entries)}
    )["PATH"].split(os.pathsep)

    missing = [path for path in extra_dirs if path not in path_entries]
    assert entries == list(reversed(missing)) + path_entries, (
        f"expected the missing tool dirs prepended once, got {entries!r}"
    )
    for path in extra_dirs:
        expected_count = path_entries.count(path) + (1 if path in missing else 0)
        assert entries.count(path) == expected_count, (
            f"{path!r} must appear {expected_count} times, got {entries.count(path)}"
        )
