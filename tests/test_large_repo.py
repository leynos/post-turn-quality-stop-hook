"""Drive the real hook against a realistic, hermetic repository.

The test builds a feature branch with a thousand changed files and runs
``hook.main`` in-process against a Makefile with the five targets the hook
selects. Git and Make are wrapped so every child invocation is recorded
outside the worktree. The assertions are about the shape of the work — one
ordered invocation per target, a fixed number of Git queries whatever the
change-set size, and bounded output — never about elapsed time.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from unittest import mock

import pytest

from post_turn_quality_stop_hook import hook as hook_mod

if typ.TYPE_CHECKING:
    from pathlib import Path

GIT = shutil.which("git")
MAKE = shutil.which("make")

#: Number of files the large fixture commits on its feature branch.
COMMITTED_FILES = 500

#: Number of files the large fixture stages but leaves uncommitted.
STAGED_FILES = 250

#: Number of files the large fixture leaves untracked.
UNTRACKED_FILES = 250

#: The large fixture's changed-path total: committed, staged, the Markdown
#: file, and untracked.
LARGE_CHANGE_COUNT = COMMITTED_FILES + STAGED_FILES + 1 + UNTRACKED_FILES

#: Changed-file lines the blocking reason prints before summarising the rest.
REASON_FILE_LINES = 60

#: The five targets the Makefile declares, in the hook's code-then-Markdown
#: order.
TARGET_ORDER = ("check-fmt", "lint", "typecheck", "markdownlint", "nixie")

MAKEFILE = """\
.PHONY: check-fmt lint typecheck markdownlint nixie

check-fmt:
\t@printf '%s\\n' check-fmt >> "$${RECIPE_LOG}"

lint:
\t@printf '%s\\n' lint >> "$${RECIPE_LOG}"
\t@if [ "$${MUTATE_WORKTREE:-0}" = "1" ]; then touch generated.txt; fi

typecheck:
\t@printf '%s\\n' typecheck >> "$${RECIPE_LOG}"
\t@if [ "$${FAIL_TYPECHECK:-0}" = "1" ]; then \\
\t\tprintf '%s\\n' 'typecheck failed'; \\
\t\texit 1; \\
\tfi

markdownlint:
\t@printf '%s\\n' markdownlint >> "$${RECIPE_LOG}"

nixie:
\t@printf '%s\\n' nixie >> "$${RECIPE_LOG}"
\t@if [ "$${BIG_OUTPUT:-0}" = "1" ]; then \\
\t\ti=0; \\
\t\twhile [ $$i -lt 2048 ]; do \\
\t\t\tprintf '%01024d\\n' 0; \\
\t\t\ti=$$((i + 1)); \\
\t\tdone; \\
\t\texit 1; \\
\tfi
"""

CONFIG = """\
log_enabled = false
gate_uncommitted_changes = false
gate_unpushed_commits = false
gate_pr_rebase = false
"""

#: Keep the uncommitted gate active while the two network-facing gates stay
#: off, so a run can exercise snapshot reuse and invalidation.
CONFIG_UNCOMMITTED = """\
log_enabled = false
gate_unpushed_commits = false
gate_pr_rebase = false
"""

#: Skip the quality stage entirely, which leaves the discovery snapshot
#: current for the uncommitted gate.
CONFIG_QUALITY_OFF = """\
log_enabled = false
gate_quality_checks = false
gate_unpushed_commits = false
gate_pr_rebase = false
"""


def _require_tools() -> tuple[str, str]:
    """Return the real Git and Make paths, skipping when either is missing."""
    if GIT is None:  # pragma: no cover - depends on the host installation
        pytest.skip("git is required for the large-repository test")
    if MAKE is None:  # pragma: no cover - depends on the host installation
        pytest.skip("make is required for the large-repository test")
    return GIT, MAKE


def _git_environment() -> dict[str, str]:
    """Return an isolated Git environment for fixture construction."""
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    })
    return env


def _git(repo: Path, *args: str) -> None:
    """Run one real Git command while building a fixture."""
    git, _make = _require_tools()
    subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # fixed argv, no shell.
        [git, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=_git_environment(),
    )


def _write_python_files(repo: Path, relative: str, count: int, prefix: str) -> None:
    """Write ``count`` distinct Python files under ``relative``."""
    directory = repo / relative
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (directory / f"{prefix}{index:04d}.py").write_text(
            f"VALUE = {index}\n", encoding="utf-8"
        )


def _build_repository(base: Path, *, large: bool) -> Path:
    """Create a feature-branch checkout with the requested change-set size."""
    repo = base / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    (repo / "Makefile").write_text(MAKEFILE, encoding="utf-8")
    _git(repo, "add", "README.md", "Makefile")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "checkout", "-q", "-b", "feature")

    if not large:
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(repo, "add", "src/app.py")
        _git(repo, "commit", "-q", "-m", "small change")
        return repo

    _write_python_files(repo, "src/committed", COMMITTED_FILES, "f")
    _git(repo, "add", "src/committed")
    _git(repo, "commit", "-q", "-m", "committed change set")
    _write_python_files(repo, "src/staged", STAGED_FILES, "s")
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.md").write_text("# notes\n", encoding="utf-8")
    _git(repo, "add", "src/staged", "docs/notes.md")
    _write_python_files(repo, "src/untracked", UNTRACKED_FILES, "u")
    return repo


class RunEnvironment:
    """The hermetic process environment for one hook invocation."""

    def __init__(self, base: Path, repo: Path, *, config_text: str = CONFIG) -> None:
        """Create wrappers, logs, configuration, and isolated state."""
        self.repo = repo
        self.bin_dir = base / "bin"
        self.bin_dir.mkdir(parents=True)
        self.git_log = base / "git-argv.jsonl"
        self.make_log = base / "make-argv.jsonl"
        self.recipe_log = base / "recipes.txt"
        self.config = base / "config.toml"
        self.config.write_text(config_text, encoding="utf-8")
        self.home = base / "home"
        self.home.mkdir()
        self.state_home = base / "state"
        self.temp_dir = base / "tmp"
        self.temp_dir.mkdir()
        self.xdg_config = base / "xdg-config"
        self.make_wrapper = self._write_wrappers()

    def _write_wrappers(self) -> Path:
        """Write the Git and Make argv loggers and return the Make wrapper."""
        git, make = _require_tools()
        self._write_executable(
            self.bin_dir / "git",
            f"""\
