# post-turn-quality-stop-hook developers' guide

This guide is written for maintainers of `post-turn-quality-stop-hook`. It
covers the architecture, development workflow, and test strategy for the
package. Two records explain the decisions a maintainer is most likely to
question: [ADR-003](adrs/adr-003-per-invocation-decision-log.md) for the
durable per-invocation decision log and
[ADR-004](adrs/adr-004-repository-operations-port.md) for the
repository-operations port.

## Architecture

The package exposes one console script:

```toml
[project.scripts]
post-turn-quality-stop-hook = "post_turn_quality_stop_hook.hook:main"
```

The entry point lives in `post_turn_quality_stop_hook/hook.py`; orchestration
lives in `post_turn_quality_stop_hook/pipeline.py`. The hook is organized as a
small pipeline:

1. Parse CLI arguments. An invalid command line is printed before any log work
   and returns `0`, so the response never waits on the log's Git queries.
2. Create the per-invocation decision log and install its signal handlers, then
   write its `start` record. The start record is delivered with catchable
   signals held, and a terminal record always delivers an undelivered start
   first, so a `finish` never precedes its start. All of this runs before the
   hook input, the repository, or the configuration is read.
3. Read hook input and load the configuration, then apply the configured log
   opt-out or retention window and resolve the remaining environment values.
   The remaining steps run behind the per-directory consecutive-failure breaker
   in `post_turn_quality_stop_hook/failure_breaker.py`, which allows the stop
   instead of re-blocking once the same failure has repeated.
4. Resolve the repository root from the hook working directory.
5. Measure free space on the repository and temporary volumes, and allow the
   stop without blocking when either is below the configured floor.
6. Collect best-effort Git facts, including primary remote, upstream ref,
   configured upstream remote and fully qualified merge ref, and merge-conflict
   style.
7. Ensure the configured base ref is resolvable.
8. Compute the merge base with `HEAD`, then the changed files from it.
9. Derive the change categories and the targets they request from the changed
   files.
10. Select a build driver only when targets are requested. In automatic driver
    mode, skip repository quality targets when neither `Netsukefile` nor
    `Makefile` exists.
11. Enumerate the selected driver's declared targets and resolve the requested
    targets into the present, skipped, and grouped lists.
12. Run available quality targets and emit a Claude Code blocking response on
    failure, or allow the stop when every failure is disk exhaustion.
13. Run branch-state gates for uncommitted changes, unpushed commits, protected
    branch commit and push avoidance, and PR rebase requirements.

`pipeline.py` orchestrates these modules; none of them holds the decision log
or writes standard output on its own:

- `quality_targets.py` detects change categories, reads the driver's declared
  targets through the stage's enumerator, and resolves the requested targets
  into the present, skipped, and grouped lists. `select_categories` expands the
  code and Markdown groups once and stores both on the selection; the combined
  request list is their order-preserving deduplication. Enumeration filters
  those stored groups rather than expanding the category lists again. A
  selection a caller constructs directly without the groups keeps the old
  behaviour: enumeration expands each group once as its fallback. The public
  `targets_for_categories` and `select_targets` rules are unchanged.
  `quality_execution.py` runs those groups through the stage's command runner.
  `quality_stage.py` holds the ports and limits both units share, and
  `quality.py` composes them into an evaluation and reports the selection
  through `PipelineObserver`. The stage selects no driver, builds no gate
  decision, renders no block, and holds no logger of its own: even the
  target-enumeration warning goes through `observation.py`. Its build-target
  runner and target enumerator are keyword-only ports, so a unit test decides
  the gate from prepared answers without a subprocess.
- `branch_gates.py` owns the branch-state and pull-request rebase decisions. It
  imports no adapter: the Git questions arrive through the `BranchState` and
  `RepositoryOperations` ports, the pull-request lookup and build-target reader
  arrive as callables, and a block names the template and domain facts it would
  render. It returns `BranchStateGateDecision` values, renders no payload, and
  writes nothing, so a prepared port exercises a decision directly. The one
  command step, `refresh_upstream_head`, collects the comparison the unpushed
  gate decides from.
- `pipeline.py` owns preparation, driver selection, the order the gates run in,
  and the emission that follows each decision. Preparation's executable probe,
  root discovery, fact collection, base-ref fetch, and merge base arrive
  through the `RepositoryPreparation` port, whose factory receives the run's
  observer so the base-ref fetch is recorded by the adapter. The gate ports
  arrive as a factory bound to the resolved root, and the pipeline binds the
  target reader's repository and driver there. It also wires the concrete
  runner and enumerator. Every function that reports takes the run's observer
  as a required argument, so no caller silently drops an outcome.
- `observation.py` is the pipeline's reporting seam. It turns a gate decision,
  a quality outcome, a stage boundary, a command, or a fixed warning into
  observer events and bounded telemetry, and it holds no logger:
  `PipelineObserver` is the pipeline's only telemetry channel. The pipeline
  itself makes no direct observer call, so adding, removing, or reordering a
  gate cannot change how an event is recorded.
- `formatting.py` renders blocking reasons without writing a stream, including
  the rebase and uncommitted blocks a gate names by template and the unpushed
  block with the upstream label its message names. `output.py` owns the JSON
  shape: `emit_blocking_decision` is the one serializer and writer, so the
  config-error and early-CLI blocks do not assemble a payload in `hook.py`.
- `repository_facts.py` observes the best-effort repository facts the durable
  record keeps, and withholds the unpushed count unless the checkout still
  names the branch and commit the record reports. Every query through the
  `RepositoryFactsSource` port reports its value together with a `HookError`,
  matching the branch-state port; a failed fact is withheld and the record
  names one bounded failure, so a Git diagnostic never reaches it.
  `repository_facts_git.py` is the Git adapter the entry point supplies.
- `hook_composition.py` owns the decision-log lifecycle for one invocation, and
  its `ProcessSnapshot` reads the process environment, home and working
  directory exactly once. The start directory and configuration discovery are
  resolved from that snapshot, so a mid-run change cannot split one
  invocation's settings and no later unit reads `Path.cwd()`, `os.environ`, or
  the live home again. A relative `CLAUDE_PROJECT_DIR` is anchored to the
  snapshot's working directory, and the payload-free fallback is resolved once
  before standard input is read, so the start record, the configuration load,
  and the pipeline all use one directory. The run installs its signal handlers
  and only then delivers the `start` record; installation and start delivery
  share the cleanup boundary, so an interruption during either restores the
  caller's handlers, and each handler's restoration entry is recorded before
  the replacement is installed. The run's `recorder` accessor returns nothing
  once a configuration opt-out has written its terminal record, so the pipeline
  selects `NullObserver` and stops querying for facts it could not write.

  Retention is applied only when a configuration was actually loaded. A
  directory outside every repository yields no configuration file at all, which
  is distinct from a loaded default, so pruning is skipped there rather than
  applied from the startup window; the user's XDG retention setting was never
  read, and the startup default could delete a daily file it asked the hook to
  keep. The time source `main` reads its start timestamp from is passed to the
  log as well, so the run's duration is measured on one clock.
- `recording.py` defines `InvocationLog`, the recorder the run hands to the
  pipeline, and `DecisionRecorder`, the protocol a recorder satisfies, so
  record collection never depends on where records are stored.
- `fetch_observation.py` adapts the pipeline observer to the Git helpers'
  fetch-observer protocol, so an actual `git fetch` is recorded as a blocking
  command.
- `observer.py` defines `PipelineObserver`, which the orchestration boundary
  builds once and passes to every other unit. It carries both the domain events
  a decision depends on and the bounded operator telemetry (`gate_telemetry`,
  `warning`). Neither implementation writes a stream itself: `NullObserver` and
  `RecorderObserver` receive the `warn` callable the entry point binds, so a
  run with logging disabled reports a warning exactly as a recording run does.
- `diagnostics.py` holds `warn`, the one best-effort standard-error write, so a
  missing or broken stream costs a warning rather than the JSON decision.
- `process.py` supervises subprocesses, and its `LaunchedProcess` result keeps
  whether a command actually started apart from the status it returned. The
  environment builder never reads the live process: a caller supplies the
  environment it captured, and tool directories are added beneath the `HOME`
  that environment names, or not at all when it names none. `run()` resolves
  the process environment once, at its own boundary, for a direct caller that
  supplied no snapshot. The PATH enrichment itself is memoized by a private
  `_enriched_path` keyed on the raw `PATH` and home, because the same answer is
  needed for every subprocess and the tool directories cannot change during one
  invocation. `tests/conftest.py` clears that cache before and after every
  test, so a test that creates a tool directory cannot see a neighbour's probe.
- `capture.py` drains a build command's two streams on their own threads and
  retains only the window `execution.truncate` reads. The accumulator keeps the
  full text until it exceeds twice the configured limit, then the first and last
  `max_chars` characters. That window is not the full text, but truncating it
  produces exactly the result of truncating the full text; ANSI stripping
  happens before the window, so escape sequences cannot consume the budget. The
  stripper releases text after a complete sequence and holds only an incomplete
  suffix, capped so a malformed stream cannot grow without bound. Candidate
  evidence lines and their surrounding context are retained in a separate
  bounded buffer, so a disk-exhaustion report in the dropped middle still
  classifies the failure. A candidate the classifier accepts as genuine
  exhaustion or watch-limit evidence enters a protected first-and-last group
  with its preceding and following context, so an early report survives a later
  flood of candidates that expectation rules reject while a pytest separator or
  marker can still exclude an indented source line. The pending group itself is
  capped, so a child that repeats a strong report forever still costs a fixed
  amount. Traceback state is tracked as lines stream, and an oversized line is
  segmented with an overlap rather than discarded. Each continuation segment
  carries the line's original prefix and, once an expectation or source marker
  has appeared anywhere on the line, an explicit expectation marker. A line
  carrying an escape sequence is tested in both its raw and ANSI-stripped
  forms, because an escape inside the phrase splits the raw match. Git and
  other parsing consumers keep `process.run`'s full capture;
  `execution.run_build_targets` and the Netsuke target reader use the bounded
  runner.
- `git.py` reads repository state and performs fetch and ref operations, and
  its `FetchObserver` protocol lets a caller observe only fetches that really
  start. `head_commit` reads the commit a record reports. The location split
  answers the questions the decision log asks before writing or deleting a file:
  `git_location_paths.py` holds the path arithmetic and the rules that decide
  which worktree a path belongs to, `git_location_query.py` runs the Git
  commands from one environment snapshot and one injected runner, and
  `git_location.py` composes both into the tri-state ownership answers. The
  index queries clear the inherited `GIT_INDEX_FILE` and `GIT_COMMON_DIR`, so a
  foreign index, shared configuration, or `info/exclude` cannot answer for the
  pinned worktree, and the tracked-file query also clears
  `GIT_LITERAL_PATHSPECS`: the query writes its own `:(literal)` magic, which
  that global switch would turn into part of the file name. Every location
  command is bounded by a module timeout, and a timed-out command is an unknown
  answer the write policy refuses. The reported worktree path loses only Git's
  terminating newline, so a checkout whose name ends in a space keeps the
  identity Git reported.
- `state.py` carries the blocking decision, the domain facts a gate reads, the
  frozen quality reporting snapshot and the immutable stage results;
  `PreparationBlock.reason` is the fixed, output-free explanation its block
  records, which keeps a failure's message out of the durable log.
- `decision_log/composition.py` is the one named place that binds the real Git
  location queries to the decision-log adapters, so no constructor holds a
  silent Git default. `location_queries` builds the adapter from an explicit
  environment snapshot, and the `default_jsonl_sink` factories bind it together
  with the system clock and the standard-error writer the sink requires. Its
  `default_jsonl_sink_for` factory is what a composition root uses to build the
  sink a log writes through.
- `decision_log/adapters.py` exports the adapter-facing names
  (`JsonlRecordSink`, `LockedJsonlAppender`, `MeasuredRecordSink`,
  `SignalGuard`, `SystemClock`, `default_jsonl_sink`, `default_jsonl_sink_for`,
  `prune_old_logs`, `prune_with_defaults`). `decision_log/__init__.py` exports
  only the domain-facing names, so importing a domain unit loads no Git query,
  process clock, or filesystem adapter. `settings_from_env` and `log_directory`
  stay domain-facing because they are pure translations over the caller's
  environment snapshot, home, and path values.
- `decision_log/sink.py` appends and prunes validated records and keeps no
  telemetry. It returns the lock wait an append incurred and lets a storage
  failure escape. `decision_log/telemetry.py` is the `MeasuredRecordSink`
  wrapper that times and counts those calls, so either the storage unit or the
  measurement can be substituted without the other. Retention scheduling stays
  in `decision_log/schedule.py`, which asks the wrapper to prune once the
  configured window is known.
- `decision_log/clock.py` supplies `Clock` and `SystemClock`, the time source
  stage and record timings are measured with.
- `decision_log/constants.py` holds the schema version, file naming, record
  types, gate order, and the size bounds every record respects.
