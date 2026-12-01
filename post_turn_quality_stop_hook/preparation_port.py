"""Domain-facing questions preparation asks before the gates decide.

Preparation resolves the worktree root, collects the Git facts the later gates
record, ensures the base ref is resolvable, and computes the merge base. Those
steps need an executable probe, Git plumbing, and a blocking fetch, so they
arrive through this port: the pipeline owns the order and the block reasons,
and the adapter owns every command.

The port is not root-bound, unlike :mod:`.repository_port`. The root it must
answer about is what preparation discovers, so the first questions cannot take
one. Once :meth:`RepositoryPreparation.repository_root` has answered, every
question receives the resolved root as a value, which keeps the pipeline from
choosing a repository on its own.

The base-ref fetch is observed through the boundary the adapter binds, so the
pipeline neither wires a fetch reporter nor names a concrete Git helper. The
factory receives the run's :class:`~.observer.PipelineObserver`, which is the
only observer preparation has; the adapter is responsible for translating it
into the narrower fetch observer the Git plumbing accepts.

Every question returns the Git adapter's own ``(value, HookError | None)``
shape, so a failed step is reported rather than raised and the pipeline turns
it into a fixed blocking reason.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from post_turn_quality_stop_hook.config import Config
    from post_turn_quality_stop_hook.errors import HookError
    from post_turn_quality_stop_hook.observer import PipelineObserver
    from post_turn_quality_stop_hook.state import GitFacts


class RepositoryPreparation(typ.Protocol):
    """The repository questions preparation asks before the gates decide."""

    def git_available(self) -> bool:
        """Return whether the Git executable can be invoked."""
        ...

    def repository_root(self, start_cwd: Path) -> tuple[Path | None, HookError | None]:
        """Return the worktree root containing ``start_cwd``.

        ``None`` with an error describes a directory Git could not resolve; the
        pipeline decides whether that is a quiet stop or a reported block.
        """
        ...

    def collect_facts(self, repo: Path, config: Config) -> GitFacts:
        """Return the best-effort Git facts collected for ``repo``."""
        ...

    def ensure_base_ref(
        self,
        repo: Path,
        base_ref: str,
        *,
        always_fetch: bool,
        primary_remote: str,
    ) -> tuple[bool, HookError | None, bool]:
        """Ensure ``base_ref`` is resolvable, fetching it when asked.

        Returns whether the ref is usable, the failure when it is not, and
        whether a fetch actually ran. A fetch the method runs is reported to
        the run's observer by the adapter.
        """
        ...

    def merge_base(self, repo: Path, ref: str) -> tuple[str | None, HookError | None]:
        """Return the merge base of ``ref`` and the checked-out ``HEAD``."""
        ...


class RepositoryPreparationFactory(typ.Protocol):
    """Build the preparation port for one invocation.

    The observer is required, so a real adapter always has the channel the
    base-ref fetch is reported through and a caller cannot silently drop the
    command it ran. A test supplies a prepared implementation and needs no Git.
    """

    def __call__(self, observer: PipelineObserver) -> RepositoryPreparation:
        """Return preparation bound to ``observer``."""
        ...
