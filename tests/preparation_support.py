"""Prepared ports for preparation and branch-gate unit tests.

Preparation asks about the executable, the worktree root, the Git facts, the
base ref, and the merge base. Those arrive through
``post_turn_quality_stop_hook.preparation_port.RepositoryPreparation``, so a
test supplies this double and never patches a Git import or starts a command.
The same module holds the factory that serves it, so a pipeline test states the
answers once and gets them for the run it drives.
"""

from __future__ import annotations

import typing as typ

from post_turn_quality_stop_hook.state import GitFacts

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.config import Config
    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.preparation_port import RepositoryPreparation

#: Facts a prepared run reports unless a test states its own.
GIT_FACTS = GitFacts(
    primary_remote="origin",
    upstream_ref="origin/feature",
    pr_base_local_ref=None,
    local_base_commit=None,
    three_way_merge_is_configured=False,
)


class FakePreparation:
    """Answer the preparation port from prepared values.

    Every answer is an attribute so a test states only what it cares about.
    ``calls`` names each question asked, which is how a test proves an avoided
    step, such as a merge base after a failed fetch, was never consulted.
    """

    def __init__(  # ruff:ignore[too-many-parameters]  # each prepared answer is an independent input.
        self,
        *,
        git_present: bool = True,
        root: Path | None = None,
        root_error: HookError | None = None,
        facts: GitFacts | None = None,
        base_ok: bool = True,
        base_error: HookError | None = None,
        fetched: bool = False,
        base_commit: str | None = "abc123",
        merge_error: HookError | None = None,
    ) -> None:
        """Store the answers and start the question log empty."""
        self.git_present = git_present
        self.root = root
        self.root_error = root_error
        self.facts = GIT_FACTS if facts is None else facts
        self.base_ok = base_ok
        self.base_error = base_error
        self.fetched = fetched
        self.base_commit = base_commit
        self.merge_error = merge_error
        self.calls: list[str] = []
        self.remote_names: list[str] = []
        self.always_fetch_values: list[bool] = []
        self.base_refs: list[str] = []
        self.merge_refs: list[str] = []
        self.roots_asked: list[Path] = []
        self.start_dirs: list[Path] = []
        self.fact_repos: list[Path] = []
        self.fact_configs: list[Config] = []

    def git_available(self) -> bool:
        """Return the prepared executable answer."""
        self.calls.append("git_available")
        return self.git_present

    def repository_root(self, start_cwd: Path) -> tuple[Path | None, HookError | None]:
        """Return the prepared root, defaulting to the start directory.

        An error answer is returned verbatim, including with ``root`` left
        unset: preparation must be able to see "Git resolved no root".
        """
        self.calls.append("repository_root")
        self.start_dirs.append(start_cwd)
        if self.root_error is not None:
            return self.root, self.root_error
        return (start_cwd if self.root is None else self.root), None

    def collect_facts(self, repo: Path, config: Config) -> GitFacts:
        """Return the prepared facts and record the root and configuration."""
        self.calls.append("collect_facts")
        self.fact_repos.append(repo)
        self.fact_configs.append(config)
        return self.facts

    def ensure_base_ref(
        self,
        repo: Path,
        base_ref: str,
        *,
        always_fetch: bool,
        primary_remote: str,
    ) -> tuple[bool, HookError | None, bool]:
        """Return the prepared base-ref answer and record the request."""
        self.calls.append("ensure_base_ref")
        self.remote_names.append(primary_remote)
        self.always_fetch_values.append(always_fetch)
        self.base_refs.append(base_ref)
        self.roots_asked.append(repo)
        return self.base_ok, self.base_error, self.fetched

    def merge_base(self, repo: Path, ref: str) -> tuple[str | None, HookError | None]:
        """Return the prepared merge base and record the request."""
        self.calls.append("merge_base")
        self.merge_refs.append(ref)
        self.roots_asked.append(repo)
        return self.base_commit, self.merge_error


class ScriptedPreparationFactory:
    """Serve one prepared port per invocation and record the observers.

    The pipeline builds preparation once per run and passes it to that run's
    preparation steps. ``observers`` proves the run's own observer reached the
    factory, so a fetch it performs is reported to the record the caller reads.
    """

    def __init__(self, preparation: RepositoryPreparation) -> None:
        """Serve ``preparation`` for every invocation."""
        self._preparation = preparation
        self.observers: list[PipelineObserver] = []

    def __call__(self, observer: PipelineObserver) -> RepositoryPreparation:
        """Record the observer and return the prepared port."""
        self.observers.append(observer)
        return self._preparation


def preparation_factory(
    preparation: RepositoryPreparation,
) -> ScriptedPreparationFactory:
    """Return a factory that serves ``preparation`` and records its observers."""
    return ScriptedPreparationFactory(preparation)
