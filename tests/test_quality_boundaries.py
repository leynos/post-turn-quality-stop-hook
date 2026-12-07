"""The quality domain imports without the formatter or template engine.

The quality stage decides from ports and returns a reporting value; rendering
the agent-facing reason belongs to the pipeline boundary. This test proves in
a fresh interpreter that importing ``quality`` loads neither ``formatting`` nor
the template stack, so a decision unit cannot reach a renderer by import.
"""

from __future__ import annotations

import json
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import sys
import typing as typ
from pathlib import Path

import pytest
from mutmut_support import MUTMUT_INSTRUMENTED

# The repository root is the working directory of the child interpreter, so its
# ``sys.path`` entry resolves the package under test rather than an installed
# copy.
_REPO_ROOT = Path(__file__).resolve().parents[1]

_DOMAIN_MODULE = "post_turn_quality_stop_hook.quality"

#: Modules the quality domain must not reach at import time. ``formatting`` and
#: ``templates`` render payloads; ``jinja2`` is their engine; the remaining
#: entries are adapters and composition roots.
_FORBIDDEN_MODULES = (
    "jinja2",
    "post_turn_quality_stop_hook.formatting",
    "post_turn_quality_stop_hook.git",
    "post_turn_quality_stop_hook.github",
    "post_turn_quality_stop_hook.hook",
    "post_turn_quality_stop_hook.hook_composition",
    "post_turn_quality_stop_hook.process",
    "post_turn_quality_stop_hook.templates",
    "subprocess",
)


def _imported_modules() -> list[str]:
    """Import the quality module in a fresh interpreter and list its modules."""
    script = (
        "import json, sys\n"
        "import post_turn_quality_stop_hook.quality\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    completed = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]  # valid: fixed argv, no shell.
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return typ.cast("list[str]", json.loads(completed.stdout))


@pytest.mark.skipif(
    MUTMUT_INSTRUMENTED,
    reason="mutmut's trampoline imports subprocess in a fresh interpreter",
)
def test_the_quality_domain_imports_without_a_renderer() -> None:
    """Importing the quality domain never loads the formatter or templates."""
    imported = set(_imported_modules())

    assert _DOMAIN_MODULE in imported, (
        "the fresh interpreter must have loaded the quality module"
    )
    reached = sorted(set(_FORBIDDEN_MODULES) & imported)
    assert reached == [], (
        f"the quality domain must not import a renderer, but loaded {reached!r}"
    )
