"""Detect the instrumented package mutmut builds in its ``mutants/`` sandbox.

mutmut rewrites the package ``__init__`` to import its trampoline. Every
interpreter that then imports the package also loads mutmut's machinery, which
allocates memory and imports ``subprocess``. Tests that measure allocation or
inspect a fresh interpreter's imports cannot hold under that instrumentation,
so they skip themselves rather than report a false failure.
"""

from __future__ import annotations

from pathlib import Path

_PACKAGE_INIT = (
    Path(__file__).resolve().parents[1] / "post_turn_quality_stop_hook" / "__init__.py"
)

#: Whether the package under test carries mutmut's trampoline import.
MUTMUT_INSTRUMENTED = "mutmut.mutation.trampoline" in _PACKAGE_INIT.read_text(
    encoding="utf-8"
)