#!{sys.executable}
import json
import os
import sys

with open(os.environ["GIT_COMMAND_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
os.execv({git!r}, [{git!r}, *sys.argv[1:]])
""",
        )
        make_wrapper = self.bin_dir / "make-wrapper"
        self._write_executable(
            make_wrapper,
            f"""\
#!{sys.executable}
import json
import os
import sys

with open(os.environ["MAKE_COMMAND_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
os.execv({make!r}, [{make!r}, *sys.argv[1:]])
""",
        )
        return make_wrapper

    @staticmethod
    def _write_executable(path: Path, body: str) -> None:
        """Write an executable script."""
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def clear_logs(self) -> None:
        """Empty every log before one hook run."""
        for path in (self.git_log, self.make_log, self.recipe_log):
            path.write_text("", encoding="utf-8")

    def environment(self, **overrides: str) -> dict[str, str]:
        """Return the full process environment for one hook run."""
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.state_home),
            "PATH": f"{self.bin_dir}:/usr/local/bin:/usr/bin:/bin",
            "TMPDIR": str(self.temp_dir),
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_COMMAND_LOG": str(self.git_log),
            "MAKE_COMMAND_LOG": str(self.make_log),
            "RECIPE_LOG": str(self.recipe_log),
            "POST_TURN_BASE_REF": "main",
            "POST_TURN_BUILD_DRIVER": "make",
            "POST_TURN_MAKE_BIN": str(self.make_wrapper),
            "POST_TURN_LOG": "0",
            "POST_TURN_MAX_OUTPUT_CHARS": "12000",
        }
        env.update(overrides)
        return env

    def run_hook(self, **overrides: str) -> int:
        """Run the real hook in-process with this environment."""
        env = self.environment(**overrides)
        payload = json.dumps({"cwd": str(self.repo), "session_id": "large-repo"})
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                sys,
                "argv",
                ["post-turn-quality-stop-hook", "--config", str(self.config)],
            ),
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
        ):
            return hook_mod.main()

    def git_commands(self) -> list[list[str]]:
        """Return every Git argv the run's wrapper recorded."""
        return _read_json_lines(self.git_log)

    def make_commands(self) -> list[list[str]]:
        """Return every Make argv the run's wrapper recorded."""
        return _read_json_lines(self.make_log)

    def recipes(self) -> list[str]:
        """Return the recipe names the Makefile appended, in order."""
        return [
            line
            for line in self.recipe_log.read_text(encoding="utf-8").splitlines()
            if line
        ]


def _read_json_lines(path: Path) -> list[list[str]]:
    """Read one JSON argv per line from a wrapper log."""
    if not path.exists():
        return []
    return [
        typ.cast("list[str]", json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


@pytest.fixture(scope="module")
def large_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the thousand-file feature branch once for the module."""
    return _build_repository(tmp_path_factory.mktemp("large"), large=True)


@pytest.fixture(scope="module")
def small_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the one-file feature branch once for the module."""
    return _build_repository(tmp_path_factory.mktemp("small"), large=False)


def _target_invocations(environment: RunEnvironment) -> list[str]:
    """Return the make targets the hook invoked, in order."""
    return [
        command[-1]
        for command in environment.make_commands()
        if command[:1] == ["--no-print-directory"]
    ]


def _untracked_queries(environment: RunEnvironment) -> list[list[str]]:
    """Return every ``git ls-files --others`` invocation the run made."""
    return [
        command
        for command in environment.git_commands()
        if command[:2] == ["ls-files", "--others"]
    ]


class TestLargeRepositoryHook:
    """End-to-end behaviour that must not grow with the change-set size."""

    def test_each_declared_target_runs_once_and_silence_is_preserved(
        self,
        tmp_path: Path,
        large_repository: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A passing large change runs one ordered invocation per target.

        The hook must not pass changed file names to the build driver, and a
        successful run must write nothing to either stream.
        """
        environment = RunEnvironment(tmp_path, large_repository)
        environment.clear_logs()

        rc = environment.run_hook()

        captured = capsys.readouterr()
        assert rc == 0, f"expected a passing run, got {rc!r}"
        assert captured.out == "", f"expected no stdout, got {captured.out!r}"
        assert captured.err == "", f"expected no stderr, got {captured.err!r}"
        assert _target_invocations(environment) == list(TARGET_ORDER), (
            f"expected one invocation per target, got {environment.make_commands()!r}"
        )
        assert environment.recipes() == list(TARGET_ORDER), (
            f"expected every recipe to run once, got {environment.recipes()!r}"
        )
        for command in environment.make_commands():
            joined = " ".join(command)
            for fragment in (".py", ".md", "src/"):
                assert fragment not in joined, (
                    "the hook must run targets, not pass changed file names: "
                    f"{command!r}"
                )

    def test_git_query_count_does_not_grow_with_the_change_set(
        self,
        tmp_path: Path,
        large_repository: Path,
        small_repository: Path,
    ) -> None:
        """A thousand files cost the same Git queries as one file.

        Preparation performs the tracked and untracked discovery once, and
        nothing fans out per changed path. The branch gates are disabled in
        the fixture configuration, so the untracked discovery is the only
        ``ls-files`` query and is not repeated by a dirtiness check.
        """
        large_environment = RunEnvironment(tmp_path / "large-env", large_repository)
        small_environment = RunEnvironment(tmp_path / "small-env", small_repository)
        large_environment.clear_logs()
        small_environment.clear_logs()

        assert large_environment.run_hook() == 0
        assert small_environment.run_hook() == 0

        large_commands = large_environment.git_commands()
        small_commands = small_environment.git_commands()
        assert len(large_commands) == len(small_commands), (
            "the change-set size must not add Git subprocesses: large "
            f"{large_commands!r}, small {small_commands!r}"
        )
        name_only = [
            command
            for command in large_commands
            if command[:1] == ["diff"] and "--name-only" in command
        ]
        expected_name_only_calls = 2
        assert len(name_only) == expected_name_only_calls, (
            f"expected one unstaged and one staged diff, got {name_only!r}"
        )
        untracked = [
            command
            for command in large_commands
            if command[:2] == ["ls-files", "--others"]
        ]
        expected_untracked_calls = 1
        assert len(untracked) == expected_untracked_calls, (
            f"expected one untracked discovery, got {untracked!r}"
        )

    def test_a_code_failure_blocks_with_the_change_summary_and_still_runs_markdown(
        self,
        tmp_path: Path,
        large_repository: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A failed code target blocks and Markdown still runs afterwards."""
        environment = RunEnvironment(tmp_path, large_repository)
        environment.clear_logs()

        rc = environment.run_hook(FAIL_TYPECHECK="1")

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, f"a block exits zero, got {rc!r}"
        assert payload["decision"] == "block", payload
        reason = payload["reason"]
        assert f"Changed files vs main: {LARGE_CHANGE_COUNT}" in reason, (
            f"expected every changed path in the summary, got {reason!r}"
        )
        assert "Detected change types: Code, Markdown" in reason, (
            f"expected both categories, got {reason!r}"
        )
        remaining = LARGE_CHANGE_COUNT - REASON_FILE_LINES
        assert f"- ... (+{remaining} more)" in reason, (
            f"expected the bounded file list, got {reason!r}"
        )
        assert "Command failed (exit" in reason, (
            f"expected a failed command, got {reason!r}"
        )
        assert "typecheck" in reason, f"expected the typecheck failure, got {reason!r}"
        assert environment.recipes() == list(TARGET_ORDER), (
            "a code failure must not stop the Markdown targets, got "
            f"{environment.recipes()!r}"
        )
        assert _target_invocations(environment) == list(TARGET_ORDER), (
            f"expected every target to be invoked, got {environment.make_commands()!r}"
        )

    def test_large_output_is_bounded_and_marked_in_the_block_payload(
        self,
        tmp_path: Path,
        large_repository: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A multi-megabyte failure keeps only the configured capture budget."""
        environment = RunEnvironment(tmp_path, large_repository)
        environment.clear_logs()

        rc = environment.run_hook(BIG_OUTPUT="1", POST_TURN_MAX_OUTPUT_CHARS="2000")

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert rc == 0, f"a block exits zero, got {rc!r}"
        assert payload["decision"] == "block", payload
        reason = payload["reason"]
        assert "... (output truncated) ..." in reason, (
            f"expected the truncation marker, got {reason!r}"
        )
        assert "nixie" in reason, f"expected the failing target named, got {reason!r}"
        reason_ceiling = 20000
        assert len(reason) < reason_ceiling, (
            "the payload must stay bounded well below the child's output, got "
            f"{len(reason)} characters"
        )
        assert environment.recipes() == list(TARGET_ORDER), (
            f"expected every recipe to run, got {environment.recipes()!r}"
        )

    def test_a_quality_skip_reuses_the_discovery_snapshot(
        self,
        tmp_path: Path,
        large_repository: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No quality command ran, so one untracked query serves both stages.

        The large fixture is dirty by construction, so the uncommitted gate
        still blocks; the assertion is that it decided from the preparation
        snapshot rather than asking Git again.
        """
        environment = RunEnvironment(
            tmp_path, large_repository, config_text=CONFIG_QUALITY_OFF
        )
        environment.clear_logs()

        rc = environment.run_hook()

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, f"a block exits zero, got {rc!r}"
        assert payload["decision"] == "block", payload
        assert environment.make_commands() == [], (
            f"quality checks were disabled, got {environment.make_commands()!r}"
        )
        queries = _untracked_queries(environment)
        assert len(queries) == 1, (
            f"the gate must reuse the preparation snapshot, got {queries!r}"
        )

    def test_a_clean_checkout_reuses_the_discovery_snapshot(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A clean tracked tree reaches the untracked question and reuses it.

        The large fixture has staged changes, so its committed diff is dirty
        before the untracked query runs. This checkout is clean apart from one
        untracked file, so one query proves the gate consulted the snapshot.
        """
        repo = _build_repository(tmp_path / "snapshot", large=False)
        (repo / "notes.txt").write_text("draft\n", encoding="utf-8")
        environment = RunEnvironment(
            tmp_path / "snapshot-env", repo, config_text=CONFIG_QUALITY_OFF
        )
        environment.clear_logs()

        rc = environment.run_hook()

        payload = json.loads(capsys.readouterr().out)
        assert rc == 0, f"a block exits zero, got {rc!r}"
        assert payload["decision"] == "block", payload
        queries = _untracked_queries(environment)
        assert len(queries) == 1, (
            f"the gate must answer from the preparation snapshot, got {queries!r}"
        )

    def test_a_build_created_file_invalidates_the_discovery_snapshot(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A launched recipe forces a live query that sees its new file.

        The checkout is clean before the run. Only ``lint`` creates
        ``generated.txt``; a stale snapshot would report the tree clean and
        pass, so the block and the second query prove the live check.
        """
        repo = _build_repository(tmp_path / "mutation", large=False)
        environment = RunEnvironment(
            tmp_path / "mutation-env", repo, config_text=CONFIG_UNCOMMITTED
        )
        environment.clear_logs()

        rc = environment.run_hook(MUTATE_WORKTREE="1")

        payload = json.loads(capsys.readouterr().out)
        assert (repo / "generated.txt").exists(), (
            "the lint recipe must have created the untracked file"
        )
        assert rc == 0, f"a block exits zero, got {rc!r}"
        assert payload["decision"] == "block", payload
        assert "Please commit outstanding changes" in payload["reason"], (
            f"expected the uncommitted block, got {payload['reason']!r}"
        )
        queries = _untracked_queries(environment)
        expected_queries = 2
        assert len(queries) == expected_queries, (
            f"preparation and the live gate must each query, got {queries!r}"
        )
