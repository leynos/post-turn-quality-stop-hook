"""Run mutants one fresh child process at a time, with checkpointing.

Each mutant is executed by ``run_one_child.py`` in a new interpreter, matching
mutmut's fork isolation: the sandbox package is imported fresh with the
trampoline active, so tests that clear ``os.environ`` cannot leak between
runs. The parent records each child's exit code in a JSON checkpoint.

Usage::

    python run_isolated.py PARTITION PARTITIONS [ONLY_MUTANT]
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

PARTITION = int(sys.argv[1])
PARTITIONS = int(sys.argv[2])
ONLY = sys.argv[3] if len(sys.argv) > 3 else None

WORKTREE = pathlib.Path(
    "/home/leynos/.lody/repos/github---leynos---post-turn-quality-stop-hook"
    "/worktrees/deae83d9-2d14-4e6a-a5b3-370746afbe5d"
)
CHILD = "/tmp/mutmut-driver/run_one_child.py"
CHECKPOINT = pathlib.Path(f"/tmp/isolated-results-{PARTITION}.json")

mapping = json.loads(
    (WORKTREE / "mutants" / "mutmut-stats.json").read_text(encoding="utf-8")
)["tests_by_mangled_function_name"]

if ONLY is not None:
    mutants = [ONLY]
else:
    mutants = [
        line.strip()
        for line in pathlib.Path("/tmp/all-mutants.txt").read_text().splitlines()
        if line.strip()
    ]
subset = [name for index, name in enumerate(mutants) if index % PARTITIONS == PARTITION]

results: dict[str, int] = (
    json.loads(CHECKPOINT.read_text()) if CHECKPOINT.exists() else {}
)
print(f"partition {PARTITION}/{PARTITIONS}: {len(subset)} mutants", flush=True)

for index, name in enumerate(subset, 1):
    if name in results:
        continue
    tests = sorted(mapping.get(name.partition("__mutmut_")[0], []))
    if not tests:
        results[name] = 5
    else:
        try:
            completed = subprocess.run(
                [sys.executable, CHILD, name, json.dumps(tests)],
                cwd=WORKTREE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=900,
                check=False,
                start_new_session=True,
            )
            results[name] = completed.returncode
        except subprocess.TimeoutExpired:
            results[name] = 36
    CHECKPOINT.write_text(json.dumps(results), encoding="utf-8")
    if index % 20 == 0:
        print(f"partition {PARTITION}: {index}/{len(subset)}", flush=True)

print(f"ISOLATED_PARTITION_{PARTITION}_DONE {len(results)}/{len(subset)}", flush=True)