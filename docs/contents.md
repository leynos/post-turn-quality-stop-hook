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
  disk-space guard, plain captured output, and escape-sequence removal.

## Design and decisions

- [ADR-001: Four-tier Python linting](adrs/adr-0001-four-tier-python-linting.md)
  - accepted decision for the four distinct tiers: Ruff formatting, Ruff static
  linting, `ty` type checking, and Skylos production dead-code detection.
- [ADR-002: Verify the unpushed upstream head](adrs/adr-0002-verify-unpushed-upstream.md)
  - accepted decision to refresh the configured upstream into a private ref
  before comparing `HEAD`, failing open when the remote cannot be verified.
- [ADR-003: Short-circuit the stop hook after consecutive failures](adrs/adr-0003-consecutive-failure-breaker.md)
  - accepted decision for the per-directory consecutive-failure breaker, its
    opaque streak key, `XDG_STATE_HOME` state, fail-open bookkeeping and reset
    before trip.
