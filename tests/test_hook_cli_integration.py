"""Exercise the hook CLI end to end in temporary Git repositories.

These tests run ``python -m post_turn_quality_stop_hook.hook`` as a child
process, so they cover the command-line behaviour that unit tests exercise
through mocks: configuration loading, environment parsing, and the quality
gate's decision to run or skip build targets.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ

import pytest

from post_turn_quality_stop_hook.templates import render

if typ.TYPE_CHECKING:
    from pathlib import Path

GIT = shutil.which("git") or "/usr/bin/git"

_DISABLED_GATES = (
    "gate_uncommitted_changes = false\n"
    "gate_unpushed_commits = false\n"
    "gate_pr_rebase = false\n"
)

#: A free-space floor no real volume meets, which makes the probe short-circuit
#: on the temporary directory without filling a disk.
_EXCEEDS_ANY_VOLUME_MB = 1024**3


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate Git and hook settings from the developer's environment."""
    for key in list(os.environ):
        if key.startswith(("GIT_", "POST_TURN_")) or key in {
            "GH_TOKEN",
            "GITHUB_TOKEN",
        }:
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    # The hook defaults to origin/main; these repositories have no remote, so
    # compare the working tree with the committed HEAD instead.
    monkeypatch.setenv("POST_TURN_BASE_REF", "HEAD")


