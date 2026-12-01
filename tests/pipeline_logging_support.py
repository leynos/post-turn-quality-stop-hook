"""Shared setup for the decision log's pipeline-seam tests.

Each focused module imports these helpers instead of another test module, so
the gate, quality, repository-fact, and orchestration tests can share one log
builder, one recording observer, and one upstream stub without coupling.
"""

from __future__ import annotations

import json
import typing as typ
from pathlib import Path

import pytest
from decision_log_support import _make_log, _settings
from observer_support import RecordingObserver
from observer_support import no_warnings as _no_warnings
from quality_support import UnusedRepositoryFacts

from post_turn_quality_stop_hook import decision_log as log_mod
from post_turn_quality_stop_hook import upstream_port as upstream_port_mod
from post_turn_quality_stop_hook.driver import BuildDriver
from post_turn_quality_stop_hook.observer import PipelineObserver, observer_for
from post_turn_quality_stop_hook.recording import InvocationLog

if typ.TYPE_CHECKING:
    from post_turn_quality_stop_hook.state import GitFacts

REPO = Path("/fake/repo")

#: Publishes one evaluation makes for two selected targets: the
#: pre-enumeration selection, the enumerated selection before the first command
#: starts, each completed target, and the final selection. This moved with the
#: one-invocation-per-target contract: a group used to publish once, so the
#: two-target run published four times instead of five.
QUALITY_SELECTION_PUBLISHES = 5

#: A source that fails every query. A run with logging disabled must not
#: reach it, so it proves the observation is skipped rather than merely empty.
NO_FACTS_SOURCE = UnusedRepositoryFacts()


def decision_records(state_home: Path) -> list[dict[str, object]]:
    """Read every record from the test's decision-log files."""
    log_dir = log_mod.log_directory(state_home)
    records: list[dict[str, object]] = []
    for path in sorted(log_dir.glob("hook-*.jsonl")):
        records.extend(
            typ.cast("dict[str, object]", json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    return records


def finish_record(state_home: Path) -> dict[str, object]:
    """Return the run's single finish record."""
    return next(
        record
        for record in decision_records(state_home)
        if record["record_type"] == "finish"
    )


def gate_outcomes(finish: dict[str, object]) -> dict[str, str]:
    """Return each gate's recorded outcome from a finish record."""
    return {
        typ.cast("str", gate["gate"]): typ.cast("str", gate["outcome"])
        for gate in typ.cast("list[dict[str, object]]", finish["gates"])
    }


def observer_for_log(tmp_path: Path) -> tuple[log_mod.DecisionLog, PipelineObserver]:
    """Build a decision log and the observer that writes to it."""
    log = _make_log(_settings(tmp_path))
    return log, observer_for(InvocationLog(recorder=log), warn=_no_warnings)


def no_upstream_source(
    _repo: Path, _facts: GitFacts | None, _observer: object
) -> upstream_port_mod.UpstreamHeadSource:
    """Build an upstream port for a run whose gate is disabled."""

    class _Unused:
        """Fail if the pipeline asks this port for a comparison."""

        def refresh_comparison(  # ruff:ignore[no-self-use]  # instance method is the port contract.
            self,
        ) -> upstream_port_mod.UpstreamComparison | None:
            """Fail: a disabled gate must not consult the port."""
            pytest.fail("the upstream port must not be consulted")

    return _Unused()


def events_of(observer: RecordingObserver, name: str) -> list[object]:
    """Return the payloads of every event of one kind."""
    return [payload for kind, payload in observer.events if kind == name]


def telemetry_events(observer: RecordingObserver) -> list[str]:
    """Return the event names of every telemetry record, in order."""
    telemetry = typ.cast(
        "list[tuple[str, dict[str, object]]]",
        events_of(observer, "telemetry"),
    )
    return [event for event, _fields in telemetry]


def make_driver(selection_reason: str = "selected by configuration") -> BuildDriver:
    """Return the Make build driver used by the quality tests."""
    return BuildDriver(
        "make",
        "make",
        "Makefile",
        selection_reason=selection_reason,
    )


def netsuke_driver(selection_reason: str = "selected by configuration") -> BuildDriver:
    """Return the Netsuke build driver used by the generation tests."""
    return BuildDriver(
        "netsuke",
        "netsuke",
        "Netsukefile",
        selection_reason=selection_reason,
    )
