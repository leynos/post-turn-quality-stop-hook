"""Run exactly one mutant in a fresh interpreter and exit with pytest's code."""

from __future__ import annotations

import json
import os
import pathlib
import sys

from mutmut.__main__ import PytestRunner, load_stats

WORKTREE = pathlib.Path(
    "/home/leynos/.lody/repos/github---leynos---post-turn-quality-stop-hook"
    "/worktrees/deae83d9-2d14-4e6a-a5b3-370746afbe5d"
)
os.chdir(WORKTREE)
# Put the instrumented sandbox ahead of the worktree so pytest imports the
# mutation trampolines rather than the unmutated package.
sys.path.insert(0, str(WORKTREE / "mutants"))

assert load_stats(), "mutants/mutmut-stats.json must exist"

name = sys.argv[1]
tests = set(json.loads(sys.argv[2]))


class _RestoreMutantUnderTest:
    """Restore ``MUTANT_UNDER_TEST`` before each test in this run."""

    def __init__(self, mutant_name: str) -> None:
        self.name = mutant_name

    def pytest_runtest_setup(self, item: object) -> None:
        os.environ["MUTANT_UNDER_TEST"] = self.name


runner = PytestRunner()
original_execute = runner.execute_pytest


def execute(params: list[str], **kwargs: object) -> int:
    plugins = list(kwargs.pop("plugins", []))  # type: ignore[arg-type]
    plugins.append(_RestoreMutantUnderTest(name))
    return original_execute(params, plugins=plugins, **kwargs)  # type: ignore[arg-type]


runner.execute_pytest = execute  # type: ignore[method-assign]
os.environ["MUTANT_UNDER_TEST"] = name
sys.exit(runner.run_tests(mutant_name=name, tests=tests))