- `decision_log/records.py` defines the record shapes and the recorder and sink
  protocols, and bounds the free-text and payload-derived values a record may
  carry.
- `decision_log/stats.py` accumulates bounded storage timings and failure
  categories, so an operator can tell a slow or contended log from a failing
  one. It is a plain collector: the measurement wrapper feeds it and
  `DecisionLog` reads it, so no storage unit owns it.

The decision log has two configuration keys, `log_enabled` (a TOML boolean,
default `true`) and `log_retention_days` (a non-negative integer, default `14`).
[The users' guide](users-guide.md) documents their behaviour, including the
environment overrides and retention rules.

### Unpushed-upstream verification

The unpushed-commits gate must compare `HEAD` with the remote's actual head,
not with the local remote-tracking ref, because `git push <url>` moves the
remote branch without updating `refs/remotes/<remote>/<branch>`. The pipeline
splits that work into a command step and a pure decision function:

- `upstream_port.py` holds the domain-facing types: the `UpstreamHeadSource`
  protocol and its `UpstreamComparison` value object. Its single method,
  `refresh_comparison`, is the only call that performs transport work; the gate
  reads the returned fields and nothing else. The module imports no Git,
  process, subprocess, or redaction module, so the decision path cannot reach
  transport code through it.
- `upstream.py` holds the Git adapter, `GitUpstreamHeadSource`. It reads the
  upstream from `GitFacts`, resolves whether that upstream is a remote name, a
  URL, or the local `"."` remote, fetches the configured branch with
  `fetch_upstream_head`, and compares the fetched head with `HEAD` using
  `has_unpushed_commits`. It returns the comparison through the port.
- `refresh_upstream_head` in `branch_gates.py` is the command step. It settles
  the preflight outcomes and asks the injected port for a comparison, logging a
  failed one. It returns either a terminal gate decision or an
  `UpstreamComparison`. The gate module imports no adapter; `hook.main` is the
  composition root and supplies an `UpstreamSourceFactory`, which
  `run_stop_checks` calls before `run_branch_state_gates`. A caller can
  therefore substitute another port without the decision path importing the Git
  adapter.
- `unpushed_commits_gate` decides only from the collected `UpstreamComparison`
  or terminal decision. It performs no network access, writes no refs, renders
  nothing, and logs nothing, so a prepared comparison can exercise the block
  and fail-open paths directly. `formatting.unpushed_blocking_decision` renders
  the decision after the gate has decided to block, and `run_stop_checks` emits
  it through the output adapter; `formatting.upstream_label` is the
  presentation rule that turns the comparison's fields into the displayed
  target.
- `resolve_upstream` in `git.py` reads `branch.<name>.remote` and the first
  `branch.<name>.merge` value. `@{u}` cannot represent a URL-valued remote, and
  Git's `--get` returns the last merge value while `@{u}` uses the first.

`fetch_upstream_head` in `upstream.py` fetches the fully qualified source ref
into a unique private ref under `refs/post-turn-quality/fetch/`, then reads
that ref with `git rev-parse --verify <ref>^{commit}`. The private ref isolates
the result from a concurrent fetch that replaces the shared `FETCH_HEAD`, and
the fully qualified source avoids resolving a same-named tag instead of the
branch. The fetch passes `--no-write-fetch-head`, so the shared file keeps
whatever the developer's own commands left there, and `--refmap=`, so the
explicit destination ref is the only mapping Git applies. Without the cleared
refmap, a verification fetch could advance `refs/remotes/<remote>/<branch>` and
silently reset the expected value for a later `git push --force-with-lease`.
`--no-recurse-submodules` keeps the result dependent only on the superproject
head the gate compares.

The temporary ref is deleted in a `finally` block with a bounded timeout, so a
stalled `reference-transaction` hook cannot hang the stop hook. Deletion is
best effort: a repository hook may reject it. The return code is checked and a
failure is logged with the ref name and a redacted reason, because every later
run uses a fresh ref and would never retry the cleanup. A failed deletion does
not invalidate a comparison that already succeeded. The ref-name factory and
command runner are injectable for tests.

The adapter reads the checkout branch and HEAD either side of the fetch. If the
branch has changed since `GitFacts` was collected, or HEAD moved while the
fetch ran, the comparison is abandoned with an error instead of comparing one
branch's commits against another branch's upstream. That path fails open, like
any other unverifiable comparison. Fact collection snapshots the branch before
it reads the upstream, so a checkout that moves in between leaves the older
branch in the facts and the adapter's liveness check turns that staleness into
a refusal.

When resolution or the fetch fails, the gate fails open with a warning instead
of blocking on unverified data. Diagnostics are redacted before they are
logged; a configured URL that cannot be rendered safely is replaced by the
branch name alone, so a malformed credential-bearing value cannot reach a
payload or a log line. The same rule covers a Git remote-helper address such as
`https::<url>` or `ext::<command>`: the address is free-form and may itself
carry a URL, so it is redacted as a whole and withheld when any `@` remains.
Ordinary remote names, local paths, and scp-style addresses are unchanged.

The protected-upstream skip is read from the same snapshot as the comparison.
It therefore applies only while `GitFacts.branch` still names the checked-out
branch: a checkout that moved since collection would otherwise let another
branch's protected upstream suppress this branch's gate, so the gate compares
instead of skipping. The live local protected-branch check is unchanged.

The pull-request gate captures the checked-out branch and commit when it looks
the pull request up. The merge base is computed against that commit rather than
live `HEAD`, and a pass or block is reported only while the captured branch and
commit are still checked out; a checkout that moves during the check records a
`skip` with a fixed reason instead. Reading the build targets for the rebase
hint runs a command, so the captured checkout is compared again before a block
is returned, and a worktree that moved during that read is a skip too.

Both sides of the base comparison name the base commit the pull-request lookup
reported, never the mutable `refs/remotes/<remote>/<branch>` the fetch
advances. Comparing a fetch-moved tracking ref with the reported base could
otherwise record a verified `pass` for a branch that does not contain the base
the pull request is actually based on. The fetch still runs, because it is what
brings the reported commit into the local object database; a commit that cannot
be resolved is an undetermined comparison, not a pass.

The `unpushed_commits_refresh_upstream` setting turns the network refresh off.
The two upstream kinds then behave differently:

- A `"."` remote names a local branch. It is already authoritative and is
  compared against the configured merge ref with or without refresh enabled; no
  fetch is attempted either way.
- Any other upstream is compared against its local remote-tracking ref. That
  ref can be stale after an explicit-URL push. If no local ref exists, as when
  `branch.<name>.remote` is a URL that was never fetched, the gate passes with
  a warning rather than guessing a comparison.

### Branch-gate ports

The branch-state and pull-request rebase gates decide from three injected
adapters, all bound once at the composition edge:

- `branch_state_port.py` declares the `BranchState` protocol: the current
  branch, `HEAD`, `ensure_remote_branch_ref`, `merge_base`, `is_ancestor`, and
  `remote_url`. Each method returns the Git helper's own `(value, HookError)`
  answer, so the gate reads a value and never imports the adapter. Working-tree
  dirtiness is asked through `RepositoryOperations` instead; see the
  repository-operations port section below.
- `branch_state_git.py` implements that protocol by delegating to `git.py`.
  Like `RepositoryOperations`, it binds the resolved root when it is
  constructed, so no gate function receives or passes a repository path.
  `hook.main` supplies `_branch_gate_ports_factory`, which `run_stop_checks`
  calls once preparation has resolved the root, and the resulting
  `BranchGatePorts` is forwarded to the gates.
- The pull-request lookup arrives as a `PullRequestLookup` callable whose
  timeout is bound where the configuration is authoritative, so the gate never
  reads `github_timeout_seconds`. `pull_request.py` holds the
  `PullRequestSummary` value; `github.py` implements the lookup and re-exports
  the value for its own callers.
- The build-target reader arrives as a `BuildTargetEnumerator` callable that
  returns the declared targets or the failure. `pipeline.pr_rebase_gate` binds
  the repository and Make driver before calling the gate, so `branch_gates.py`
  imports neither `driver.py` nor a target enumeration, and the typecheck hint
  and its warning stay derived from one read.

`upstream_label.py` holds the display rule the unpushed warning and payload
share, so the gate does not import `formatting.py`. A block carries a
`BlockPayload` of template name and domain facts;
`formatting.decision_blocking` renders it into a `BlockingDecision`, and
`run_stop_checks` emits that decision through `output.emit_blocking_decision`.
`tests/test_branch_gate_boundaries.py` proves in a fresh interpreter that
importing the gate module loads no Git, GitHub, driver, formatting, template or
subprocess module.

### Repository-operations port

Preparation and the uncommitted-changes gate ask about the repository through
`repository_port.py`, not through `git.py`:

- `RepositoryOperations` declares three root-bound questions:
  `changed_paths_since(base_commit)`, `has_uncommitted_work()`, and
  `current_branch()`. Each returns the adapter's `(value, HookError | None)`
  shape, so a failure is reported rather than raised. `False` is a definite
  "clean"; `None` with an error means the question could not be answered, and a
  caller must not treat the two alike.
- `repository_git.py` implements the port by delegating to `git.py`, with the
  repository root bound when the adapter is constructed. `hook.main` passes
  `GitRepositoryOperations` as the `RepositoryOperationsFactory` that
  `run_stop_checks` forwards to preparation and the gate phase. The methods
  therefore take no repository path, and the uncommitted-changes gate never
  sees one. `BranchState` uses the same root-bound style; see the branch-gate
  ports section above.

Changed paths are sorted and deduplicated and cover staged, unstaged, and
non-ignored untracked files. The port deliberately accepts no path to exclude,
so the uncommitted-changes gate cannot learn where the decision log is stored.
The log's location rules already guarantee that a live log is outside every
worktree or ignored there
([ADR-003](adrs/adr-003-per-invocation-decision-log.md)), so no exclusion
parameter is needed. An adapter that later needs to omit a path can do so
without changing the port, and no gate has to know the path exists.

The changed-path answer carries the untracked subset as well as the union.
`git.discover_changed_files` returns a frozen `ChangedFiles`, the adapter
forwards the pair as `ChangedPaths`, and preparation stores the untracked list
on `HookState`. `run_quality_checks_if_needed` returns the updated `HookState`
when checks pass; its `worktree_may_have_changed` flag covers a launched build
recipe and a launched Netsuke `generate` enumeration. When it is false, the
uncommitted gate receives the preparation snapshot and
`git.has_uncommitted_changes` answers the untracked question from it instead of
running another `ls-files`. A launched command withholds the snapshot, because
it may have created or removed a worktree file, so the gate asks the live
worktree. The two quiet diffs still run first and short-circuit on dirtiness,
and a diff failure remains the unknown answer rather than a definite clean. The
reuse assumes no external process creates a file between preparation and the
gate; that is the performance trade-off the issue requested in place of the
duplicate query.

`tests/test_repository_port.py` checks delegation, bound-root arguments, and
error pass-through against a real feature-branch checkout. The gate and
pipeline tests inject `FakeRepositoryOperations`, so a policy test decides from
prepared answers and can prove an avoided query — for example, that a protected
branch is never asked about dirtiness — from the recorded call list.
[ADR-004](adrs/adr-004-repository-operations-port.md) records the decision.

### Preparation port

Preparation needs four questions that are not the repository-operations port's
job, because they either precede the root or describe the run rather than the
checkout:

- `preparation_port.py` declares `RepositoryPreparation`: whether Git is
  executable, which worktree contains a start directory, the best-effort Git
  facts, the base-ref check, and the merge base. The free-space probe is not
  part of it: it is a pipeline step between root discovery and fact collection,
  so a test can replace it with the `TempFilesystem` port. It is process-bound
  rather than root-bound, because the root it must answer about is what it
  discovers; after discovery every question receives that resolved root as a
  value. The `RepositoryPreparationFactory` takes the run's `PipelineObserver`,
  so the adapter, not the pipeline, wires the fetch reporter the base-ref fetch
  reports through.
- `preparation_git.py` implements the port with
  `process.is_executable_available`, `git.py`, `git_facts.py`, and
  `fetch_observation.py`. `hook.main` supplies `GitRepositoryPreparation` as
  the factory `run_stop_checks` calls once it has built the run's observer.
- `GitFacts` lives in `state.py` rather than `git_facts.py`, so the pipeline
  and the gates can name the value without importing the module that collects
  it with Git.

`tests/test_pipeline.py` proves the pipeline imports only the ports, never a
concrete Git or process adapter, and `tests/preparation_support.py` supplies
the prepared answers the pipeline tests use.

### Disk-space guard

A full disk makes every gate fail identically, and no agent action can free
space, so the hook must allow the stop rather than re-prompt the agent. The
work splits across `disk_space.py`, `disk_probe.py`, `exhaustion.py`,
`execution.py`, `failure_policy.py`, and `pipeline.py`.

`disk_space.py` is pure policy: `LowSpace`, `FreeSpacePolicy`, and
mebibyte-to-byte conversion. It performs no filesystem access, environment
reads, or output parsing. Byte rendering lives in `formatting.py`, and the
output classifier lives in `exhaustion.py`.

`disk_probe.py` is the adapter side. `resolve_temp_dirs` is a pure environment
query: it returns the directories named by `CLAUDE_CODE_TMPDIR` and `TMPDIR`,
deduplicated and kept byte for byte, and touches no filesystem. The write probe
is a separate, explicitly fallible function: `probe_temp_dir` creates and
writes a one-byte file and returns a `TempDirProbe` whose outcome is `usable`,
`full` (`ENOSPC`), or `unusable` with the error. `probe_conventional_temp_dirs`
uses that probe to choose the fallback a build would select, in `TEMP`, `TMP`,
then platform order, anchoring relative values to the build working directory.
It returns a `TempDirSelection` with both the volumes to measure and every
probe error, rather than logging them internally. It skips an inaccessible
candidate, returns every full candidate it meets together with the first
selectable one (the build's effective fallback), and returns the full and
cleanup-rejected candidates alone when none is selectable. A candidate whose
write succeeded but whose probe file could not be cleaned up is rejected by
`tempfile`, so it does not end the search; its volume is still returned for
measurement, its outcome stays `unusable`, and its cleanup error is reported. A
probe file another cleaner already removed is also a cleanup rejection, because
`tempfile` rejects any unlink failure. Probe outcomes carry the write error and
`cleanup_error`; the pipeline logs them for the build's temporary directory and
for every candidate the selector probes. The measurements and write probes are
reached through a narrow `TempFilesystem` port; `SystemTempFilesystem` is the
real implementation, and the pipeline accepts an injected port so tests can
supply a double instead of patching module attributes. The default threshold
lives in `config.py` as `DEFAULT_MIN_FREE_MB`, so `state.py` does not import
disk policy.

`FreeSpacePolicy` groups the floor with the directories and the build's
`TMPDIR` value, so "no probe" is a missing policy rather than a sentinel
threshold. The pipeline anchors relative values to the repository, probes the
build directory, and adds the conventional fallback only when that directory is
unset or unusable; a missing Claude Code scratch directory alone never requests
a fallback. `check_free_space` measures each distinct path through
`shutil.disk_usage`, called through the module attribute so a test can replace
it, and returns low volumes and probe failures separately. A probe failure is a
value rather than an exception: the caller logs it and treats the volume as
unknown, never as low. The exhaustion pattern matches
`No space left on device`, word-bounded `ENOSPC`, and `os error 28`,
case-insensitively.

`pipeline.prepare_run_stop_checks` runs the probe immediately after resolving
the repository root and before collecting Git facts, so a full disk costs one
probe rather than a fetch and a failed build. Relative temporary paths are
anchored to the repository root, which is the working directory of the build
commands, rather than to the launcher's directory. A low volume returns
`PreparationStop` carrying a notice; `run_stop_checks` writes the notice to
standard error and returns `0`. The `free_space` parameter defaults to `None`,
which skips the probe, so direct callers are unchanged; the production path
always passes a `FreeSpacePolicy` built from the options. A zero threshold
disables the probe. `StopCheckOptions.temp_dirs` carries the directories
`parse_env` resolved from the injected environment mapping.

`capture.run` drains the command and returns the retained windows together with
the full-stream evidence. `execution.run_build_targets` and
`driver.get_netsuke_targets` apply `streams_report_exhaustion` to that evidence
and gate the result on a non-zero exit, so a successful child can carry
evidence without blocking. Both the raw and ANSI-stripped evidence are matched;
ANSI stripping happens before the output budget, so escape sequences cannot
consume it. Evidence is bounded: strong reports and their context are kept in
first-and-last windows and the per-line segment budget, so a report outside
those windows can be lost. Within that bound, a report in the dropped middle or
an early report followed by a long candidate flood still classifies. Traceback
and pytest source lines are resolved as they stream rather than through a fixed
lookback. The classification is recorded in `CommandResult.disk_exhausted`. A
zero exit, the empty-target sentinel, and a missing executable are never
marked. The pattern is applied to the retained evidence lines, line by line.
`No space left on device` and `os error 28` match on any line. `ENOSPC` must be
the reported error value — a whole line, after a colon, equals sign, `errno`,
or opening bracket, wrapped or followed by a colon, after a write/failure verb,
after `error`/`errno`, or in the npm form `npm ERR! code ENOSPC` — with an
error, write, or disk word on the same line, and without an identifier-mention
phrase. A bare `code ENOSPC` is not enough. Expectation lines (`assert`,
`assertion failed`, `Expected:`, spaced comparisons) are rejected first.
Watch-limit evidence is gathered across both command streams and both the raw
and ANSI-stripped forms before classification, so an errno-only line is
attributed to a watch limit split across streams or coloured inside its reason.
A phrase clause naming a write or create operation still counts, as does an
explicit `ENOSPC` write report outside the watch clause when its own or
immediately preceding clause reports the write, so a recovered watch warning
does not hide a genuine write failure; a write verb in an unrelated clause or
in the watch clause itself does not count, and a bare `OSError: [Errno 28] ...`
line does not. `max_user_watches` counts only with `reached`/`exceeded`
context. Watch-limit evidence is collected from lines that survive the source
and expectation exclusions, so a quoted phrase cannot suppress a disk report on
another stream. Each clause of a recovery line is scanned with the recovered
condition itself excluded, so a watch failure before or after that condition is
still seen. A clause stating that the process recovered from or after the
phrase is handled evidence for that condition only; the rest of the line is
still judged. A write failure before or after the recovery counts, and a phrase
inside the recovered condition does not. The remaining clauses are joined
before judging, so a write error and its reported code stay connected across a
clause break; identifier mentions remain excluded. Source excerpts are skipped:
indented lines inside a Python traceback and pytest's source context, including
the unmarked lines before a `>` marker; the unindented exception line is still
judged. These rules keep a quoted phrase, a lint message naming the identifier,
a source excerpt, and a watch limit from suppressing a real failure.

One case is an acknowledged exception to the no-masking rule: a single target
invocation includes its prerequisites' output, and text cannot prove which line
caused the non-zero exit. Such an invocation is treated as exhausted, with a
notice. A later turn may re-run it, but that is not guaranteed, so the masked
failure may go unreported. Attributing within an invocation would require
driver-specific prerequisite tracing, which is out of scope. The alternative,
refusing textual evidence, reintroduces the full-disk loop.

`quality.execute_quality_targets` runs each selected target as its own
invocation. A grouped invocation reports one exit status, so a marker printed
by one target could be attributed to another target's genuine failure; one
invocation per target confines each result's evidence to its own invocation. A
prerequisite's output is still mixed into that invocation, so a marker within
one invocation remains the documented exception. The extra driver startup and
repeated prerequisites are accepted for the cross-target attribution guarantee.

The blocking decision lives in `failure_policy.py`, a pure domain module:
`failures`, `reports_disk_exhaustion`, `is_indeterminate`, and `is_blocked`.
`reports_disk_exhaustion` reads `HookError.disk_exhausted` and
`CommandResult.disk_exhausted`; adapters set both flags with the classifier in
`exhaustion.py`, so the domain module imports no text classifier.
`QualityEvaluation` delegates its `indeterminate` and `blocked` properties to
it, so `state.py` holds data and imports no disk policy or text classifier.
`is_indeterminate` is true only when failures exist and all of them report
exhaustion. `blocked` is then false, so `run_quality_checks_if_needed` returns
`QualityStop`. `run_stop_checks` writes its notice, returns `0`, and skips the
branch gates, which could otherwise block on the same full disk. A mixed
failure — one target exhausted and another failing for a real reason — keeps
blocking, because a real failure must not be masked.

The stdout contract is unchanged: blocking JSON is the only stdout output.
Notices use standard error so a runner that logs that stream cannot mistake a
notice for a decision.

Tests stub `disk_probe.shutil.disk_usage` through the module attribute. The
autouse fixture in `tests/conftest.py` reports an ample volume so no test
depends on the host's free space, and low-space tests override it. The tests
are split by responsibility: `tests/test_disk_space.py` covers the space check,
probe, selection and formatting; `tests/test_disk_exhaustion_matcher.py` the
textual matcher; `tests/test_execution.py` the classification boundaries;
`tests/test_disk_space_pipeline.py` and `tests/test_free_space_probe.py` the
preparation boundary; `tests/test_disk_exhaustion_pipeline.py` and
`tests/test_classifier_pipeline.py` the terminal allow and the classifier
integration; `tests/test_failure_policy.py` the blocking decision; and
`tests/test_hook_cli_integration.py` the notice and unchanged block payload end
to end in child processes.

### Subprocess timeouts

`run` in `process.py` accepts a `timeout` keyword. A timed-out command is
reported as a `CompletedProcess` with return code `124`, so callers apply their
normal error handling. Cleanup differs by platform:

- On platforms with process-group support, the command runs in a new session
  and the runner signals the whole group: `SIGTERM` first, then `SIGKILL` after
  a short grace period. Group signalling is best effort. It makes a transport
  such as SSH much less likely to outlive the timeout, but the signal call can
  fail and the wait for the group to exit is bounded.
- Where process groups are unavailable, only the direct child is signalled. A
  transport started by that child can then outlive the timeout.

Return code `124` therefore means the runner stopped waiting; on neither path
does it prove that every descendant exited. Do not describe the timeout as
leaving the command running: the direct child is always signalled, and the
group is signalled wherever the platform supports it.

`process.py` also owns the enriched subprocess `PATH`; `redaction.py` owns URL
credential removal; `git.py` keeps the Git queries and configuration reads;
`disk_space.py` owns the pure free-space floor; `disk_probe.py` owns the
temporary-directory probe and volume measurement; `exhaustion.py` owns the
disk-exhaustion classifier. Keep transport work out of gate decision functions.

The state model separates repository facts from quality reporting:

- `HookState` is the frozen domain snapshot: the diff base, merge-base commit,
  changed files, Git facts, and whether a fetch ran. Branch gates read only
  this type.
- `QualityReport` is a frozen reporting snapshot of what the quality stage
  observed: categories, driver, target decisions, command results, and any
  driver-selection or target-enumeration error. The stage builds a new value
  from its evaluation.
- `BlockingDecision` is the frozen value a blocking stage returns: the protocol
  value and the rendered reason, with no JSON shape or stream.

`post_turn_quality_stop_hook/output.py` is the only module that serializes a
`BlockingDecision` or a non-blocking `systemMessage` and writes standard
output, and the only module that writes an operator notice to standard error.
`run_stop_checks` selects the first decision in preparation, quality, then
branch order and emits it exactly once; no stage prints on its own.

`formatting.format_reason(state, report)` is pure: it reads the facts and the
report and returns text. Immutability holds where it matters: `HookState`
stores changed files as a tuple, `QualityEvaluation` and `CommandResult` are
frozen, and `QualityEvaluation.blocked` is derived from recorded exit codes and
the adapter's disk-exhaustion classifications; a test that mutates a command's
`exit_code` fails rather than silently changing the result. `QualityReport` is
frozen too; the stage returns a new value instead of mutating a caller's
object, and rendering never changes it.

Each pipeline stage returns an immutable result rather than mutating shared
state:

- `PreparationReady` reports a resolved repository root and the domain facts
  quality checks should continue from, `PreparationStop` reports a quiet
  non-repository exit, and `PreparationBlock` reports the failure together with
  the decision it will emit,
- `CategorySelection` reports detected categories and requested targets,
- `TargetSelection` reports present, skipped, and grouped quality targets,
- `QualityEvaluation` reports detected categories, driver, target decisions,
  command results, and any failure.

All fallible helpers return the shared `HookError` value from
`post_turn_quality_stop_hook/errors.py`; no helper reports a failure as a bare
string. A helper that returns a value alongside an error uses
`(value, HookError | None)`. `ensure_base_ref` and `ensure_remote_branch_ref`
return `(ok, HookError | None, fetched)`, so their error sits between the
outcome and the fetch flag; their callers unpack that order. Other multi-value
results keep the error last. `BranchProtectionCheck`,
`GitFacts.upstream_error`, and `UpstreamComparison.error` all carry
`HookError | None`, so the operation that failed survives from the Git adapter
to the decision that reports it.

Quality evaluation is split by responsibility: `select_categories` detects
categories and requested targets and `enumerate_quality_targets` resolves
targets against the selected driver, both in `quality_targets.py`;
`execute_quality_targets` runs each selected target as its own invocation in
`quality_execution.py`; and `evaluate_changes` composes enumeration and
execution from a caller-supplied `CategorySelection` in `quality.py`. The ports
and limits those units share live in `quality_stage.py`, and the pipeline
imports `select_categories`, `evaluate_changes`, and `quality_report` for
orchestration. Stage records keep category sets as `frozenset` so callers
cannot mutate a returned evaluation. `run_quality_checks_if_needed` calls
`quality_report(evaluation)`, which builds a new frozen report when the
evaluation blocks, and returns either a `BlockingDecision`, a `QualityStop`
when every failure is disk exhaustion, or `None`. The pipeline calls
`formatting.quality_failure_decision` at that boundary, so `quality.py` imports
no formatter and the decision unit has no template-engine dependency.
Preparation failures use their own `formatting.preparation_failure_decision`,
so the preparation stage does not share the quality-stage builder.
`run_stop_checks` emits the decision through the output adapter and the stop
notice through standard error. The quality stage therefore decides *whether* to
block without writing to stdout; the orchestrator remains the only emitter for
quality failures.

The pure category and target rules live in `quality_policy.py`, which imports
no process module. `quality.py` reaches build tools only through the ports on
`QualityStage`; `pipeline.py` supplies `get_build_targets` and
`run_build_targets` when it builds that stage. The direct quality-stage tests
pass fake ports; pipeline-level tests still patch the pipeline's adapter
bindings at that boundary.

`run_quality_checks_if_needed` publishes the requested targets as soon as the
changed files select them, so a stop during driver selection still records what
the change asked for, with the driver and enumerated targets left empty. Its
gate outcome comes from one helper: a `pass` is recorded only when a requested
target actually ran, and an enumeration that declares none of the requested
targets records a `skip` with a fixed reason instead. A build group whose
executable never started records the shared launch-failure value rather than
its synthetic `127`, mirroring `TargetEnumeration.recorded_exit_status`.

The build-driver boundary is represented by `BuildDriver` and
`BuildTargetRequest`. Driver-specific behaviour is deliberately narrow:

- target discovery is handled by `get_netsuke_targets` and `get_make_targets`,
- command construction is handled by `build_command`,
- execution is handled by `run_build_targets`.

A target enumeration returns a `TargetEnumeration`: the declared targets or the
`HookError` that prevented reading them, together with the enumerating
command's own exit status. `netsuke generate` carries the status its child
returned, or the shared launch-failure value when the executable could not be
started; a Makefile read runs no command and records none. A Netsuke manifest
is parsed incrementally from the capture runner's chunks. The parser keeps only
the line prefix, the current token, and whether the output list has ended, so a
build edge larger than the evidence limit still yields every target. A failed
enumeration uses the capture's full-stream exhaustion classification rather
than reclassifying the bounded windows, and the combined failure report is
truncated once to the stated enumeration budget with the usual marker. Because
that command can create worktree files, a launched enumeration marks the
evaluation as possibly having changed the worktree, just as a build recipe does.
`evaluate_changes` reports one warning for a quality-gate failure through the
run's `PipelineObserver`, and `pr_rebase_gate` reports its optional rebase hint
the same way: neither unit writes the standard-library logger. Quality
execution returns the existing structured reason inside a `BlockingDecision`.
If enumeration fails while preparing that rebase hint, the hook keeps the
rebase decision and omits the unverified typecheck hint.

Keep new driver support inside that boundary. Avoid spreading driver-specific
conditionals across the stop-check pipeline.

`parse_env` requires the `environ` mapping; `main` passes the per-invocation
`process.environ` snapshot explicitly, so the base ref, the free-space floor,
and the runtime options all come from the same reading of the environment and a
value the process changes mid-run cannot split one invocation's settings. The
composition edge resolves the payload-free fallback directory from that same
snapshot, and `resolve_start_cwd(hook_input, fallback)` reads no process
global: the payload's `cwd` and `project_dir` win, and the supplied fallback is
used only when both are absent. `parse_env` itself never reads `os.environ`; a
direct caller that supplies no snapshot gets a live reading at `process.run`'s
boundary.

Subprocesses run by the hook receive a sanitized environment: `_subprocess_env`
in `post_turn_quality_stop_hook/process.py` enriches `PATH`, removes
`FORCE_COLOR` and `CLICOLOR_FORCE`, and sets `NO_COLOR=1`. The `Makefile`
exports the same setting for gate runs. The tool directories added to `PATH`
are resolved under the home the supplied environment snapshot names, so a child
sees a `PATH` that describes the same home its own `HOME` does; a caller that
supplies no snapshot keeps the live home. A private `_enriched_path` memoizes
the result on the raw `PATH` and home. Both are inputs the caller controls, so
a changed snapshot computes its own answer, while repeated probes within one
invocation skip the filesystem checks. The cache assumes a user-scoped tool
directory is not created or removed mid-invocation; a build that installs a
tool into `~/.local/bin` during the same run is not observed by a later probe.
The trade-off is deliberate: the ticket asked for memoized environment
construction, and the hook's own tool directories are stable for one stop. The
cache is cleared before and after each test by an autouse fixture in
`tests/conftest.py`, which keeps a test that creates a tool directory
independent of test order.

`StopCheckOptions.environ` carries the snapshot `parse_env` read. Driver
discovery, Netsuke target enumeration, and every build command run with it, so a
`PATH` the process changes mid-run cannot make the executable probe disagree
with the launch that follows it. The pipeline binds the snapshot to the quality
stage's two ports, which the stage calls positionally, so each port keeps its
own call shape. A direct caller that supplies no snapshot still resolves the
live process environment at `process.run`'s boundary.

`NO_COLOR` is only a request, so it does not guarantee escape-free output.
`capture.run` feeds each raw chunk through `_AnsiStripper` before the bounded
window, so escape sequences cannot consume the display budget and hide a short
diagnostic. `run_build_targets` then passes the retained window through
`strip_ansi` again; both remove CSI, OSC, DCS/SOS/PM/APC, and short ESC
sequences, and an OSC match stops at its first BEL or string terminator, so a
hyperlink does not consume the diagnostic text that follows it. Captured gate
output stays free of those escape sequences even when a recipe ignores
`NO_COLOR`, so a coloured path cannot corrupt the captured report. Sanitization
runs after the recipe exits; it cannot protect a path that the recipe itself
consumes. The evidence buffer classifies both the raw and the stripped text, so
an escape sequence written inside the phrase cannot split it past matching.

Automatic build-driver selection treats a repository with neither manifest as
"nothing to run" rather than a configuration error. That path must leave stdout
silent, report a bounded `quality_gate_skip` telemetry event through the
observer, and then continue to branch-state gates. Explicit
`POST_TURN_BUILD_DRIVER=make` or `POST_TURN_BUILD_DRIVER=netsuke` remains
strict: the selected manifest and executable must both exist.

Configuration is represented by `Config` in
`post_turn_quality_stop_hook/config.py`. Loading precedence is explicit config
file, repository-local file, XDG config file, then defaults. CLI parsing uses
Cyclopts and currently accepts only `--config <path>`. TOML arrays such as
`protected_branches` are normalized during config loading so runtime code can
treat the frozen config object as immutable.

A configuration file is opened non-blocking and read in bounded waits, so a
signal whose C handler ran just before the read still reaches its Python
handler; a blocking read would defer it indefinitely for a FIFO with no data.
The wait uses `select.poll` rather than `select.select`: `select` cannot watch
a descriptor numbered 1024 or above on Linux, so a process holding many
descriptors would fail to read a perfectly valid file. Windows has no `poll`
over file descriptors and keeps the ordinary blocking read.

User-facing branch-state messages are rendered from Jinja templates under
`post_turn_quality_stop_hook/templates/`. The runtime rebase template is kept
byte-for-byte aligned with `docs/templates/rebase_required.j2`.

Branch-state gates return structured gate decisions. The gate functions decide
whether they pass, skip, or block; `run_branch_state_gates` returns the first
blocking decision and `run_stop_checks` emits it once through the output
adapter. Protected-branch skips must keep stdout silent, but should report
bounded structured context through `PipelineObserver`, such as the gate,
outcome, matched branch, and whether the match was local or upstream. The
quality gate reports its own outcomes under `quality_gate_skip` and
`quality_gate_block`, never as a branch-state gate.

### Pipeline data contracts

The pipeline's data contracts are seven frozen dataclasses. The original five
are joined by `QualityReport` and `BlockingDecision`, which replaced the
reporting fields that used to live on `HookState`. They are public submodule
APIs: import each from the module that defines it, because the package root
exports only `main`. Freezing is shallow: it prevents attribute rebinding, not
mutation of a contained list or mapping. The pipeline treats every value as
read-only after construction.

| Dataclass            | Defining module     | Mutability                                                | Produced by                                                                                                                                                                                                                                       | Consumed by                                                                                                                                       |
| -------------------- | ------------------- | --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `BuildDriver`        | `driver.py`         | Frozen; every field is an immutable value                 | `select_build_driver`; `pr_rebase_gate` for the rebase hint                                                                                                                                                                                       | `get_build_targets`, `build_command`, `run_build_targets`, `BuildTargetRequest`, `evaluate_changes`                                               |
| `DriverAvailability` | `driver.py`         | Frozen selection snapshot; no cross-field validation      | `select_build_driver`                                                                                                                                                                                                                             | `_select_auto_driver` only                                                                                                                        |
| `BuildTargetRequest` | `quality_policy.py` | Frozen dataclass; `targets` is a mutable list             | `execute_quality_targets`                                                                                                                                                                                                                         | `run_build_targets`, `build_command`                                                                                                              |
| `HookState`          | `state.py`          | Frozen repository-domain snapshot; collections are tuples | `prepare_run_stop_checks`                                                                                                                                                                                                                         | `run_quality_checks_if_needed`, `refresh_upstream_head`, `pr_rebase_decision`, `format_reason`, `observe_repository_facts`, `upstream_source_for` |
| `QualityReport`      | `state.py`          | Frozen reporting snapshot                                 | `quality_report`; driver-selection failure in `run_quality_checks_if_needed`                                                                                                                                                                      | `formatting.quality_failure_decision`, `format_reason`, `_format_target_summary`                                                                  |
| `BlockingDecision`   | `state.py`          | Frozen; transport-free                                    | `formatting.quality_failure_decision`, `preparation_failure_decision`, `decision_blocking`, `unpushed_blocking_decision`; direct construction in `hook.py` (configuration error and early CLI) and `compush.py` (dirty and unpushed legacy paths) | `output.emit_blocking_decision`; `PreparationBlock.blocking`                                                                                      |
| `StopCheckOptions`   | `state.py`          | Frozen; caller-supplied values                            | `hook.parse_env`                                                                                                                                                                                                                                  | `select_build_driver`, `run_quality_checks_if_needed`, `run_branch_state_gates`, `pr_rebase_gate`                                                 |

*Table 1: Pipeline data contracts and the stages that produce and consume them.*

#### BuildDriver

`BuildDriver` is the frozen record
`BuildDriver(name, executable, manifest, selection_reason="")`. `name` is a
free string, but every dispatch compares it for exact equality with `"netsuke"`:
`get_build_targets` runs Netsuke target generation only for that name and
treats every other name as Make, and `build_command` emits `netsuke build ...`
only for that name and `--no-print-directory ...` otherwise. `executable` is a
command name or path; `run_build_targets` resolves it against the enriched
subprocess `PATH` before launching. `manifest` is a file name relative to the
repository root, not a path, and `select_build_driver` tests it with
`(repo / manifest).is_file()`.

The dataclass enforces none of these conventions: every field is a plain
string, there is no `__post_init__`, and a caller can construct any
combination. The built-in producers uphold the conventions: selection supplies
`Netsukefile` and `Makefile`, and fills `selection_reason` with
`selected by configuration` or `selected automatically from the <manifest>`.
The reason is bounded and path-free, so a durable record can name why a driver
was chosen without naming an executable.

There is no manifest override. No setting, environment variable, or argument
changes the manifest name, and the adapters do not read the field to find the
manifest. `get_make_targets` always reads `<repo>/Makefile`, ignoring
`driver.manifest`; `get_netsuke_targets` runs `netsuke generate` in the
repository, which finds the Netsuke manifest by convention; and `build_command`
passes no manifest argument. `manifest` is therefore a selection-time label and
a convention the producers uphold, not an enumeration input.

`select_build_driver` is the main producer: it constructs the Netsuke and Make
candidates from `POST_TURN_NETSUKE_BIN` and `POST_TURN_MAKE_BIN`, and returns
the selected value or a `HookError`. `pr_rebase_gate` is the other producer: it
constructs a Make driver only to read the declared targets for the rebase hint,
so the gate can decide whether a `typecheck` hint applies without importing the
driver adapter. It neither selects a quality driver nor runs a quality target.

`get_build_targets`, `BuildTargetRequest`, `run_build_targets`, and
`evaluate_changes` consume the record. `BuildTargetRequest` carries it to
`run_build_targets`; `run_build_targets` resolves `executable` and passes the
driver to `build_command`; `evaluate_changes` records `stage.driver.name` on
`QualityEvaluation.build_driver`, and `quality_report` copies that name into
`QualityReport.build_driver` for `format_reason`.

#### DriverAvailability

`DriverAvailability` is the frozen snapshot `select_build_driver` builds before
it chooses. It holds the two candidate `BuildDriver` values and five booleans:
`has_netsukefile`, `has_makefile`, `has_netsuke`, `has_make`, and
`has_unusable_netsukefile`. The manifest flags are root `is_file()` checks on
the candidate's `manifest`. The executable flags come from
`is_executable_available`, which resolves the name against the same enriched
subprocess `PATH` the launch will use. On POSIX that is `shutil.which` with the
snapshot's `PATH`; on Windows it is an equivalent search that honours the
snapshot's `PATHEXT`. Tool directories are added beneath the `HOME` the same
environment snapshot names, so the probe and the launch search the same
directories. `has_unusable_netsukefile` is true only when `Netsukefile` exists
and the Netsuke executable does not resolve; it lets `_select_auto_driver`
report that specific failure instead of the generic no-driver message.

The record has no field-consistency checks: it does not assert that
`has_netsuke` agrees with `has_unusable_netsukefile`, or that a manifest flag
agrees with a candidate's `manifest`. The only production constructor is
`select_build_driver`, and `_select_auto_driver` is the only consumer. The
precedence itself, including the Make fallback, is documented under
[build-driver selection](users-guide.md#build-driver-selection).

#### BuildTargetRequest

`BuildTargetRequest` is the frozen record
`BuildTargetRequest(driver, kind, targets)` that one build invocation is made
from. `kind` is a free string; the producers use only `"code"` and
`"markdown"`, and the value becomes `CommandResult.kind` and the kind label on
the decision log's command record. `targets` is a mutable `list[str]` inside
the frozen dataclass: freezing prevents rebinding the attribute, not appending
to the list. The stage builds a fresh request for each target and treats it as
read-only afterwards.

`evaluate_changes` composes the producers. `enumerate_quality_targets` derives
the nonempty `code_targets` and `markdown_targets` groups in that order by
filtering `targets_for_categories` against the driver's declared targets.
`targets_for_categories` orders the code group `check-fmt`, `lint`, `typecheck`
and the Markdown group `markdownlint`, `nixie`. `execute_quality_targets` then
creates exactly one `BuildTargetRequest(stage.driver, kind, [target])` per
selected target, code before Markdown, so a full run requests `check-fmt`,
`lint`, `typecheck`, `markdownlint`, and `nixie` as five separate invocations
when all five are declared.

`run_build_targets` returns a `CommandResult` with the fields `kind`, `cmd`,
`exit_code`, `stdout`, `stderr`, `disk_exhausted`, `launched`, and `targets`.
Its edge cases are explicit:

- An empty `targets` list returns `cmd=""`, `exit_code=0`, empty streams, and
  `launched=False`; no executable starts.
- An executable that does not resolve, or a launch error that
  `run_build_targets` catches itself, returns `exit_code=127`,
  `launched=False`, and an explanatory `stderr` that is not truncated. A launch
  failure `process.run` reports as its own synthetic result — for example a
  missing or non-directory working directory — keeps that result's status `1`,
  and its `stderr` is truncated like any other captured stream.
  `launched=False` keeps either path distinct from a child that started and
  exited with the same number.
- A child that starts returns its own `exit_code`, its captured streams, and
  `targets=tuple(request.targets)`.
- `stdout` and `stderr` are truncated to `max_out` independently, after ANSI
  stripping. Truncation is normally from the middle, but a limit no larger than
  the truncation marker keeps a prefix instead. `disk_exhausted` is classified
  from the untruncated streams and only for a non-zero exit.

Both groups run to completion before the evaluation is judged.
`execute_quality_targets` runs every selected target even after an earlier
target fails, and only then do `QualityEvaluation.indeterminate` and
`QualityEvaluation.blocked` consult `failure_policy`. That ordering lets a
disk-exhaustion verdict consider every failing target, and it keeps one
target's output from being attributed to another target's failure.

#### HookState

`HookState` is the frozen repository-domain snapshot. `prepare_run_stop_checks`
constructs it, and each later preparation step returns a new value through
`dataclasses.replace`; no later stage mutates an existing snapshot. It holds
only the facts a gate decides from, not anything the hook reports about a
quality run; that reporting lives in `QualityReport`.

| Field           | Written by                              | Read by                                                                                          |
| --------------- | --------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `base_ref`      | `prepare_run_stop_checks` (constructor) | `format_reason`                                                                                  |
| `base_commit`   | `prepare_run_stop_checks`               | `format_reason`                                                                                  |
| `changed_files` | `prepare_run_stop_checks`               | `run_quality_checks_if_needed`, `format_reason`                                                  |
| `git_facts`     | `prepare_run_stop_checks`               | `refresh_upstream_head`, `pr_rebase_decision`, `observe_repository_facts`, `upstream_source_for` |
| `fetched`       | `prepare_run_stop_checks`               | tests                                                                                            |

*Table 2: HookState fields and the units that write and read them.*

`git_facts` is the branch gates' input. `refresh_upstream_head` reads it
directly, and `pr_rebase_decision` reads it through `_pr_rebase_facts`.
`observe_repository_facts` also reads it for the log-only facts, and
`upstream_source_for` passes it to the upstream adapter. A checkout that moves
after collection makes the gates refuse a comparison rather than pair one
branch's facts with another branch's state.

Defaults matter on the early paths. `prepare_run_stop_checks` constructs
`HookState(base_ref=base_ref)` before any query. A `PreparationStop` carries
that base ref and the defaults for every other field. A `PreparationBlock`
carries the `HookState` fields the run had completed before the failure:
`git_facts` after fact collection, `fetched` after the base-ref check,
`base_commit` after the merge base, and `changed_files` after the changed-path
query. Fields not yet written keep their defaults. The failure's `HookError`
and rendered `BlockingDecision` live on the block, not on `HookState`.

The quality stage does not extend `HookState`. A blocking evaluation builds a
`QualityReport` and a `BlockingDecision`; a passing or skipped evaluation
builds neither. `run_quality_checks_if_needed` returns
`BlockingDecision | QualityStop | None`, and `run_stop_checks` emits the first
blocking decision through `output.emit_blocking_decision` and returns `0`; see
[hook contract](#hook-contract).

#### QualityReport

`QualityReport` is the frozen reporting snapshot a blocking quality stage
produces. `quality_report(evaluation)` returns one only when the evaluation
blocks; a passing evaluation returns `None`. The driver-selection failure path
in `run_quality_checks_if_needed` builds one directly with the requested
categories and targets and the selection error. The report carries no JSON
shape and no stream: `formatting.quality_failure_decision` renders it through
`format_reason` and wraps the result in a `BlockingDecision`.

| Field               | Written by                                    | Read by                                   |
| ------------------- | --------------------------------------------- | ----------------------------------------- |
| `error`             | `quality_report`; driver-selection failure    | `format_reason`                           |
| `categories`        | `quality_report`; driver-selection failure    | `format_reason`                           |
| `build_driver`      | `quality_report`                              | `_format_target_summary`, `format_reason` |
| `targets_requested` | `quality_report`; driver-selection failure    | `_format_target_summary`, `format_reason` |
| `targets_present`   | `quality_report`                              | `_format_target_summary`                  |
| `targets_run`       | `quality_report` (alias of `targets_present`) | `_format_target_summary`                  |
| `targets_skipped`   | `quality_report`                              | `_format_target_summary`                  |
| `commands`          | `quality_report`                              | `format_reason`                           |

*Table 3: QualityReport fields and the units that write and read them.*

`commands` is build-only. `quality_report` copies `evaluation.commands`, which
holds one `CommandResult` per quality build-target invocation. Git fetches and
`netsuke generate` are reported through `PipelineObserver` as command records,
not stored in this report.

`targets_run` is a planned-list alias: `quality_report` assigns
`targets_run=evaluation.targets_present`. It reports the targets the driver was
asked to run, not the subset whose executable actually started.
`CommandResult.targets` names the targets an invocation attempted; a launch
failure retains the requested target there with `launched=False`. Callers must
filter results on `launched` to find the started subset, as
`observation.quality_targets_run` does when it builds the durable record. A
launch failure therefore contributes no target to the record even though it
remains in `targets_run`.

A failed build command produces a report with `error` unset; `error` is
reserved for a driver-selection or target-enumeration failure. If every failure
reports disk exhaustion, `run_quality_checks_if_needed` returns `QualityStop`
instead of building a report. Branch-state gates do not build a
`QualityReport`: they return their own `BlockingDecision` or `None`.

#### BlockingDecision

`BlockingDecision` is the frozen, transport-free value a blocking stage
returns. It carries the rendered `reason` and the protocol value `decision`,
fixed to `"block"`. It knows nothing about JSON, streams, or exit codes.
`output.serialize_blocking_decision` is the one serializer, and
`output.emit_blocking_decision` is the one writer; it prints the JSON payload
and returns `0`.

`formatting.quality_failure_decision`, `preparation_failure_decision`,
`decision_blocking`, and `unpushed_blocking_decision` produce the value.
`hook.py` also constructs one directly for the configuration-error and
early-CLI responses, and the legacy `compush.py` helper constructs one for each
of its dirty and unpushed paths. `PreparationBlock.blocking` carries one for a
preparation failure, and `run_stop_checks` emits the first one it receives from
preparation, quality, or the branch gates.

#### StopCheckOptions

`StopCheckOptions` is the frozen runtime-options value the entry point builds.
`always_fetch` and `max_out` are the only fields without defaults; `config`,
`compush`, `build_driver`, `netsuke_bin`, `make_bin`, `min_free_mb`,
`temp_dirs`, `build_temp_dir`, `environ`, and `environment_home` have defaults.
`config` defaults to `Config()`, `build_driver` to `auto`, `netsuke_bin` to
`netsuke`, `make_bin` to `make`, and `min_free_mb` to `DEFAULT_MIN_FREE_MB`
(`100`); the remaining fields default to `False`, `()`, or `None`.

The dataclass performs no validation: there is no `__post_init__`, and an
explicit caller can supply any string, path, or mapping. `hook.parse_env` is
the normal producer and requires the caller's environment mapping; it never
reads `os.environ` itself. It parses leniently: an unparsable or negative
integer falls back to the default, `always_fetch` defaults to false, `max_out`
defaults to `12000` (so an unparsable or negative `POST_TURN_MAX_OUTPUT_CHARS`
uses `12000`), `POST_TURN_BUILD_DRIVER` is validated later by
`select_build_driver` after stripping and lowercasing, and
`POST_TURN_ALWAYS_FETCH` and `POST_TURN_MAX_OUTPUT_CHARS` are read only by
`parse_env`, never by the dataclass. In particular, for
`POST_TURN_ALWAYS_FETCH`, `parse_bool_env` treats only `1`, `true`, and `yes`
as true; every other value is false.

`config` carries the merged `Config`, but `StopCheckOptions` does not consult
it. The units that receive the options read the fields they own:
`run_quality_checks_if_needed` reads `options.config.gate_quality_checks`
before it selects categories, and `pr_rebase_decision` reads
`options.config.gate_pr_rebase`. `parse_env` substitutes `Config()` when the
caller supplies no configuration, so a direct caller gets the documented
defaults.

`compush` is unused. It defaults to false, `parse_env` never sets it from
`POST_TURN_COMPUSH`, and no pipeline unit reads it. The legacy `compush_check`
helper remains importable from `compush.py` and from `pipeline.compush_check`
for downstream callers, but the orchestrator does not call it.

`POST_TURN_BASE_REF` is not a field. `parse_env` returns it separately as the
first element of its `(base_ref, options)` tuple, defaulting to `origin/main`;
the entry point passes that string to `prepare_run_stop_checks` and
`run_stop_checks`, and `_base_ref_from_env` reads the same variable for the
log's start record. The
[environment variables table](users-guide.md#environment-variables) lists the
variables with their defaults; Table 4 maps each field to its environment
source and to the Users' Guide section that explains it.

| Field              | Environment source                                                                                             | Users' Guide detail                                             |
| ------------------ | -------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| `always_fetch`     | [`POST_TURN_ALWAYS_FETCH`](users-guide.md#environment-variables)                                               | [Repository comparison](users-guide.md#repository-comparison)   |
| `max_out`          | [`POST_TURN_MAX_OUTPUT_CHARS`](users-guide.md#environment-variables)                                           | [Blocking output](users-guide.md#blocking-output)               |
| `config`           | TOML files only                                                                                                | [Configuration files](users-guide.md#configuration-files)       |
| `compush`          | [`POST_TURN_COMPUSH`](users-guide.md#environment-variables), ignored                                           | [Environment variables](users-guide.md#environment-variables)   |
| `build_driver`     | [`POST_TURN_BUILD_DRIVER`](users-guide.md#environment-variables)                                               | [Build-driver selection](users-guide.md#build-driver-selection) |
| `netsuke_bin`      | [`POST_TURN_NETSUKE_BIN`](users-guide.md#environment-variables)                                                | [Tool environment](users-guide.md#tool-environment)             |
| `make_bin`         | [`POST_TURN_MAKE_BIN`](users-guide.md#environment-variables)                                                   | [Tool environment](users-guide.md#tool-environment)             |
| `min_free_mb`      | [`POST_TURN_MIN_FREE_MB`](users-guide.md#environment-variables)                                                | [Disk-space guard](users-guide.md#disk-space-guard)             |
| `temp_dirs`        | [`CLAUDE_CODE_TMPDIR`](users-guide.md#environment-variables), [`TMPDIR`](users-guide.md#environment-variables) | [Disk-space guard](users-guide.md#disk-space-guard)             |
| `build_temp_dir`   | [`TMPDIR`](users-guide.md#environment-variables)                                                               | [Disk-space guard](users-guide.md#disk-space-guard)             |
| `environ`          | process environment snapshot                                                                                   | [Tool environment](users-guide.md#tool-environment)             |
| `environment_home` | process home snapshot                                                                                          | [Tool environment](users-guide.md#tool-environment)             |

*Table 4: StopCheckOptions fields and the environment they come from.*

`temp_dirs` is populated only when `min_free_mb` is greater than zero, because
a zero floor disables the probe and resolving candidates would be wasted work.
`build_temp_dir` preserves significant whitespace from `TMPDIR` but stores the
value as a `Path`, so redundant separators are normalized; it is `None` when
the value is empty or whitespace only. `environ` is the snapshot the
composition edge read before it waited for the payload; the entry point sets
`environment_home` from the same snapshot after `parse_env` returns. Neither
field is validated.

### Adopting the Netsuke build driver

The automatic driver selection in this package is the hook follow-up promised by
[Adopt Netsuke as the Repository Build Driver](https://github.com/leynos/actix-v2a/blob/5775fc6482b727a361bfe43d2ac9c909b8d839bc/docs/execplans/adopt-netsuke.md),
in particular its
[Required agent-helper-scripts hook changes](https://github.com/leynos/actix-v2a/blob/5775fc6482b727a361bfe43d2ac9c909b8d839bc/docs/execplans/adopt-netsuke.md#required-agent-helper-scripts-hook-changes)
section. The actix-v2a migration itself is outside this repository. The
follow-up landed here as PR
[#6](https://github.com/leynos/post-turn-quality-stop-hook/pull/6).

The plan asked the hook to become build-driver aware rather than Make-specific.
The implementation maps its requirements as follows:

- **Discovery.** In automatic mode, `_select_auto_driver` prefers Netsuke when
  `Netsukefile` exists and `netsuke` resolves. It falls back to Make when
  `Makefile` exists and `make` resolves; that branch also covers an unusable
  Netsuke executable, because the Netsuke branch requires both the manifest and
  the executable. When neither manifest exists, selection returns `None`; when
  a manifest exists but no usable driver remains, it returns a `HookError`.
- **Overrides.** `POST_TURN_BUILD_DRIVER=auto|netsuke|make`,
  `POST_TURN_NETSUKE_BIN`, and `POST_TURN_MAKE_BIN` are parsed by
  `hook.parse_env` into `StopCheckOptions`. Explicit `netsuke` and `make`
  remain strict: the matching manifest and executable must both exist, with no
  fallback to the other driver.
- **Driver boundary.** Selection lives in `select_build_driver`, target
  enumeration in `get_build_targets`, and command construction in
  `build_command`. `tests/test_driver.py`'s `TestBuildDriverSelection` covers
  the selection matrix, including the Netsuke-first and Make-fallback cases.
- **Reporting.** `quality_report` copies the selected driver's name into
  `QualityReport.build_driver`, which `format_reason` displays, and the quality
  stage publishes the same name to the decision log through the observer.
- **Fallback scope.** Fallback happens only during selection. Once Netsuke is
  selected, a `netsuke generate` failure while enumerating targets is a
  quality-gate error and blocks when its output is an ordinary failure. Output
  classified as disk exhaustion instead allows the stop with a notice, using
  the same rule the quality stage applies to a failed build. The hook does not
  retry the same targets with Make.

The implementation records three divergences from the plan's sketch:

- The plan proposed enumerating targets with `netsuke manifest -` and parsing
  the generated Ninja `build` edges. The implementation runs
  `netsuke generate`, the released CLI's supported command, and parses the same
  edges from its standard output.
- The plan sketched `list_targets` and `run_targets` methods on `BuildDriver`.
  The implementation keeps `BuildDriver` a frozen data record and places that
  behaviour in `get_build_targets`, `build_command`, and `run_build_targets`.
- The plan grouped targets into one Netsuke process per category. The
  implementation runs one process per target, so a marker printed by one target
  cannot be attributed to another target's failure; the rationale is under
  [disk-space guard](#disk-space-guard).

Automatic mode's no-manifest case is a deliberate divergence from the plan,
which proposed blocking when no supported driver was available and checks were
required. When neither manifest exists, selection returns `None`;
`run_quality_checks_if_needed` records a skip decision with the reason
`no supported build driver available` and the `quality_gate_skip` telemetry
event; standard output stays silent; and the run continues to the branch-state
gates. The same decision is recorded in
[the enforce-rebase ExecPlan](execplans/enforce-rebase.md). When no usable
driver remains, a present manifest is an error. `Netsukefile` without `netsuke`
and no `Makefile` names the missing executable; a `Makefile` without `make` and
no Netsuke fallback, or both manifests present with neither executable
available, reports the generic no-supported-driver error.

### Decision log

The durable per-invocation log lives in
`post_turn_quality_stop_hook/decision_log/`. It separates the concerns so each
can be tested without the others:

- `settings.py` resolves `log_enabled` and the retention window from the
  configuration and the environment, plus the XDG state directory from an
  injected `environ` and `home` so no unit holds a hidden process global.
- `log.py` orchestrates one run's records through the `RecordSink` it is given;
  `assembly.py` turns the collected facts into the `start`, `progress`, and
  `finish` records. The log never builds a sink: the composition root supplies
  one, so the domain has no storage or Git dependency. The clock, run-ID
  factory, process id, signal-name table, and terminal-commit mask are required
  collaborators, so the domain reads no clock, process, or signal state itself.
- `sink.py`, `append.py`, `policy.py`, and `platform_support.py` perform the
  locked single write, and decide whether a daily file may be used at all. The
  append adapter owns every descriptor operation: it asks the injected
  `FileOwnership` port for a claim and hands the policy that value, so
  `policy.py` never stats or reads a file. `WritePolicy` requires its
  `on_error` channel, which only a composition root binds. `sink.py` keeps no
  telemetry: `telemetry.py` wraps it in `MeasuredRecordSink`, which times and
  counts each append and prune into the shared `StorageStats` collector.
- `ownership.py` recognizes the files the hook wrote, including the
  `DescriptorClaim` and `DescriptorOwnership` adapter behind the policy's
  ownership port, and `retention.py` deletes only expired files it can prove it
  owns.
- `schedule.py` is the domain half of retention: it applies the resolved window
  to the run's sink, while `retention.py` performs the filesystem sweep behind
  injected ownership queries. The append path never schedules retention.
- `signals.py` records interruptions and masks catchable signals around a
  terminal record. It also supplies `signal_name`, the platform's signal-name
  table, which the composition root binds into the log. The mask is per thread,
  so it stops kernel delivery only to the thread that takes it; a signal
  accepted by another thread is dispatched on the main thread and can land
  between an append and a later flag write. The log therefore claims the run
  before it appends its terminal record, which makes a re-entrant `finish` a
  no-op, while a signal that arrives before the record is claimed still writes
  its own `interrupted` record.
- `clock.py`, `constants.py`, `stats.py`, and `records.py` supply the time
  source, the schema and size constants, the bounded storage counters, and the
  record, sink and error shapes those units share. `bounds.py` bounds the free
  text and payload-derived values a record may carry, and `timing.py` holds the
  pure elapsed-time arithmetic, so a domain unit can use both without importing
  the clock or the record-shape module.
- `composition.py` binds the real Git location queries once, so no adapter
  constructor holds a silent default.
- `adapters.py` is the adapter-facing export surface, including the retention
  sweep (`prune_old_logs`), the signal guard, `signal_name`, and
  `terminal_commit`; the package `__init__.py` exposes the domain-facing names
  only.

The domain boundary is enforced, not merely documented.
`tests/test_decision_log_boundaries.py` imports the log and policy in a fresh
interpreter and proves that neither reaches the Git, storage, clock, signal,
record-shape, or diagnostics modules. A second check parses those sources and
proves they never import or call `os`, `sys`, or `signal`, which is what keeps
`os.getpid`, `sys.stderr`, and the platform signal table at the composition
root.

The pipeline never holds the log. `run_stop_checks` reads the optional
`InvocationLog` recorder once and builds a `PipelineObserver` from it; with
logging disabled that is a `NullObserver`, so a gate sees the same protocol and
records nothing. Every gate outcome, quality fact, blocking command, and fixed
warning goes through that one channel, and `observation.py` is the module that
speaks it. The `warn` callable those observers write a warning through is bound
by the entry point and passed on by `run_stop_checks`, so neither observer
implementation imports the standard-error writer. `repository_facts.py`
collects the log-only facts through the same observer, reading them through the
`RepositoryFactsSource` port so the observation unit imports no Git. Gate
functions therefore never import the log, and a substituted observer can assert
the decisions a gate reported.

Logging must never change the decision. The log is written only outside every
worktree, or where Git confirms it ignores the path; the sink refuses any other
location for the rest of the run, so an unignored file inside a repository can
never appear as a change the uncommitted-changes gate reports. A write, lock,
or retention failure is reported on standard error and never reaches the JSON
decision. [ADR-003](adrs/adr-003-per-invocation-decision-log.md) records this
decision, its alternatives, and its consequences.

## Hook contract

Claude Code stop hooks block by printing a JSON decision. They do not need a
non-zero process exit status to block. This project therefore exits `0` for
both success and intentional block responses.

Preserve these rules:

- print nothing on standard output on success,
- print only the blocking JSON payload on standard output for a quality
  failure,
- write non-blocking notices, such as a disk-space short-circuit, to standard
  error,
- avoid raising uncaught filesystem or Git exceptions from normal hook paths,
- keep non-repository invocations quiet.

The one deliberate exception to "print only the blocking payload" is the
consecutive-failure breaker, which emits a non-blocking `systemMessage` through
`output.py` when it short-circuits.

### Consecutive-failure breaker

The breaker wraps everything `hook.main` does after it resolves the working
directory, including configuration-error blocks. It follows the same split as
the upstream port: a pure policy, a storage port, and adapters that `hook.main`
composes.

- `failure_breaker.py` holds the policy and the port. `decide`,
  `action_after_reset` and `update_for` are pure functions of the stored count,
  the limit and a `CheckOutcome` (`PASSED` or `BLOCKED`), so the trip,
  reset-before-trip and update rules are tested without a filesystem or
  environment. A streak is named by an opaque `StreakId`; the policy never sees
  a path. `StreakStore` is the port: a protocol with `load`, `increment`,
  `clear` and `reset_if_tripped`, each atomic for its streak and raising
  `StreakStoreError` when storage fails. `run_with_failure_limit` takes the
  identity, the store and a callable returning a `CheckResult`, and returns
  either that result or a `ShortCircuit`. It is the fail-open boundary and the
  only place that logs breaker decisions. The module imports no file,
  environment or output code.
- `streak_store.py` holds the file-system adapter, `FileStreakStore`, with the
  JSON format, the atomic write and the per-streak lock. `directory_streak_id`
  derives the identity from a directory and `state_root` resolves the XDG
  location from an environment mapping and a home directory that the caller
  passes in. The adapter reports failures; it does not decide what they mean.
- `hook_output.py` adapts the hook's wire format. `run_stop_checks` emits at
  most one blocking decision through `output.py`, and the early-CLI and legacy
  `compush_check` paths use the same adapter, so `capture_check_result`
  captures standard output around the run, forwards it unchanged, and
  translates any JSON object line whose `decision` is `block` into
  `CheckOutcome.BLOCKED`. This keeps the gates unaware of the breaker; a future
  emission site that uses the adapter is counted with no further change.
  `short_circuit_message` returns the message text;
  `output.emit_system_message` owns the `systemMessage` wire shape.
- `hook.main` is the composition root. It derives the `StreakId` from the
  start directory and builds the `FileStreakStore` from `os.environ`, passing
  `Path.home` as a resolver that `state_root` calls only when `XDG_STATE_HOME`
  is unusable. With the limit at zero it builds no store at all. If the home
  directory cannot be resolved (`RuntimeError`), it logs a path-free warning
  and runs the checks without the breaker. It wraps the checks in
  `capture_check_result`, and prints the short-circuit message when the policy
  returns `ShortCircuit`. Tests of the policy use an in-memory store, with
  Hypothesis properties over generated outcome sequences in
  `tests/test_failure_breaker_properties.py`; only tests that drive `hook.main`
  in-process request the `isolated_xdg_state` fixture.

Its design decisions are recorded in
[ADR-003](adrs/adr-0003-consecutive-failure-breaker.md), which covers the
opaque per-directory streak key, state under `XDG_STATE_HOME`, fail-open
bookkeeping, the per-streak operating-system lock, increment-based block
recording, and the rule that the breaker resets before it trips. Change the ADR
when changing those rules, and keep this guide to the operating detail above.

## Development environment

`pyproject.toml` sets `[tool.ty.environment] extra-paths = ["./tests"]`.
`tests/` is therefore a `ty` resolution root, so a test module can import a
sibling support module such as `quality_support` by name. `make typecheck`
checks both the package and the tests with that path in force.

Use the repository Make targets. They keep local commands aligned with
Continuous Integration (CI):

```bash
make build
make check-fmt
make lint
make typecheck
make test
```

The full code gate is:

```bash
make all
```

The `Makefile` overrides and exports `NO_COLOR := 1` for all recipes. Keep that
export: `override` is what makes it survive `make -e` with an empty `NO_COLOR`
in the environment. The vendored `scripts/uv_gate.py` parses `uv cache dir`
output as a path, and a forced colour environment such as `FORCE_COLOR=1` makes
uv add colour codes to that output. The helper would then create a cache
directory whose name contains ANSI escapes inside the working tree. uv gives
`NO_COLOR` precedence over `FORCE_COLOR` and `CLICOLOR_FORCE`, so the export
keeps the path plain. Gate recipes are not interactive terminals, so losing
colour there costs nothing.

`make lint` runs Ruff followed by a blocking Skylos dead-code scan over
`post_turn_quality_stop_hook`, explicitly excluding `tests`. The CI `lint-test`
job runs the same target, then the shared-actions `df12-skylos` action. The
gate is the `df12-skylos` command from `df12-python-lints`, pinned by commit in
the Makefile (`DF12_PYTHON_LINTS_SHA`); its `skylos` extra carries the one
Skylos version, and it uses only local, non-interactive dead-code analysis. Its
behaviour and tests live in `df12-python-lints`; this repository keeps only the
configuration in `[tool.df12_skylos]` and `[tool.skylos]`.

Skylos parses source with its own runtime AST, so the tool environment runs
Python 3.14 (`python` in `[tool.df12_skylos]`). Pinning that parsing runtime
prevents phantom dead-code findings when the project uses syntax that an older
tool runtime cannot parse. `make skylos` runs the scan on its own.

`pyproject.toml` carries typed entry-point declarations under
`[[tool.skylos.dead_code.entrypoints]]` for the decision-log, capture, and
target-selection call paths, because the pinned scan cannot follow the seams
those paths run through. There are twelve declaration blocks, grouped by reason:

- The unpushed-upstream adapters are reached through the `UpstreamHeadSource`
  protocol, which the scan does not model, so `upstream.py`'s fetch chain and
  `GitUpstreamHeadSource`'s methods have no static caller.
- `RetentionSchedule.apply` is invoked through the `retention` attribute the
  composition edge reads once the configured window is known, which the scan
  sees as an attribute rather than a call.
- `ObserverFetchObserver` implements the Git helpers' `FetchObserver` protocol,
  so its two callbacks are reachable only through that protocol.
- `DecisionLogRun`'s `stage`, `set_correlation`, and `finish` are used on the
  value a `with` statement binds, which the scan does not follow.
- `DescriptorClaim.holds_hook_records` and `DescriptorOwnership.claim` implement
  the write policy's ownership port, so the policy and the append adapter reach
  them only through Protocol-typed values.
- `capture.py`'s bounded-capture seams (`_LineSplitter`, `_EvidenceBuffer`,
  `_LineWindow`, `_AnsiStripper`, and the source-frame helpers) are reached
  through `_StreamSink`'s `__slots__` attributes and bound-method callbacks,
  which the scan does not follow. `tests/test_capture.py` exercises every seam.
- `quality_policy.select_targets` remains the public combined rule even though
  `enumerate_quality_targets` now filters the stored request list instead of
  calling it. `tests/test_execution.py` covers the rule.

Treat each finding as dead code until its runtime caller is verified. Remove
genuine dead code. Prefer a typed Skylos entry-point rule for an implicit
runtime caller. Only for a verified false positive that cannot be modelled as
an entry point, record the narrow exception and its caller with:

```bash
make skylos-allow SYMBOL=symbol REASON="verified runtime caller"
```

The target requires both variables and calls
`df12-skylos allow --symbol=<symbol> --reason=<reason>`, which validates them
and serializes the edit of `pyproject.toml` with an advisory lock. It
deliberately does not use `NAME`: Windows Subsystem for Linux (WSL) injects
that variable from the host name.

```bash
make test
```

Documentation changes should also pass:

```bash
make fmt
make markdownlint
make spelling
make nixie
```

`make fmt` runs Ruff import formatting and `mdformat-all`. Run it after
Markdown edits because `mdformat-all` handles wrapping, Markdown lint fixes,
tables, fences, and list numbering.

The spelling gate refreshes the shared en-GB-oxendict dictionary into an
untracked local cache only when the authoritative copy is newer, merges the
repository-specific policy in `typos.local.toml`, and regenerates the tracked
`typos.toml`. Edit the local policy rather than the generated configuration.

CI installs the released Netsuke in `.github/workflows/ci.yml` and
`.github/workflows/coverage-main.yml`. `cargo install cargo-binstall` runs in a
step of its own, and only the following `cargo binstall` step sets
`GITHUB_TOKEN: ${{ github.token }}` in its `env:`. The token authenticates the
api.github.com release lookups; anonymous requests share a per-runner-IP rate
limit, and an unlucky run receives a 403, waits, and then compiles from source.
Keep the token off the `cargo install` step, whose build scripts would
otherwise inherit it, and off job and workflow scope.

## Coverage publication

Pull-request continuous integration (CI) generates Python coverage and ratchets
it against the baseline written by `coverage-main.yml`. The pull-request lane
publishes no coverage artefact, never contacts CodeScene, and never receives
`CS_ACCESS_TOKEN`, so a change in CodeScene's application programming interface
(API) cannot hold a pull request.

`coverage-main.yml` is the only publisher. On each push to `main` it refreshes
the ratchet baseline and uploads the report to CodeScene. It also runs on
demand through `workflow_dispatch`, for merges that fire no push event: a
dispatch on `main` uploads a fresh report, but the shared action advances the
baseline only on a push, so the ratchet catches up at the next push to `main`.
No `env` binds `CS_ACCESS_TOKEN`: a check step writes whether the secret is
set, from an expression evaluated before its shell runs, and the upload step
receives the token only as its `access-token` input, because the uploader is a
composite action that would pass its step's `env` to its nested steps. The
upload runs only when the token is present and the ref is `refs/heads/main`, so
a dispatch from a branch cannot publish that branch's coverage as the trunk's.
Merges made by the Dependabot automerge workflow use `GITHUB_TOKEN` and fire no
push event, so they are measured only at the next push to `main` or a manual
dispatch; this is a known exception, tracked in leynos/shared-actions#518. The
publisher's concurrency group is keyed on the ref alone and never cancels a run
in progress, so runs on `main` never overlap and a newer triggered run (push or
dispatch) replaces any pending one. A manual re-run of an older run is an
operator action that republishes that commit's coverage and baseline until the
next push supersedes it; a dispatch that replaces a pending push leaves the
ratchet baseline one commit behind until the next push, also tracked in
leynos/shared-actions#518. No other workflow a push starts, directly or through
a local call, may generate coverage outside the pull-request guard, and that
includes a workflow the publisher itself calls, so the publisher's own coverage
step is the only baseline writer. Both coverage steps select the same inputs at
the same `shared-actions` pin because the pull-request ratchet is only
meaningful against a baseline measured the same way.

`make test-workflow-contracts` holds this shape by running
`cv005-contracts check`, the shared contract library in `leynos/shared-actions`
(`packages/cv005-contracts`), from a full commit named by `CV005_CONTRACTS_REF`
in the Makefile, and CI runs it as its own step. A fix to the rules is
therefore a pin bump. The target needs `uv`, which fetches the Python 3.13 the
library runs under. The repository's parameters are in `.github/cv005.toml`: its
`repository` name and the `[selection]` inputs the baseline measures, which
the publisher's generator must carry and every pull-request lane must match.
The library's own suite proves each rule refuses the shape it exists to refuse,
so this repository keeps no copy of the readers or the refusal cases. Its rules
read every workflow a pull request can start, from its own events, reviews and
comments, a merge queue, or a push not confined to `main` or tags, following
local reusable-workflow calls, `workflow_run` chains and local composite
actions, and refuse any mention of the CodeScene host, uploader, client, or
token there. They also refuse `continue-on-error` wherever it would turn a
failed ratchet or upload green, and they read workflows strictly, so a
duplicate key is refused rather than silently resolved.

The publisher job declares `environment: codescene`. That environment admits
deployments from `main` alone and is where the CodeScene token lives, so only
the trunk publisher can read it. The shared library holds the placement: every
uploading job declares the environment, as a string or as `{name: codescene}`;
no other job declares it; and no workflow a pull request can start declares it
in any job.

## Testing strategy

Tests live in `tests/`. They use mocked subprocess calls for most Git, Make,
GitHub, and Netsuke behaviour so the suite is fast and deterministic. The
Netsuke CLI contract test additionally requires a released `netsuke-build`,
which CI installs with `cargo-binstall`. Every job that runs the suite, through
the generate-coverage action or a direct `pytest` or `make test`, installs it
in an unguarded step before the tests run: the pull-request lane in `ci.yml`
and the publisher in `coverage-main.yml`. Each install pins one exact version
with `--locked`, and every lane must pin the same version.

The workflows are the only place that names the release. The contract tests
check the shape of the install and the agreement between lanes, never a
particular version, so upgrading Netsuke means changing the version in every
lane's install step and nothing else. `tests/netsuke_install_rules.py` holds
that rule, and `tests/test_netsuke_install_contract.py` proves each clause by
mutation. Jobs that call a reusable workflow run their steps elsewhere and are
outside the rule.

The tests cover:

- dirty-tree and unpushed-commit detection,
- unpushed-gate verification against a real remote, including stale local
  tracking refs after explicit-URL pushes and URL-valued upstreams,
- CLI, environment, and configuration parsing,
- missing working-directory handling,
- primary remote and Git-facts collection,
- build-driver selection,
- auto-mode quality-target skip logging when both build manifests are absent,
- Make and Netsuke target discovery, including the released `netsuke generate`
  CLI contract, a 20,000-target streamed manifest, an oversized build edge
  whose target follows more than a megabyte of outputs, middle-only disk and
  watch-limit reports, and the bounded combined failure report,
- category-to-target mapping,
- blocking output, branch-state gates, and PR-rebase integration,
- protected-branch skip behaviour for uncommitted changes and unpushed commits,
- whole-decision, protection-helper, telemetry, compush and Git-facts
  contracts, including the exact Git query arguments and the fail-open paths,
- property tests proving protected local or upstream branches never reach the
  unpushed ahead check,
- property tests for the truncation budget and ordered deduplication in
  `tests/test_execution_properties.py`, and for build-driver selection under a
  controlled filesystem and tool availability in
  `tests/test_driver_properties.py`,
- a property test in `tests/test_capture.py` proving that truncating the
  bounded window equals truncating the full text, plus real-child cases for
  both streams, deadlock resistance, invalid working directories, missing
  executables, decode errors raised after the child exits, ANSI stripping
  before the budget and release of text after a complete escape,
  middle-of-stream and late-in-one-line exhaustion evidence, an early report
  and indented reports surviving a candidate flood, traceback and pytest source
  exclusion including a separator with no `E` detail, a long assertion line and
  an expectation marker beyond the copied prefix, the streaming chunk sink, and
  fresh-interpreter `tracemalloc` ceilings for a twenty-megabyte stream and for
  a repeated strong-report flood,
- hermetic large-repository coverage in `tests/test_large_repo.py`: a
  thousand-file feature branch runs the real hook in-process against argv
  wrappers for Git and Make, asserting one ordered invocation per declared
  target, no changed file names in the build argv, a Git-query count that does
  not grow with the change set, the bounded file summary and Markdown execution
  after a code failure, and a fenced output block bounded by
  `POST_TURN_MAX_OUTPUT_CHARS`. The main fixture disables the three branch
  gates through an external TOML override; further cases enable the uncommitted
  gate and prove it makes one untracked query when quality is skipped, and a
  second live query after a recipe creates a file. The wrappers log outside the
  worktree, and the tests assert no elapsed time, so they stay well inside the
  thirty-second pytest timeout.
- the decision-log domain import boundary in a fresh interpreter, proving
  importing `decision_log.log` and `decision_log.policy` loads neither the Git
  queries nor the storage adapters,

- Jinja template rendering.

`tests/quality_support.py` holds the shared quality-test fixtures, including
the command-result builder and the Git facts used by the quality tests.
`tests/test_quality_stage.py` holds the quality-stage unit tests and the
pipeline-integration tests that exercise the orchestrator's use of those
records.

`tests/git_assertions.py` holds the shared exact-failure assertion used by the
Git plumbing tests: it mocks `git_mod.run`, invokes the query callable, and
checks the reported `HookError` operation and message.

`tests/hook_support.py` holds the shared end-to-end repository builders and
subprocess helpers. Its `_chdir_with_package_stub` helper creates the stand-in
`post_turn_quality_stop_hook` directory that mutmut's source-path resolution
needs, so a test that changes directory must use it rather than calling
`monkeypatch.chdir` where the new directory lacks the package.
`tests/process_support.py` holds the environment-replacement helper used by the
subprocess tests; it keeps `MUTANT_UNDER_TEST` visible so mutation runs still
associate the exercised function with its test. `tests/branch_gate_support.py`
holds the expected branch-gate decisions, telemetry records and compush query
patches used by the gate tests, so each test states only the path it exercises.

### Mutation testing

Mutation testing is a scheduled informational gate, not part of `make test`.
The workflow runs mutmut 3.6.0 with Python 3.14. A targeted local run uses the
same tooling:

```bash
uv run --python 3.14 --with mutmut==3.6.0 mutmut run \
  'post_turn_quality_stop_hook.hook.*' \
  'post_turn_quality_stop_hook.config.*'
```

`[tool.mutmut]` in `pyproject.toml` names the mutable source, the test
selection, and the files mutmut copies into its sandbox. The sandbox needs
`docs/templates/`, `scripts/` and `Makefile`; naming the `scripts/` directory
rather than a file inside it is required because mutmut copies a file without
creating its parent directory.

Mutation runs start pytest with extra arguments. Tests that instrumentation
invalidates are deselected or ignored for those runs only: fresh-interpreter
import boundary tests, one source-inspection test, allocation measurements with
fixed child timeouts, signal tests with fixed startup waits, and the hook
end-to-end suites that spawn instrumented hook subprocesses. The run also gets
a 600-second timeout because the stats trampoline resolves source paths and
records a hit on every call. These exclusions do not change `make test` or any
other gate; record beside each one which instrumentation behaviour decides the
assertion.

`testpaths = ["tests"]` keeps a generated `mutants/` sandbox out of an ordinary
pytest collection, so a completed mutation run cannot poison `make test`.

A test that changes directory must use `_chdir_with_package_stub` from
`tests/hook_support.py`. Mutmut resolves its relative source paths against the
current working directory, so a directory without a
`post_turn_quality_stop_hook` entry makes the trampoline fail.

Add tests at the same behavioural level as the change. For example, target
selection changes should exercise the relevant quality unit and
`evaluate_changes`; environment changes should exercise `parse_env` with an
explicit mapping; CLI changes should exercise `parse_cli_args` and `main`; hook
contract changes should assert captured standard output. Unit tests should
cover the split helpers directly, while integration tests through
`run_stop_checks` verify that the orchestrator emits the expected blocking
response.

### Snapshot tests

`tests/test_blocking_output_snapshots.py` pins the hook's user-facing blocking
output with [Syrupy](https://github.com/syrupy-project/syrupy). The tests
assert the outer JSON contract directly and then compare the raw standard
output and the decoded reason with committed Amber snapshots in
`tests/__snapshots__/`.

`make test` verifies those snapshots. Both a missing snapshot and an unused
snapshot fail the suite. Update them with:

```bash
uv run pytest tests/test_blocking_output_snapshots.py --snapshot-update
```

Do not add `-n auto` to a snapshot update: Syrupy 6.1.1 writes a shared `.ambr`
file, and it locks concurrent writes only when `--snapshot-file-lock` is
passed. Ordinary test runs may still use `-n auto`.

Review an `.ambr` diff as a user-facing output change, not as incidental test
churn. Commit `tests/__snapshots__/` with the test change that produced it.

### Mutation-testing harness

`make` does not run mutation testing. The scheduled
`.github/workflows/mutation-testing.yml` dispatches the shared-actions mutmut
workflow, which scopes a scheduled run to the modules changed in the preceding
25 hours and skips when none changed; a manual dispatch mutates every
configured source. A full local run over every configured source can be started
with:

```bash
uv run --with mutmut==3.6.0 mutmut run --max-children 3
```

This command selects all configured sources and limits the worker count to
three; it is not a reproduction of the scheduled scope.

The run copies the package into `mutants/` and instruments every mutated call
with mutmut's trampoline. Tests that cannot hold under that instrumentation are
excluded from mutation runs only. `[tool.mutmut]` deselects the allocation
measurements, the fixed-name import-boundary, source-inspection and signal
checks, and the long-running driver scale tests, while
`tests/mutmut_support.py` lets a test detect the trampoline import in the
copied package and skip itself. Those tests measure a fresh interpreter's
imports, measure `tracemalloc` allocation, flood tens of thousands of lines, or
depend on the order of recorded port calls; they would be wrong or far too slow
once every call is trampolined. The normal suite still runs them; only a
mutation run excludes them, so their coverage is absent from the mutation
result.

`[tool.mutmut]` in `pyproject.toml` records the harness adjustments: `scripts/`
is copied as a directory because mutmut 3.6 copies a listed file without
creating its parent, and `pytest_add_cli_args` raises the per-test timeout for
the instrumented suite and deselects the fixed-name cases listed above.
Separately, `testpaths` under `[tool.pytest.ini_options]` keeps `make test`
from collecting the generated sandbox. `tests/conftest.py` pins mutmut's source
paths to absolute paths because the trampoline re-resolves them on every stats
call, which a test that changes the working directory would otherwise break.

The run is informational: a surviving mutant may be equivalent, expose a gap in
the normal suite, or be detected by a test excluded from the mutation run.
Consult the complete exclusion sources before adding a test: the `--deselect`
and `--ignore` entries under `[tool.mutmut]` in `pyproject.toml`, which include
six whole hook suites, and the `MUTMUT_INSTRUMENTED` skip markers in the tests.

### Workflow pins and Dependabot

Dependabot owns the upgrade of GitHub Actions and reusable workflows, including
calls into `leynos/shared-actions`. Contract tests that assert a caller's exact
commit SHA create a lockstep dependency: every time Dependabot opens a bump PR,
the test fails until a human edits the pinned constant to match. That defeats
the purpose of automated dependency updates and turns a routine bump into a
manual chore.

Contract tests may still verify the *shape* of a reusable-workflow caller. They
must not verify the specific SHA value.

- Do assert the workflow references the correct reusable workflow path.
- Do assert the ref is pinned to a full 40-character commit SHA, not a
  mutable branch such as `main` or `rolling`.
- Do assert the expected `on:` triggers, least-privilege `permissions:`, and
  the inputs the caller relies on.
- Do not hard-code the current SHA value as an expected string. Match it with
  a pattern instead.
- Do not fail a test purely because Dependabot bumped the pinned SHA.

```python
import re

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def test_uses_pinned_full_sha(caller_step):
    ref = caller_step["uses"].split("@")[-1]
    assert SHA_RE.match(ref), f"expected a 40-hex commit SHA, got {ref!r}"
```

If a workflow's behaviour genuinely depends on a feature only present from a
particular commit onwards, express that as a comment or a changelog note, not
as a test assertion on the SHA string.

## Mutation-testing workflow contract tests

This repository runs scheduled, informational mutation testing through a thin
caller workflow,
[`.github/workflows/mutation-testing.yml`](../.github/workflows/mutation-testing.yml),
which delegates to the shared reusable workflow
`leynos/shared-actions/.github/workflows/mutation-mutmut.yml`. The heavy
lifting — running `mutmut` and summarizing survivors — lives in
`shared-actions`; this repository carries only declarative configuration. The
run is **informational only**: it never gates a pull request. Survivors are
reported through the job summary and downloadable artefacts so they can be
triaged into tests, not enforced as a blocking check. The mutation targets and
test selection themselves are configured in `[tool.mutmut]` in `pyproject.toml`
(`source_paths`, `pytest_add_cli_args_test_selection`, `also_copy`).

The workflow runs in two modes. A daily schedule (12:20 UTC) fires a
change-scoped run that mutates only the source files touched within the
detection window, so quiet days are cheap no-ops. A manual dispatch (the
Actions "Run workflow" control) mutates the whole package; select a branch in
that control to exercise a feature branch. Dispatch declares no inputs of its
own — the run-workflow control's branch selector is how a feature branch is
exercised.

The caller passes the configuration inputs this flat-layout package needs:

- `paths` — `post_turn_quality_stop_hook/`, the change-detection glob that
  decides whether a scheduled run has anything to mutate.
- `module-prefix-strip` — set to an empty string because the mutable source
  lives at the repository root rather than under a `src/` layout.
- `python-version` — pinned to `3.14` because this project's
  `requires-python` floor exceeds the reusable workflow's default Python
  version.

The `uses:` reference pins the shared workflow to a full 40-character commit
SHA rather than a branch or tag, so a force-push upstream cannot silently
change what runs here. The contract test asserts only that the pin is a full
commit SHA, not a particular value, so Dependabot bumps it automatically
without any accompanying test edit (see
[Workflow pins and Dependabot](#workflow-pins-and-dependabot) above).

Because the caller is configuration rather than code,
`tests/test_workflow_contract.py` pins the shape it must uphold, failing the
pull request when the caller drifts — repointing the pin at a branch, widening
the token scope, or dropping a configuration input — rather than letting the
breakage surface only in a scheduled run. The module self-skips when the
workflow file is absent: mutmut copies sources into a `mutants/` sandbox that
omits `.github/`, so the contract test does not run there. Run it locally with:

```bash
uv run pytest tests/test_workflow_contract.py -v
```

The test validates:

- the `uses:` reference targets `mutation-mutmut.yml` pinned to a full commit
  SHA;
- the `with:` block carries exactly the expected `paths`,
  `module-prefix-strip`, and `python-version` configuration;
- job permissions are least-privilege (`contents: read`, `id-token: write`)
  and the workflow-level default token scope is empty;
- `concurrency` serializes runs per ref without cancelling one in progress;
  and
- the triggers keep the daily schedule and a plain `workflow_dispatch` with
  no legacy branch input.

## Packaging

The project is a Python 3.14 package configured in `pyproject.toml` with
Hatchling as the build backend. Runtime dependencies are Cyclopts, Jinja2, and
github3.py. Development dependencies are managed through the `dev` dependency
group and installed by `uv sync --group dev` through `make build`.

Build release artefacts with:

```bash
make build-release
```

## Documentation

Keep user-facing runtime detail in [the users' guide](users-guide.md). Keep the
README focused on installation, first use, and links to deeper material.

Repository documentation follows
[the documentation style guide](documentation-style-guide.md), including
British English, sentence-case headings, fenced-code language identifiers, and
80-column prose wrapping.

## Running uv through the helper

Every `uv` call in the Makefile except the spelling builder's goes through
`scripts/uv_gate.py`, a copy of the helper in
[shared-actions](https://github.com/leynos/shared-actions/tree/main/uv_gate).
It cleans the environment, uses the global uv cache, runs offline first, and
goes online at most once, only when uv proves a cache entry, a managed Python
or a Git source is missing. The copy is vendored byte for byte and is never
edited in place: the concordat `uv-gate-baseline` rule audits its digest, so
the repository's file-length and scripting-stack conventions do not apply to
it, and Ruff excludes it. `make prepare` installs the locked environment, and
every gate that runs the project depends on it. A caller's `UV=/path/to/uv` is
honoured by putting that uv's directory on `PATH`, so the executable must be
named `uv`. A Git-sourced tool that is not cached yet needs uv 0.11.28 or
newer; with an older uv, running the tool once with `uvx` warms the cache. The
one exception is `make spelling`, which runs `uv tool run` directly: the
concordat `spelling-config-baseline` rule requires the builder at a release
tag, which the helper's SHA-only pin check refuses, so that call does not get
the helper's environment cleaning or offline-first policy. `uv.lock` changes
only through a manual `uv lock`; the gates never change it.

## YAML lint

`make lint` runs `make yamllint` and `make actionlint` as prerequisites.
`make yamllint` runs `yamllint --strict` over every tracked `.yml` and `.yaml`
file, reading `.yamllint.yml`, which extends the estate base
`.yamllint-estate.yml` (a verbatim copy of the concordat canon; do not edit
it). The base ignores Helm chart templates (`**/charts/**/templates/`), so a
tracked file there is passed to yamllint but not checked, and a local `ignore`
in `.yamllint.yml` replaces that entry rather than adding to it. Run it from
the repository root, because yamllint resolves `extends` against the current
directory. `make actionlint` checks the GitHub Actions workflows, accepting the
runner labels in `.github/actionlint.yaml`, and runs ShellCheck over their Bash
and `sh` `run:` scripts when it is on `PATH` (it skips PowerShell steps).

Install the tools locally at the versions CI uses:
`uv tool install yamllint==1.38.0`, and the `actionlint` 1.7.12 and
`shellcheck` 0.11.0 release binaries (a package manager's builds can differ and
change what the lint reports). CI installs the same pinned versions with the
`install-yaml-lint` action of `leynos/shared-actions` before it runs
`make lint`. The `YAMLLINT` and `ACTIONLINT` variables name the commands when
they are not on `PATH`.
