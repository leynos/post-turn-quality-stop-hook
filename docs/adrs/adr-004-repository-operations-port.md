# Architectural decision record (ADR) 004: Repository-operations port

## Status

Accepted on 2026-11-26, and extended on 2026-11-29. Preparation and the
uncommitted-changes gate ask a root-bound `RepositoryOperations` port domain
questions about the repository, and the Git adapter that answers them is bound
only at the composition root. Preparation's own pre-root questions use a
separate `RepositoryPreparation` port, and every branch-state question is
root-bound as well, so no gate function receives a repository path.

## Date

2026-11-26.

## Context and problem statement

The decision-log feature writes a daily JSON Lines file outside every worktree,
or where Git ignores it ([ADR-003](adr-003-per-invocation-decision-log.md)). An
earlier revision threaded the log directory through the pipeline as an
exclusion path: the Git adapter accepted `changed_files(..., exclude=...)` and
`has_uncommitted_changes(..., exclude=...)`, and `InvocationLog.exclude_paths`
carried the value. That kept the storage detail out of the gate *functions*,
but the pipeline still knew that a *path* was being excluded. Gate policy was
one refactor away from learning where the hook stores its own records, and a
test that exercised a gate had to know the same path.

A review of pull request #204 raised this as a domain-architecture problem, and
issue #207 tracks the follow-up. By the time the follow-up started, the log's
location rules had made the exclusion unnecessary: a location a worktree could
report is refused for the whole run, so a live log can never appear as changed
work. The adapter-level parameters were gone, but two problems remained:

- Preparation called `changed_files(repo, base_commit)` directly, importing a
  Git helper into the orchestrator.
- The uncommitted-changes gate asked the `BranchState` port for dirtiness and
  for the current branch, passing a repository path to both questions. A gate
  therefore still received a path, and the port mixed branch-state questions
  with working-tree questions.

## Decision drivers

- Gate policy must ask domain questions about a repository, not orchestrate
  Git commands or receive paths it does not need.
- A storage location must not be expressible in a gate's signature, even as an
  optional exclusion.
- A failed query must stay distinguishable from a negative answer: an
  unreadable tree is not a clean tree.
- Tests must decide gate policy from prepared answers without patching Git
  imports or creating a worktree.
- The existing `DecisionRecorder` protocol in `recording.py` remains the
  recording seam; this decision changes the repository boundary only.

## Decision outcome

Add `repository_port.py` and `repository_git.py`:

- `RepositoryOperations` is a structural protocol with three questions:
  `changed_paths_since(base_commit)`, `has_uncommitted_work()`, and
  `current_branch()`. Each returns the adapter's `(value, HookError | None)`
  shape. Changed paths are sorted and deduplicated and cover staged, unstaged,
  and non-ignored untracked files. `has_uncommitted_work` answers `False` only
  when the question was answered and the tree is clean; `None` with an error
  means it could not be answered.
- Implementations bind the repository root when they are constructed. The
  methods take no repository path, no flag set, and no path to exclude.
- `RepositoryOperationsFactory` builds the port for a resolved root.
  `run_stop_checks` forwards the factory to preparation and uses it again for
  the gate phase; `hook.main` supplies `GitRepositoryOperations`, the adapter
  that delegates to `git.py`.
- `uncommitted_changes_gate(repository, options)` takes the port and no
  repository path. It preserves the precedence it had: a disabled gate returns
  first; the branch read decides a protected-branch skip or a Git error before
  any dirtiness query; an unreadable dirty answer passes with its error; only a
  definite dirty answer blocks.
- `BranchState` keeps the questions the unpushed preflight and the PR rebase
  check still ask. `has_uncommitted_changes` moves off it, so one port owns
  each question.

A follow-up review of pull request #204 found that preparation still imported
`git.py` and `git_facts.py`, that the base-ref fetch observer was wired beside
a concrete Git call, and that `BranchState` still took a repository path while
`RepositoryOperations` did not. The boundary was completed as follows:

- `RepositoryPreparation` in `preparation_port.py` answers the questions
  preparation needs before any root is bound: whether Git is executable, which
  worktree contains a start directory, the best-effort `GitFacts`, the base-ref
  check, and the merge base. Its factory receives the run's `PipelineObserver`,
  so the adapter binds the fetch reporter a real fetch reports through; the
  pipeline neither wires one nor names `git.py`. The questions that follow
  discovery receive the resolved root as a value.
- `BranchState` binds the root when the composition root constructs it, the
  same style `RepositoryOperations` uses. `hook.main` supplies a factory that
  `run_stop_checks` calls once preparation has resolved the root, and the
  resulting `BranchGatePorts` is passed to the gates. `branch_gates.py`
  therefore carries no repository path through its decision helpers.
- `GitFacts` moved from `git_facts.py` to `state.py`, so the pipeline and the
  gates can name the value in annotations without importing the module that
  collects it with Git. `git_facts.py` re-exports the name for existing callers.
- `LAUNCH_FAILURE_STATUS` moved from `process.py` to `launch_status.py`, and
  `CommandResult.recorded_exit_status` exposes it as a domain value, so
  `quality_execution.py` no longer imports the process adapter to report a
  command that never started.

## Alternatives considered

- **Extend `BranchState` with `changed_paths_since`.** Rejected: preparation
  would import a branch-state port it does not otherwise need, and the
  uncommitted gate would have to ask a port built for transport-heavy
  questions. The two ports serve different consumers: the branch-state gates
  decide the unpushed and pull-request questions, while the repository
  operations answer working-tree questions for preparation and one gate.
- **Keep the exclusion parameters and make them domain-shaped.** Rejected: an
  `exclude` parameter is still a storage path in the decision path. The log's
  refusal rule already answers the underlying problem, so the parameter is
  unnecessary.
- **Build the Git adapter inside `pipeline.py`.** Rejected: the orchestrator
  would import the adapter and tests would patch module attributes again. The
  factory keeps the adapter at the composition root.
- **Extend `RepositoryOperations` with the preparation questions.** Rejected:
  that port is root-bound by decision, and the questions preparation asks first
  are precisely the ones that cannot take a root — whether Git exists and which
  worktree contains the start directory. Folding them in would make the port's
  root binding a lie, and a process probe is not a repository question. A
  separate, process-bound port keeps each consumer's boundary honest.
- **Leave `BranchState` path-taking and document the difference.** Rejected:
  the decision drivers above apply to every repository question a gate asks. A
  path a gate does not need is a storage detail in the decision path, and two
  boundary styles would make the next port's shape arbitrary.
- **Return a list from `changed_paths_since`.** Rejected: the result feeds an
  immutable reporting snapshot and a tuple states that the caller cannot mutate
  it.
- **Treat an unreadable tree as clean to keep passing.** Rejected: it would
  hide a Git failure behind an allow decision. The gate keeps its existing
  fail-open-with-error policy, which records the error rather than claiming a
  pass with no evidence.

## Consequences

- Gate policy and preparation import no Git module. The fresh-interpreter and
  source-level boundary tests cover the new port as well as the gate module.
- A test supplies `FakeRepositoryOperations` and records every question asked,
  so it can prove that a protected branch is never asked about dirtiness, that
  a disabled gate asks nothing, and that no repository question runs after a
  quality block.
- `current_branch` is declared by both root-bound ports. That is deliberate:
  the branch-state port answers it for the transport-heavy gates, while the
  repository port answers it for the uncommitted gate. Each port is bound for
  its own consumer rather than sharing one shape, and neither takes a path.
- The pipeline imports no concrete Git adapter and no process adapter. The
  fresh-interpreter and source-level boundary tests cover the preparation port
  and `quality_execution.py` as well as the gate module.
- A future adapter may omit paths it owns without the port changing and
  without a gate learning the path. The omission belongs to the adapter because
  only the adapter knows the repository layout.
- `repository_git.py` is the only place that reaches `git.py` for these
  questions, and `preparation_git.py` is the only place that reaches it for
  preparation's questions, so each adapter is the single site to change if the
  underlying Git invocation changes.
