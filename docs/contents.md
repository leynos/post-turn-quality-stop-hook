# Documentation contents

This index lists the long-lived documentation for post-turn-quality-stop-hook.

## Documentation index

- [Developers' guide](developers-guide.md) - local development, quality gates,
  test strategy, and tool bootstrapping.
- [Users' guide](users-guide.md) - hook installation, configuration, and
  runtime behaviour.
- [Documentation style guide](documentation-style-guide.md) - prose, Markdown,
  and architectural decision record conventions.
- [Failure breaker design](adrs/adr-0003-consecutive-failure-breaker.md) - the
  design decisions behind the consecutive-failure breaker. There is no separate
  stop-hook design document yet;
  [ADR-001](adrs/adr-0001-four-tier-python-linting.md) and
  [ADR-002](adrs/adr-0002-verify-unpushed-upstream.md) cover the linting and
  upstream-verification decisions.
- [Scripting standards](scripting-standards.md) - helper-script design and
  command-execution expectations.

## Migration notes

- [Migrating to 0.2.0](migrations/0.2.0.md) - quality-gate configuration,
  disk-space guard, plain captured output, escape-sequence removal, and the
  default-enabled decision log with its opt-out and retention.

## Design and decisions

- [ADR-001: Four-tier Python linting](adrs/adr-0001-four-tier-python-linting.md)
  - accepted decision for the four distinct tiers: Ruff formatting, Ruff static
  linting, `ty` type checking, and Skylos production dead-code detection.
- [ADR-002: Verify the unpushed upstream head](adrs/adr-0002-verify-unpushed-upstream.md)
  - accepted decision to refresh the configured upstream into a private ref
  before comparing `HEAD`, failing open when the remote cannot be verified.
- [ADR-003: Per-invocation decision log](adrs/adr-003-per-invocation-decision-log.md)
  - accepted decision to append the JSON Lines records of one invocation (a
  `start`, any `progress` records, and the expected `finish`) under the XDG
  state directory, enabled by default and refused where a worktree could report
  the file. A killed run or a failed write can leave a `start` with no
  `finish`, which is how the log marks an interrupted run.
- [ADR-004: Repository-operations port](adrs/adr-004-repository-operations-port.md)
  - accepted decision to ask a root-bound `RepositoryOperations` port which
  paths changed and whether work is uncommitted, so preparation and the
  uncommitted-changes gate receive no storage location to exclude; the other
  branch-state gates keep their root-bound `BranchState` interface, which binds
  the repository at construction and takes no path per call.
- [ADR-003: Short-circuit the stop hook after consecutive failures](adrs/adr-0003-consecutive-failure-breaker.md)
  - accepted decision for the per-directory consecutive-failure breaker, its
    opaque streak key, `XDG_STATE_HOME` state, fail-open bookkeeping and reset
    before trip.
