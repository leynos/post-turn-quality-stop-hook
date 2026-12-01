# Architectural decision record (ADR) 0003: Short-circuit the stop hook after consecutive failures

## Status

Accepted on 2026-11-29. A per-directory consecutive-failure breaker lets the
stop hook stop blocking after `max_consecutive_failures` blocks, and resumes
checking on the following stop.

## Date

2026-11-29.

## Context and problem statement

A blocking stop hook returns the agent to work whenever a quality gate fails.
That is the intended behaviour while a failure is fixable. It is a trap when
the failure is outside the agent's control: a flaky remote, a broken toolchain,
a missing credential, or a gate that needs a human decision. The hook blocks,
the agent retries, the gate fails the same way, and the loop continues until a
person intervenes. Configuration errors and invalid command line arguments are
blocks too, so a broken configuration can reproduce the same loop before any
gate runs.

The hook needs a bounded way to release the agent without discarding the
checks' verdict or hiding the failure. Any such mechanism is bookkeeping on top
of the real decision, so it must never be able to change what the checks report
or crash the hook that reports it.

## Decision drivers

- A stop must never be blocked indefinitely by a failure the agent cannot
  clear.
- The checks' own decision stays authoritative for every stop that runs them;
  the breaker only decides whether to run them.
- The hook runs on every stop, in short-lived processes, and several may run
  in one directory at the same time.
- No configuration is required to get the safety behaviour, and upgrading must
  not surprise a user by disabling a gate permanently.
- Bookkeeping state is machine-local, disposable, and not part of a repository
  or the user's configuration.
- Logs and errors must not disclose the working directory.

## Requirements

### Functional requirements

- Count consecutive blocking outcomes per resolved working directory.
- Once the configured limit is reached, allow the next stop without running
  the checks, and resume checking on the stop after it.
- Reset the count on any passing stop.
- Disable the mechanism with `max_consecutive_failures = 0`.
- Treat configuration errors and invalid command line arguments as blocks.

### Technical requirements

- The breaker must not change the checks' exit code or printed hook JSON while
  it remains enabled and untripped.
- Storage failures must not block a stop.
- Concurrent hook processes in one directory must neither lose blocked counts
  nor both short-circuit the same tripped streak.
- A concurrent read must never observe a partially written record, however
  the write commits. Reads therefore take the same per-streak lock as
  mutations: the zeroing fallback in `erase_streak` writes the existing file in
  place when the directory cannot be modified, and the lock serializes that
  overwrite with readers. The lock cannot undo a write that fails part-way: a
  record left truncated by, for example, a full disk is treated as corrupt and
  counts as no streak.

## Options considered

### Option A: An in-process retry counter in the hook

Count blocks in memory for the lifetime of the process. The hook is a new
process on every stop, so the count would restart at each invocation and never
reach a limit. Rejected.

### Option B: A file per working directory with an atomic commit

Keep one small JSON record per directory, mutate it under an exclusive
operating-system lock, and commit writes through a temporary file and rename.
The count then survives between hook processes and concurrent hooks serialize.

### Option C: A single shared counter file for all directories

One global record would be simpler, but two worktrees that fail for unrelated
reasons would share a count, and a pass in one directory would clear the other.
Rejected.

| Topic              | Option B: per-directory file | Option C: one global file |
| ------------------ | ---------------------------- | ------------------------- |
| Count isolation    | Per worked-in directory      | Shared across all stops   |
| Concurrent writes  | Serialized per streak        | Serialized globally       |
| A pass resets      | Only its own directory       | Every directory           |
| Disclosure of path | Only a hash is stored        | Only a hash is stored     |

_Table 1: Per-directory records isolate unrelated streaks; one global file does
not._

## Decision outcome

Use an opaque per-directory streak key and a file-backed store, with the policy
separated from the adapter.

- **Opaque per-directory streak key.** The streak identity is the SHA-256 of
  the resolved start directory, encoded with the filesystem codec so
  surrogate-escaped bytes from non-UTF-8 POSIX names round-trip. The policy
  sees only a `StreakId`, never a path. The digest is short, separator-free,
  safe in a file name, and safe to log. It is unsalted, so it does not make a
  predictable path secret; it only avoids printing the path directly.
- **State under `XDG_STATE_HOME`.** Records live in
  `${XDG_STATE_HOME:-$HOME/.local/state}/post-turn-quality-stop-hook/failure-streaks/`.
  Deleting the directory changes behaviour, so it is state rather than cache.
  An empty or relative `XDG_STATE_HOME` is ignored, as the XDG Base Directory
  specification requires.
- **Fail-open bookkeeping.** A load failure, including a corrupt record, counts
  as no streak. Failed writes, resets and lock acquisitions are logged, and the
  checks' decision is reported unchanged. A corrupt record is replaced by the
  next increment rather than failing forever.
- **Per-streak operating-system lock.** Each mutating operation, and the reset,
  run under an exclusive lock on a sibling `<id>.lock` file: `fcntl.flock` on
  POSIX, `msvcrt.locking` on Windows. The kernel drops the lock when a process
  exits, so a crash cannot wedge the breaker. The lock covers the store
  operations, not the checks, so concurrent stops still run their checks in
  parallel.
- **Increment-based block recording.** A block records an increment of the
  count stored at that moment, not of the count loaded before the checks ran. A
  pass that lands while another run's checks are in progress therefore restarts
  the count instead of being overwritten by stale history, and overlapping
  blocks each count.
- **Reset before trip.** `reset_if_tripped` checks and clears the count under
  one lock and returns what it cleared. The breaker short-circuits only when
  that reset is recorded, and runs the checks otherwise. Skipping with an
  uncleared count would leave the tripped count in place and skip every later
  stop, disabling the gates permanently. When several hooks load the same
  tripped count, exactly one claims the reset and short-circuits.

## Goals and non-goals

- Goals:
  - Release an agent from a loop it cannot break.
  - Keep the checks' verdict authoritative for every stop that runs them.
  - Share one count safely between concurrent hooks in a directory.
  - Resume checking automatically after a short circuit.
- Non-goals:
  - Deciding which failures are the agent's fault.
  - Replacing a gate's own timeout, retry, or disk-space handling.
  - Reporting metrics or telemetry.

## Known risks and limitations

- Bookkeeping fails open, so a persistent storage failure only disables the
  breaker. It never blocks a stop.
- If a pass cannot be recorded at all, earlier blocks still count and a later
  block can trip the breaker sooner than the consecutive count warrants. No
  writable state exists to tell a later process that the pass happened, so this
  is documented rather than prevented.
- The digest identifies a directory among the records, but a log recipient can
  confirm a guessed path by hashing it and comparing.
- The default limit permits ten consecutive blocks before a short circuit, so a
  genuinely fixable failure is retried ten times first.

## Architectural rationale

The breaker follows the same port-and-adapter split as the
upstream-verification port in [ADR-002](adr-0002-verify-unpushed-upstream.md).
`failure_breaker.py` holds pure policy and the `StreakStore` port;
`streak_store.py` holds the file system, JSON, hashing and locking;
`hook_output.py` adapts the hook's printed JSON; and `hook.main` is the
composition root that reads the environment. The fail-open decision sits in the
policy, not the adapter, so the module that reports a storage failure is not
the one that decides what it means.