def _git(repo: Path, *args: str) -> str:
    """Run Git in ``repo`` and return stripped standard output."""
    # The argv list is passed without a shell, and every argument comes from
    # test code, so this helper cannot interpolate untrusted input.
    result = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
        [GIT, *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
        env=os.environ.copy(),
    )
    return result.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    """Create a repository with one commit and an uncommitted code change."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("start\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "start")
    source = repo / "src"
    source.mkdir()
    (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
    return repo


def _run_hook(repo: Path, **env_overrides: str) -> subprocess.CompletedProcess[str]:
    """Run the hook CLI, feeding it the working directory on stdin."""
    env = os.environ.copy()
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "post_turn_quality_stop_hook.hook"],
        input=json.dumps({"cwd": str(repo)}),
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def _run_hook_raw(
    repo: Path, **env_overrides: str
) -> subprocess.CompletedProcess[bytes]:
    """Run the hook CLI without text decoding, for byte-for-byte assertions."""
    env = os.environ.copy()
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "post_turn_quality_stop_hook.hook"],
        input=json.dumps({"cwd": str(repo)}).encode(),
        cwd=repo,
        capture_output=True,
        check=False,
        env=env,
    )


def _write_makefile(repo: Path, *, fails: bool) -> None:
    """Declare one lint target that leaves a relative sentinel when it runs."""
    recipe = "@touch lint-ran; exit 1" if fails else "@touch lint-ran"
    (repo / "Makefile").write_text(
        f"lint:\n\t{recipe}\n",
        encoding="utf-8",
    )


def _write_enospc_makefile(repo: Path) -> None:
    """Declare one lint target that fails as a full disk would."""
    (repo / "Makefile").write_text(
        'lint:\n\t@touch lint-ran; printf "%s\\n" "No space left on device" >&2; '
        "exit 1\n",
        encoding="utf-8",
    )


def _sentinel(repo: Path) -> Path:
    """Return the sentinel the lint recipe creates inside the repository."""
    return repo / "lint-ran"


@pytest.mark.usefixtures("git_env")
def test_disabled_quality_gate_skips_build_targets(tmp_path: Path) -> None:
    """`gate_quality_checks = false` stays silent and runs no build command."""
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = false\n",
        encoding="utf-8",
    )

    result = _run_hook(repo)

    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert result.stdout == "", (
        f"expected no output with the quality gate disabled, got {result.stdout!r}"
    )
    assert not _sentinel(repo).exists(), "the disabled gate must not run build targets"


@pytest.mark.usefixtures("git_env")
def test_quality_block_precedes_the_uncommitted_gate(tmp_path: Path) -> None:
    """A failing quality target wins over a dirty working tree.

    The repository has both a failing declared target and an uncommitted code
    change, so the enabled uncommitted gate would also block. The full hook
    must emit exactly the quality decision.
    """
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    _write_makefile(repo, fails=True)

    result = _run_hook(repo)

    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert result.stdout.endswith("\n"), (
        f"the payload must end with a newline: {result.stdout!r}"
    )
    assert len(result.stdout.splitlines()) == 1, (
        f"expected one payload line but got {result.stdout!r}"
    )
    payload = json.loads(result.stdout)
    assert list(payload) == ["decision", "reason"], (
        f"expected exactly the decision and reason keys but got {list(payload)!r}"
    )
    assert payload["decision"] == "block", (
        f"expected a blocking decision but got {payload['decision']!r}"
    )
    assert "Command failed" in payload["reason"], (
        f"expected the quality failure in the reason but got {payload['reason']!r}"
    )
    assert render("uncommitted_required.j2") not in payload["reason"], (
        f"expected the quality block to win but got {payload['reason']!r}"
    )


@pytest.mark.usefixtures("git_env")
def test_uncommitted_only_block_uses_the_exact_template(tmp_path: Path) -> None:
    """A dirty tree with passing targets emits the rendered commit reminder."""
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    _write_makefile(repo, fails=False)

    result = _run_hook_raw(repo)

    expected_reason = render("uncommitted_required.j2")
    expected_stdout = (
        json.dumps({"decision": "block", "reason": expected_reason}) + "\n"
    ).encode()
    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert result.stdout == expected_stdout, (
        f"expected the complete payload bytes but got {result.stdout!r}"
    )


@pytest.mark.usefixtures("git_env")
def test_enabled_quality_gate_blocks_on_a_failing_target(tmp_path: Path) -> None:
    """The default configuration runs the target and reports its failure."""
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = true\n",
        encoding="utf-8",
    )

    result = _run_hook(repo)

    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert _sentinel(repo).exists(), "the enabled gate must run the declared target"
    payload = json.loads(result.stdout)
    assert payload["decision"] == "block", (
        f"expected a blocking decision but got {payload['decision']!r}"
    )
    assert "Command failed" in payload["reason"], (
        f"expected a command failure in the reason but got {payload['reason']!r}"
    )
    assert "make --no-print-directory lint" in payload["reason"], (
        f"expected the lint command in the reason but got {payload['reason']!r}"
    )


@pytest.mark.usefixtures("git_env")
def test_disk_exhaustion_in_a_target_allows_the_stop(tmp_path: Path) -> None:
    """A target that fails for lack of space does not block the stop."""
    repo = _init_repo(tmp_path)
    _write_enospc_makefile(repo)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = true\n",
        encoding="utf-8",
    )

    # Disable the free-space pre-check so this test proves the failure
    # classification rather than the host's current free space.
    result = _run_hook(repo, POST_TURN_MIN_FREE_MB="0")

    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert _sentinel(repo).exists(), "the enabled gate must run the declared target"
    assert result.stdout == "", (
        f"expected no blocking payload but got {result.stdout!r}"
    )
    assert "quality gates skipped" in result.stderr, (
        f"expected the skip notice on stderr but got {result.stderr!r}"
    )


@pytest.mark.usefixtures("git_env")
def test_low_free_space_skips_the_targets(tmp_path: Path) -> None:
    """A volume below the configured floor skips the gates before they run."""
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = true\n",
        encoding="utf-8",
    )

    result = _run_hook(
        repo,
        POST_TURN_MIN_FREE_MB=str(_EXCEEDS_ANY_VOLUME_MB),
    )

    assert result.returncode == 0, (
        f"expected exit 0 but got {result.returncode}: {result.stderr!r}"
    )
    assert not _sentinel(repo).exists(), "a full disk must skip the targets"
    assert result.stdout == "", (
        f"expected no blocking payload but got {result.stdout!r}"
    )
    assert "quality gates skipped" in result.stderr, (
        f"expected the skip notice on stderr but got {result.stderr!r}"
    )


@pytest.mark.usefixtures("git_env")
def test_a_disk_guard_skip_clears_the_failure_streak(tmp_path: Path) -> None:
    """A stop the disk guard allows is a pass, so it resets the breaker.

    The guard runs inside the breaker's check callback. Its allowed stop
    prints no blocking decision, so it must clear the count rather than
    count towards a short circuit.
    """
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = true\nmax_consecutive_failures = 2\n",
        encoding="utf-8",
    )

    first = json.loads(_run_hook(repo).stdout)
    assert first["decision"] == "block", f"expected a block, got {first!r}"

    skipped = _run_hook(repo, POST_TURN_MIN_FREE_MB=str(_EXCEEDS_ANY_VOLUME_MB))

    assert skipped.returncode == 0, skipped.stderr
    assert skipped.stdout == "", f"expected no payload but got {skipped.stdout!r}"
    assert "quality gates skipped" in skipped.stderr, (
        f"expected the skip notice on stderr but got {skipped.stderr!r}"
    )

    # Two more blocks must fit under the limit. If the allowed stop had not
    # cleared the first block, the second of these would trip the breaker.
    third = json.loads(_run_hook(repo).stdout)
    fourth = json.loads(_run_hook(repo).stdout)

    assert third["decision"] == "block", f"expected a block, got {third!r}"
    assert fourth["decision"] == "block", (
        "the allowed stop must reset the streak, not leave it one block short"
    )


@pytest.mark.usefixtures("git_env")
def test_a_tripped_streak_short_circuits_before_the_disk_guard(
    tmp_path: Path,
) -> None:
    """A tripped breaker skips the checks, so the disk guard never runs.

    The guard lives inside the check callback. The breaker decides first, so
    a tripped streak short-circuits without probing free space or running a
    build target.
    """
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "gate_quality_checks = true\nmax_consecutive_failures = 1\n",
        encoding="utf-8",
    )

    blocked = json.loads(_run_hook(repo).stdout)
    assert blocked["decision"] == "block", f"expected a block, got {blocked!r}"
    _sentinel(repo).unlink()

    tripped = _run_hook(repo, POST_TURN_MIN_FREE_MB=str(_EXCEEDS_ANY_VOLUME_MB))

    assert tripped.returncode == 0, tripped.stderr
    payload = json.loads(tripped.stdout)
    assert "decision" not in payload, f"expected no block but got {payload!r}"
    assert "1 consecutive" in payload["systemMessage"]
    assert "quality gates skipped" not in tripped.stderr, (
        "a short circuit must not reach the disk guard"
    )
    assert not _sentinel(repo).exists(), "a short circuit must not run build targets"


@pytest.mark.usefixtures("git_env")
def test_repeated_failures_short_circuit_the_hook(tmp_path: Path) -> None:
    """After the configured number of blocks the hook lets the agent stop once."""
    repo = _init_repo(tmp_path)
    _write_makefile(repo, fails=True)
    (repo / ".post-turn-quality.toml").write_text(
        _DISABLED_GATES + "max_consecutive_failures = 2\n",
        encoding="utf-8",
    )

    decisions = [json.loads(_run_hook(repo).stdout).get("decision") for _ in "ab"]
    assert decisions == ["block", "block"], f"expected two blocks, got {decisions!r}"

    _sentinel(repo).unlink()
    tripped = _run_hook(repo)

    assert tripped.returncode == 0, tripped.stderr
    payload = json.loads(tripped.stdout)
    assert "decision" not in payload, f"expected no block but got {payload!r}"
    assert "2 consecutive" in payload["systemMessage"]
    assert not _sentinel(repo).exists(), "a short circuit must not run build targets"

    resumed = json.loads(_run_hook(repo).stdout)
    assert resumed["decision"] == "block", "checks must resume after the short circuit"
