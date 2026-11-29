"""Git adapter for the preparation port.

The pipeline imports only :mod:`.preparation_port`. This module is the one
implementation that reaches the executable probe, ``git.py``, ``git_facts``,
and the fetch-observation adapter, so the orchestrator names no concrete
helper and a test supplies prepared answers instead.

The base-ref fetch is the only preparation step that runs a command a record
should name. The Git plumbing accepts a narrow fetch observer, so this adapter
translates the run's :class:`~.observer.PipelineObserver` into one here rather
than leaving that wiring beside the pipeline's direct calls. Every other method
delegates unchanged, so the port's answer shape is the Git helper's own and no
decision is made in the adapter.
"""

from __future__ import annotations

import dataclasses
import typing as typ

from post_turn_quality_stop_hook import git
from post_turn_quality_stop_hook.fetch_observation import ObserverFetchObserver
from post_turn_quality_stop_hook.git_facts import collect_git_facts
from post_turn_quality_stop_hook.process import is_executable_available

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.config import Config
    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.state import GitFacts


@dataclasses.dataclass(slots=True, frozen=True)
class GitRepositoryPreparation:
    """Answer the preparation port through the Git plumbing.

    Attributes
    ----------
    observer
        Receives the base-ref fetch when one actually runs. It is bound when
        the composition root builds this adapter, so the pipeline never wires
        a fetch reporter to a concrete Git helper.

    """

    observer: PipelineObserver

    def git_available(  # ruff:ignore[no-self-use]  # instance method is the port contract.
        self,
    ) -> bool:
        """Return whether the Git executable can be invoked."""
        return is_executable_available("git")

    def repository_root(  # ruff:ignore[no-self-use]  # instance method is the port contract.
        self,
        start_cwd: Path,
    ) -> tuple[Path | None, HookError | None]:
        """Return the worktree root containing ``start_cwd``."""
        return git.repo_root(start_cwd)

    def collect_facts(  # ruff:ignore[no-self-use]  # instance method is the port contract.
        self, repo: Path, config: Config
    ) -> GitFacts:
        """Return the best-effort Git facts collected for ``repo``."""
        return collect_git_facts(repo, config)

    def ensure_base_ref(
        self,
        repo: Path,
        base_ref: str,
        *,
        always_fetch: bool,
        primary_remote: str,
    ) -> tuple[bool, HookError | None, bool]:
        """Ensure ``base_ref`` is resolvable, fetching it when asked.

        The fetch is reported through the observer this adapter was built
        with, with the exit status the fetch process itself returned.
        """
        return git.ensure_base_ref(
            repo,
            base_ref,
            always_fetch=always_fetch,
            primary_remote=primary_remote,
            observer=ObserverFetchObserver(self.observer),
        )

    def merge_base(  # ruff:ignore[no-self-use]  # instance method is the port contract.
        self,
        repo: Path,
        ref: str,
    ) -> tuple[str | None, HookError | None]:
        """Return the merge base of ``ref`` and the checked-out ``HEAD``."""
        return git.merge_base(repo, ref)
