"""Assertions shared by the Git plumbing tests.

The module provides ``assert_mocked_failure``, which mocks ``git_mod.run``,
invokes a supplied query callable, and asserts that it reports the expected
``HookError`` operation and message. The Git plumbing test modules
``test_git``, ``test_git_config``, ``test_git_history``,
``test_git_merge_base``, ``test_git_queries`` and ``test_git_worktree`` use
it for their exact failure-message cases.
"""

from __future__ import annotations

import typing as typ
from unittest import mock

import pytest

from post_turn_quality_stop_hook import git as git_mod
from post_turn_quality_stop_hook.errors import HookError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def assert_mocked_failure(
    call: cabc.Callable[[], tuple[object, object]],
    answer: object,
    operation: str,
    message: str,
) -> None:
    """Run ``call`` against a mocked ``run`` and assert the exact failure.

    ``answer`` is either one completed process, a list of completed processes
    supplying one answer per call, or an exception to raise. A list lets a
    query fail after an earlier command succeeded.
    """
    if isinstance(answer, (BaseException, list)):
        patcher = mock.patch.object(git_mod, "run", side_effect=answer)
    else:
        patcher = mock.patch.object(git_mod, "run", return_value=answer)
    with patcher:
        value, err = call()
    if value is not None:
        pytest.fail(f"a failed query must return no value, got {value!r}")
    if not isinstance(err, HookError):
        pytest.fail(f"a failed query must report a HookError, got {err!r}")
    if (err.operation, err.message) != (operation, message):
        pytest.fail(f"expected {operation!r}: {message!r}, got {err!r}")
