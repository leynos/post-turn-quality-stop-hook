"""Shared helpers for the subprocess test modules.

The module provides ``replace_process_environment``, which replaces the
process environment for a test while preserving ``MUTANT_UNDER_TEST`` so
mutmut still associates the exercised function with the test. The
``test_process_env`` and ``test_process_run`` modules use it for their
direct-caller environment cases.
"""

from __future__ import annotations

import os
import typing as typ

from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    import pytest


def replace_process_environment(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str]
) -> None:
    """Replace the process environment while keeping mutmut's marker visible.

    mutmut decides which instrumented function ran by reading
    ``MUTANT_UNDER_TEST`` at call time. A test that replaces ``os.environ``
    wholesale would hide the marker, so its calls would never be associated
    with the mutant they exercise.
    """
    replacement = dict(environ)
    marker = os.environ.get("MUTANT_UNDER_TEST")
    if marker is not None:
        replacement["MUTANT_UNDER_TEST"] = marker
    monkeypatch.setattr(process_mod.os, "environ", replacement)
