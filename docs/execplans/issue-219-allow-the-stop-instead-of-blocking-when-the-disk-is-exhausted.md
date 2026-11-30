# Allow the stop when the disk is exhausted

This ExecPlan is a living record. Keep `Progress`, `Surprises & discoveries`,
and `Decision log` current as work proceeds. Issue:
<https://github.com/leynos/post-turn-quality-stop-hook/issues/219>.

## Purpose and outcome

A stop hook exists to make an agent finish its quality work before a turn ends.
When the disk holding the repository or the temporary directory is full, that
purpose inverts: every gate fails for a reason the agent cannot act on, so each
blocked stop re-prompts an agent that can only fail again. On 25 November 2026 a
`/data` volume reaching zero bytes produced roughly thirty such re-prompts in
an hour, and nothing could progress until a person freed space.

After this change, an operator can still rely on every real failure blocking
the stop, while a full disk allows the stop and explains itself once.
Concretely:

- Running the hook on a repository whose temporary volume reports 0 bytes free
  exits `0`, runs no quality target, prints nothing on standard output, and
  prints `quality gates skipped: ...` on standard error.
- A target that fails with `No space left on device` in its output also exits
  `0` with that notice instead of the blocking JSON payload.
- A target that fails for any other reason still prints
  `{"decision": "block", ...}`.
- `POST_TURN_MIN_FREE_MB` changes the free-space floor, and the README documents
  it.

## Context and orientation

The hook is a Python package in `post_turn_quality_stop_hook/`. The relevant
path for this change is short:

- `hook.py` is the console-script entry point. `parse_env` turns environment
  variables into `StopCheckOptions`, and `main` calls
  `pipeline.run_stop_checks`.
- `pipeline.py` orchestrates everything. `prepare_run_stop_checks` resolves the
  repository root, collects Git facts, and computes the changed files.
  `run_quality_checks_if_needed` selects and runs build targets through
  `quality.evaluate_changes`, and `run_stop_checks` emits the decision.
- `quality_policy.py` holds `CommandResult`; `execution.py` is the adapter that
  runs a target group and builds a `CommandResult`; `state.py` holds
  `QualityEvaluation`, `PreparationStop`, and `StopCheckOptions`.
- `formatting.py` renders the blocking reason and emits the JSON payload.
- `docs/users-guide.md`, `docs/developers-guide.md`, and `README.md` document
  runtime behaviour and architecture.

Before the change, `shutil.disk_usage` appeared nowhere in the package and no
test stubbed it, so the suite's behaviour did not depend on the host's free
space. The `tests/conftest.py` file held only a Hypothesis mutation profile and
a workflow-document fixture.

## Milestones

Each milestone leaves the repository in a coherent, validated state.

1. **M1 — policy module and settings.** Add `disk_space.py` with the threshold,
   the temporary-directory rule, the probe, the exhaustion pattern, and byte
   formatting. Default `min_free_mb` and `temp_dirs` on `StopCheckOptions`;
   parse both in `parse_env`. No pipeline behaviour changes yet.
2. **M2 — early free-space stop.** Probe the repository and temporary volumes
   immediately after repository-root resolution. Return `PreparationStop` with
   a notice, which `run_stop_checks` writes to standard error before returning
   `0`. A probe failure is logged and ignored.
3. **M3 — indeterminate quality results.** Classify disk exhaustion in
   `run_build_targets` from the untruncated streams. Make
   `QualityEvaluation.indeterminate` true only when every failure reports it,
   and stop blocking in that case.
4. **M4 — tests and documentation.** Unit, in-process and child-process tests,
   plus the README, users' guide, and developers' guide.

## Constraints

- The stdout contract does not change: blocking JSON is the only thing the hook
  ever writes to standard output. Notices go to standard error.
- Only disk exhaustion short-circuits. Any other failure still blocks.
- A volume that cannot be probed is unknown, never low; the hook logs and
  continues.
- The hook must not raise out of a normal path because a directory is missing.
- `ruff` line length is 88; `mccabe` complexity is 8; `pylint` max-args is 4.

## Tolerances (exception triggers)

- Code budget: 700 net lines across production and test files, excluding this
  ExecPlan. Exceeding it is a signal to re-examine scope rather than to raise
  the limit.
- Documentation budget: 400 net lines excluding this ExecPlan.
- Configuration budget: 150 net lines.
- Any new runtime dependency needs approval before it is added.

## Risks

- **Masking a real failure.** A gate could fail for a genuine reason while also
  mentioning ENOSPC in unrelated output. Mitigation: classify only a non-zero
  exit whose output matches, and make indeterminacy require *every* failure to
  match, so one real failure still blocks.
- **A test depending on the host disk.** The probe reads real free space.
  Mitigation: an autouse `tests/conftest.py` fixture stubs
  `disk_space.shutil.disk_usage` with an ample volume; low-space tests override
  it.
- **Noise on a healthy machine.** A threshold that is too high would skip gates
  routinely. Mitigation: a conservative 100 MiB default and a documented `0`
  opt-out.
- **Silent allow.** An operator may wonder why gates did not run. Mitigation:
  the notice names the volume and its measured free space, or the affected
  target groups and repository.

## Verification plan

Obligations, and the evidence that discharges each:

- The temporary directories are read from `CLAUDE_CODE_TMPDIR` and `TMPDIR`,
  deduplicated; a process read also adds the platform default. An injected
  mapping never reads process state, and a failed platform lookup yields no
  candidate rather than raising.
  `tests/test_disk_space.py::TestResolveTempDirs`.
- The floor is strict: exactly the threshold is not low; one byte below is.
  `TestCheckFreeSpace::test_free_space_equal_to_the_threshold_is_not_low` and
  `test_free_space_below_the_threshold_is_low`.
- A probe failure is returned, not raised, and does not stop the run.
  `TestCheckFreeSpace::test_probe_errors_are_returned_separately` and
  `tests/test_quality_stage.py::TestPrepareRunStopChecks::test_probe_failure_...`.
- The pattern matches the three documented spellings anywhere in the output
  and rejects near-misses such as `MYENOSPC`; identifier mentions, quoted
  expectations, traceback excerpts, and inotify watch-limit reports are
  rejected. `tests/test_disk_space.py` matcher cases and
  `tests/test_execution.py::TestDiskExhaustionClassification`.
- Each target is one invocation and one failure unit, so a marker from a
  passing target cannot mask a failing target, and a genuine failure among
  exhausted targets still blocks. `TestRunStopChecksQualityIntegration` and
  `TestRunStopChecksDiskExhaustion`.
- Every existing standard temporary candidate is probed, so a full `/tmp`
  is measured even when `gettempdir()` picks a writable fallback.
  `TestResolveTempDirs::test_standard_platform_candidates_are_measured_when_they_exist`.
- A relative temporary path is measured against the repository root.
  `TestPrepareRunStopChecks::test_relative_temporary_paths_are_anchored_to_the_repository`.
- Classification reads pre-truncation, pre-strip output: a marker in the middle
  of a 40 000-character stream and a colour-wrapped marker both classify.
  `tests/test_execution.py::TestDiskExhaustionClassification`.
- `disk_exhausted` is false for a zero exit, the empty-target sentinel, and a
  missing executable. Same class.
- Indeterminacy requires every failure to match, and a genuine failure beside an
  exhausted one still blocks.
  `tests/test_quality_stage.py::TestQualityEvaluationDiskExhaustion` and a
  Hypothesis property, `TestQualityEvaluationProperties`.
- The preparation short-circuit runs before Git facts, writes a notice, and
  keeps stdout empty.
  `TestPrepareRunStopChecks::test_low_temporary_space_stops_...`,
  `test_low_repository_space_stops_...`, and
  `test_run_stop_checks_prints_the_notice_and_allows_the_stop`.
- A quiet non-repository stop still writes no notice.
  `test_quiet_stop_writes_no_notice`.
- The indeterminate quality result is terminal: notice on stderr, `0`, stdout
  empty, branch gates not run. `TestRunStopChecksDiskExhaustion`.
- End to end through child processes: an ENOSPC target allows the stop with a
  notice, and a low floor skips the targets.
  `tests/test_hook_cli_integration.py`.
- Existing behaviour is unchanged for other failures:
  `test_enabled_quality_gate_blocks_on_a_failing_target` still passes.

Non-vacuity: the low-space tests override the ample fixture with a concrete
free value and assert the exact notice text, so a probe that never ran, or a
classifier that always returns true, fails them. The Hypothesis property
generates exit codes and both classification flags, so an implementation that
ignored either input is rejected. The truncation test asserts the marker is
absent from the captured stream *and* that classification still fired, so a
classifier that read the truncated text fails.

External axiom: `shutil.disk_usage` reports free bytes for an existing path and
raises `OSError` otherwise. Both branches are exercised; the library's internal
correctness is not verified here.

## Progress

- [x] 2026-11-28 M1: `disk_space.py` written; `StopCheckOptions` and `parse_env`
      carry `min_free_mb` and `temp_dirs`.
- [x] 2026-11-28 M2: preparation probe with a `PreparationStop` notice;
      `run_stop_checks` writes notices to stderr and returns `0`.
- [x] 2026-11-28 M3: `CommandResult.disk_exhausted`,
      `QualityEvaluation.failures`
      and `.indeterminate`, `QualityStop`, and the terminal allow.
- [x] 2026-11-28 M4: tests across five files and a shared autouse fixture;
      README, users' guide, and developers' guide updated.
- [x] 2026-11-28 Full gate set green (`make all`, `make markdownlint`,
      `make nixie`) after one Markdown reflow.
- [x] 2026-11-28 First `coderabbit review --agent` round: six findings, all
      verified and repaired; `FreeSpacePolicy` and multi-directory probing
      came out of it.
- [x] 2026-11-28 Second `coderabbit review --agent` round: three findings
      (relative temp paths, per-invocation attribution, bare `ENOSPC`); all
      were repaired, with attribution later settled as per-target execution.
- [x] 2026-11-28 Review rounds 3-7: matcher precision work and one
      simplification attempt.
- [x] 2026-11-28 Original-issue assessment returned `incomplete` with two
      findings: ordinary failures masked by marker text or grouping, and a
      full default temporary volume missed when `tempfile` picks a writable
      fallback. Both repaired: per-target execution, precise marker evidence,
      and the selected and conventional temporary candidates probed.
- [x] 2026-11-28 Re-assessment returned `incomplete` again: a quoted marker in
      a traceback source line, `ERROR ENOSPC` missed, and an unused fallback
      volume skipping the gates. All three repaired with regression tests.
- [x] 2026-11-28 Third assessment: remaining within-invocation ambiguity
      (documented as indeterminate) and an inaccessible conventional temporary
      directory (now probed only when a write fails with `ENOSPC`). Both
      addressed with regression tests.
- [x] 2026-11-28 Fourth assessment: the conventional-directory probe now
      writes a byte (file creation alone is not proof), `error code ENOSPC` is
      a report shape, and a zero threshold skips temporary resolution. The
      within-invocation ambiguity is recorded as an acknowledged exception to
      the no-masking requirement.
- [x] 2026-11-28 Fifth assessment: the `inotify` exclusion was narrowed to
      watch-limit diagnostics so a genuine report whose path contains the word
      still classifies. The within-invocation exception was accepted by the
      assessment as a practical trade-off; the guides no longer imply that a
      later turn is guaranteed.
- [x] 2026-11-28 Sixth assessment: a path such as `/repo/inotify/limit/cache`
      no longer matches the watch-limit rule (it needs watch-limit wording
      without path separators), and a failed selection with an inaccessible
      conventional directory is excluded. End-to-end classifier tests connect
      captured output to the pipeline decision for exhaustion, watch limits,
      and the acknowledged prerequisite exception.
- [x] 2026-11-28 Seventh assessment: the watch-limit exclusion is now a
      finite set of known messages (so `/repo/watch-limit/cache` classifies),
      and a failed selection skips inaccessible candidates to find a later
      full one. Regression tests added for both.
- [x] 2026-11-28 Eighth assessment: the npm `code ENOSPC` form is recognized
      as a self-sufficient report shape, with classifier, execution, and
      pipeline regression tests.
- [x] 2026-11-28 Ninth assessment: `code ENOSPC` now requires the npm prefix,
      and an npm code line is suppressed when the output also carries a
      watch-limit line (the split two-line report). Classifier, execution, and
      pipeline tests added for both.
- [x] 2026-11-29 Tenth assessment: watch-limit evidence is correlated across
      both command streams and both raw and ANSI-stripped forms, so an errno
      line split from its reason, or a coloured reason, no longer allows the
      stop; errno-only evidence is gated on the absence of a watch limit.
      Execution and pipeline tests added for both.
- [x] 2026-11-29 Eleventh assessment: a watch-limit diagnostic now attributes
      the whole output to the watch limit (so a split `No space left on
      device` line cannot allow the stop); `inotify_add_watch` needs failure
      wording; and an unusable `TMPDIR` also measures the platform fallback.
      Regression tests added for all three.
- [x] 2026-11-29 Twelfth assessment: an unset `TMPDIR` always measures the
      platform directory, a relative `TMPDIR` is anchored before fallback is
      decided, and a recovered watch warning no longer hides a phrase line
      that carries its own error or write context. Regression tests added.
- [x] 2026-11-29 Thirteenth assessment: only a write/create verb makes a
      phrase line genuine beside a watch limit; the build's `TMPDIR` alone
      (`FreeSpacePolicy.build_temp_dir`) decides the fallback; and a relative
      build temp dir falls back to the conventional platform directory rather
      than a launcher-resolved one. Regression tests added.
- [x] 2026-11-29 Fourteenth assessment: the conventional fallback skips an
      inaccessible directory and selects a usable or full one, and
      `build_temp_dir` preserves the original `TMPDIR` value including a
      trailing space. Regression tests added at unit and pipeline levels.
- [x] 2026-11-29 Fifteenth assessment: the absolute `TMPDIR` usability check
      preserves the original value, so a trailing space does not make the
      resolver judge a different directory. Process-environment regression
      test added.
- [x] 2026-11-29 Sixteenth assessment: **no additional confirmed in-scope
      defect**; the main issue paths are implemented. The within-invocation
      exception remains the documented departure from strict no-masking, as
      previously accepted.
- [x] 2026-11-29 CodeRabbit pre-merge architecture review: the read-only
      resolver was separated from the explicit write probe (`probe_temp_dir`
      returning `TempDirProbe`), fallback selection became
      `select_conventional_temp_dirs`, and the blocking classification moved to
      the pure `failure_policy.py` so `state.py` no longer imports disk policy
      or classifies text. `DEFAULT_MIN_FREE_MB` moved to `config.py`.
- [x] 2026-11-29 Local CodeRabbit review of the refactor: `max_user_watches`
      needs failure context; an explicit `ENOSPC` write beside a watch warning
      still counts; probe cleanup failures are reported; pytest source-context
      lines are skipped; `TEMP`/`TMP` are measured before platform fallbacks;
      and the new tests were split into focused modules under the size limit.
- [x] 2026-11-29 Hosted formal review (head `01d6593`) requested changes:
      recovery wording is excluded from evidence, each command stream is
      classified on its own so a traceback cannot borrow another stream's
      marker, pytest source context is skipped by structure, and probe
      cleanup failures are covered by tests that release real descriptors.
      Test setup gained a shared Git-preparation fixture, parameterized
      classifier cases, and autouse `TEMP`/`TMP` isolation.
- [x] 2026-11-29 Second hosted round follow-ups: `TempDirProbe` now carries
      `cleanup_error` beside a confirmed `full` outcome so both failures are
      reported; recovery wording that names a write object inside the
      recovered condition stays handled, while a later clause reporting its
      own write failure remains evidence; a `max_user_watches` path regression
      and the remaining assertion messages were added; public classifier
      helpers carry structured docstrings.
- [x] 2026-11-29 Seventeenth assessment: `incomplete` with two findings,
      both repaired. The later-write check now searches only the clause after
      the first sentence or semicolon break, so a recovered write error cannot
      validate a later lint-only clause. Probe outcomes expose both errors,
      and preparation plus fallback selection log them. Regression tests cover
      the classifier, the pipeline block decision, fallback selection and
      preparation.
- [x] 2026-11-29 Eighteenth assessment: `incomplete` with two selection
      findings, both repaired. A full conventional candidate is skipped like
      the build skips it, so the next writable candidate is measured; the
      first full candidate is returned only when none is writable. A
      successful write with a failed cleanup keeps the candidate usable, and
      every probe error is logged, including a full candidate's cleanup
      failure. Unit and preparation tests cover both directions.
- [x] 2026-11-29 Nineteenth assessment: `incomplete` because the effective
      fallback alone missed a full conventional volume a gate can write to
      directly. `select_conventional_temp_dirs` now returns every full
      candidate met before the first writable one, plus that writable
      fallback, so both are measured; it returns the full candidates alone
      when none is writable. A preparation test covers a low full candidate
      beside a healthy fallback.
- [x] 2026-11-29 Twentieth assessment: **no additional confirmed runtime
      defect**. Two overstated claims were corrected: `execute_quality_targets`
      now describes cross-target attribution only, and the pipeline test
      docstring no longer promises a rerun. The same qualification was applied
      to both guides.
- [x] 2026-11-29 Local CodeRabbit review of the final head: 11 findings.
      Fixed the watch-limit scan so source, expectation, and recovery lines do
      not contribute watch evidence; split recovery clauses so they cannot
      combine; and tightened the driver, execution, formatting, matcher,
      preparation, and exhaustion-pipeline tests. The finding asking the
      notice to name `lint` was declined: the notice names the affected target
      group by design, and the test docstring now says so.
- [x] 2026-11-29 Twenty-second assessment: `incomplete` because recovery
      filtering hid a watch failure in a later clause. `_reports_watch_limit`
      now scans the clauses after recovery wording, while disk evidence still
      skips the whole recovery line. Matcher, execution, and pipeline
      regressions cover the split-stream case.
- [x] 2026-11-29 Twenty-third assessment: `incomplete` because a watch failure
      before recovery wording was ignored. `_reports_watch_limit` now splits
      the line into clauses and scans each clause's text before its recovery
      phrase, so watch failures on either side count while a watch phrase
      inside the recovered condition stays handled.
- [x] 2026-11-29 Twenty-fourth assessment: `incomplete` because a disk failure
      before unrelated recovery wording was excluded with the whole line.
      Disk classification now judges each clause, removing only the recovered
      condition, so a write failure before or after it counts. Matcher,
      execution, and pipeline regressions cover the earlier-disk case.
- [x] 2026-11-29 Twenty-fifth assessment: `incomplete` because splitting every
      clause disconnected `error writing ...; code: ENOSPC`. Clauses outside a
      recovered condition are now joined into segments before judging, so a
      write error and its reported code stay connected, while an identifier
      mention remains excluded. Matcher, execution, and pipeline regressions
      cover both cases.
- [x] 2026-11-29 Twenty-sixth assessment: `incomplete` because a joined
      segment was rejected whenever it contained any watch warning, hiding an
      independent write failure on the same line. The blanket guard is gone;
      the watch-limit rules now suppress only errno-only evidence, while an
      explicit write failure beside a warning still counts. Matcher, execution,
      and pipeline regressions cover the same-line case.
- [x] 2026-11-29 Twenty-seventh assessment: `incomplete` because a write verb
      in an unrelated clause validated a watch failure's disk phrase. Beside a
      watch limit, a disk phrase now counts only when the same clause reports
      the write failure. The same-line genuine-write case still allows the
      stop. Matcher, execution, and pipeline regressions cover the watch-only
      case.
- [x] 2026-11-29 Twenty-eighth assessment: `incomplete` because the ENOSPC
      branch still accepted a write verb elsewhere in the segment. Beside a
      watch limit, an ENOSPC report now needs the write report in the same
      clause. Regressions cover the watch-only ENOSPC case; the genuine
      same-clause write case still allows the stop.
- [x] 2026-11-29 Twenty-ninth assessment: `incomplete` because a write error
      and its code in adjacent clauses were split beside a watch warning.
      Beside a watch limit, an ENOSPC report outside the watch clause now
      accepts a write context in its own or immediately preceding clause,
      while a report inside the watch clause stays excluded.
- [x] 2026-11-29 Thirtieth assessment: `incomplete` because a create verb
      describing the watch operation validated its own errno. A clause that
      matches a watch-limit report is now excluded from both the same-clause
      phrase rule and the preceding-clause association. Matcher, execution,
      and pipeline regressions cover the watch-creation case.
- [x] 2026-11-29 Hosted formal review round 2: cleanup outcome documented
      consistently; the plan no longer promises a rerun and now separates
      phrase from `ENOSPC` evidence; `TempDirProbe.selectable` aligns fallback
      selection with `tempfile`'s rejection of cleanup failures; and the phrase
      branch combines with an independent `ENOSPC` write report. The
      within-invocation finding is re-answered with the r31/r32 assessment
      evidence.
- [x] 2026-11-29 Thirty-third assessment: `incomplete` because a missing probe
      file was treated as a successful cleanup. `tempfile` rejects any unlink
      failure, so a missing probe file is now a cleanup rejection; the named
      TMPDIR and conventional-candidate paths both continue to the low
      fallback, and tests cover both error types.
- [x] 2026-11-29 Thirty-fourth assessment: one documentation defect, no
      additional confirmed runtime defect. `TempDirProbe.selectable` now says
      the selector continues past a cleanup rejection, and the conventional
      selector test covers both `PermissionError` and `FileNotFoundError`.
- [x] 2026-11-29 Pre-merge architecture refresh: `disk_space.py` is now pure
      policy, the probes and measurements moved to `disk_probe.py`, the output
      classifier moved to `exhaustion.py`, and byte rendering moved to
      `formatting.py`. `probe_conventional_temp_dirs` returns a
      `TempDirSelection` with its errors instead of logging internally.
      `HookError` gained `disk_exhausted`, set by the adapters, and
      `failure_policy` reads only flags. The 0.2.0 migration note documents the
      disk-space guard, exhaustion allow, and per-target invocation.
- [x] 2026-11-29 Pre-merge architecture follow-up: added the narrow
      `TempFilesystem` port with `SystemTempFilesystem` as the real adapter and
      `FakeFilesystem` in tests; `prepare_run_stop_checks` accepts an injected
      port. This completes the dependency-injection item from the Unit
      Architecture check.
- [x] 2026-11-29 Thirty-seventh assessment: two findings, both repaired. The
      Netsuke adapter now classifies raw and ANSI-stripped stdout and stderr
      with shared watch-limit correlation, matching the target runner, and
      `HookError` from enumeration carries that flag. The migration note now
      separates disabling the pre-check from disk-exhaustion classification.
      Driver and pipeline regressions cover both cases.
- [x] 2026-11-29 Thirty-eighth assessment: no additional confirmed runtime
      defect. The only finding was a stale `reports_disk_exhaustion` docstring;
      it now describes flags set by both adapters.
- [x] 2026-11-29 Thirty-ninth assessment: no additional confirmed runtime
      defect. The failure-policy docstring now says command results are
      classified from the full captured streams before truncation.
- [ ] Hosted CI green, readiness, formal review, merge.

## Surprises & discoveries

- The worktree's `.venv` had been created with a free-threaded Python 3.15 that
  cannot build `cffi` for `github3.py` because the host has no libffi headers.
  Recreating it with Python 3.14.7 satisfied `uv sync --locked`, so this was an
  environment repair rather than a dependency change.
- pytest's bundled ruff rules (`PT011`, the "patch with a lambda" rule) apply to
  tests: a stubbed `shutil.disk_usage` has to be a named function or
  `return_value=`, and a literal `/tmp` in test data trips the hardcoded-temp
  rule, so the tests use neutral paths such as `/scratch`.
- `QualityEvaluation.blocked` had to stay the single blocking predicate rather
  than gaining a parallel "allow" flag, so `run_quality_checks_if_needed` could
  keep returning `None` for "nothing to report" while a new `QualityStop`
  carries the notice.
- `tempfile.gettempdir()` proves a candidate by writing to it, so it raises
  `FileNotFoundError` exactly when the disk is full. Reading it during
  `parse_env` would have crashed the hook in the scenario this change exists
  for. Resolution now yields no candidate instead, and only for a launch that
  named neither variable.
- An escape sequence written *inside* the exhaustion phrase splits it, so a
  raw-only match misses it: `No space left on \x1b[31mdevice` does not match,
  but its stripped form does. Classification now checks both forms.
- A single grouped invocation can hide a genuine failure beside a real write
  failure. The original-issue assessment made this a blocking finding, so
  targets now run one per invocation; the repeated prerequisites are the
  accepted price of attribution.
- Text classification has no natural stopping point, but the assessment made
  the requirement concrete: reject quoted expectations, identifier mentions,
  traceback excerpts, and watch-limit reports. The final matcher uses a small,
  tested set of evidence rules rather than a list of blocked words.
- `tempfile.gettempdir()` proves a candidate by writing to it, so a full
  `/tmp` makes it return a writable fallback such as `/var/tmp`. Probing only
  that result would miss the volume a tool writing to `/tmp` hits. Every
  standard candidate that exists is measured instead.

## Decision log

- **Two independent checks, not one.** A pre-check cannot see a disk that fills
  during the run, and output classification cannot report why the gates never
  started. Both are kept; they share the pattern and the formatter.
- **Notice on standard error.** Claude Code reads the decision from standard
  output. A notice there could be parsed as a malformed decision, so notices
  use standard error, which also matches the existing `logger.warning`
  diagnostics.
- **A policy value on the preparation boundary.** `FreeSpacePolicy` groups the
  floor with the directories, so "no probe" is a missing policy rather than a
  sentinel threshold, and two optional settings do not exceed the configured
  argument limit. `None` skips the probe.
- **`QualityStop` as a distinct outcome.** Returning a sentinel `HookState`
  would have made "blocked" ambiguous with "nothing to report"; a separate type
  keeps the orchestrator's match exhaustive.
- **Classify from raw and stripped output.** The raw text keeps evidence that
  stripping would remove; the stripped text rejoins a phrase split by an escape
  sequence. Only afterwards is the capture truncated. The flag is `False` for a
  zero exit, so a successful command that mentions ENOSPC cannot allow a stop.
- **Require evidence that a write failed, and attribute it per target.** The
  original-issue assessment rejected a purely textual matcher because a passing
  target's marker or a quoted expectation could suppress a real failure. Two
  changes resolve it. Every selected target now runs as its own invocation, so
  one target's output cannot be attributed to another's exit status. The
  matcher also requires evidence: `No space left on device` and `os error 28`
  on a non-expectation line; `ENOSPC` only as a whole line or in a report shape
  beside an error, write, or disk word and without an identifier-mention
  phrase. Expectation lines and inotify watch-limit reports are rejected first,
  indented traceback source excerpts are skipped while the unindented exception
  line and pytest's `>`-marked source line are skipped while the unindented
  exception line is still judged, and `ERROR ENOSPC` is a report shape. The
  per-target cost — repeated driver startup and shared prerequisites — is
  accepted for the attribution guarantee. Within one invocation, where a marker
  may come from a prerequisite, the failure is deliberately treated as
  indeterminate; a later turn may re-run it, but that is not guaranteed. Text
  cannot attribute it further.
- **Probe the selected temporary directory and the conventional one.** The
  function proves a candidate by writing a file, so a full `/tmp` makes it
  return a writable fallback such as `/var/tmp`; probing only that result would
  miss the volume a tool writing to `/tmp` directly hits. Probing every
  standard candidate, however, lets an unused `/var/tmp` skip the gates when
  the selected directory has space. The conventional directory is therefore
  measured only when a probe write to it fails with `ENOSPC`, which covers a
  full `/tmp` behind a writable fallback and excludes an inaccessible or unused
  volume.
- **Separate environment queries from write probes, and keep the state model
  free of disk policy.** CodeRabbit's pre-merge architecture checks flagged
  that query-named functions wrote probe files, and that `state.py` imported
  disk policy and classified output text. `resolve_temp_dirs` is now a pure
  mapping query. `probe_temp_dir` is the one explicit, fallible write probe and
  returns a `TempDirProbe` with its outcome and error.
  `select_conventional_temp_dirs` uses it to choose the build's fallback. The
  blocking decision moved to `failure_policy.py`, a pure module that
  `QualityEvaluation` delegates to, and the default threshold moved to
  `config.py`. This keeps the domain model data-only and makes the one
  filesystem-writing step visible in its name and return type.
- **Anchor relative temporary paths to the repository.** `parse_env` runs before
  the repository is known, so resolving there would use the launcher's
  directory while builds run in the repository. Resolution happens at probe
  time instead.
- **Probe every named temporary volume, not one.** The issue names
  `CLAUDE_CODE_TMPDIR` as an override, but build children inherit `TMPDIR`
  unchanged. Measuring both volumes is conservative in the safe direction: it
  can skip gates that might have failed, never block on a volume no process
  writes to. A process read also includes the platform default.
- **An unavailable temporary directory is unknown, not a crash.**
  `tempfile.gettempdir` proves a candidate by writing to it and raises when
  none is usable, which is exactly the full-disk case. The resolver returns no
  candidate instead, and the repository volume is still probed.
- **Skip branch gates on an indeterminate quality result.** They could block on
  the same full disk, which is exactly the loop this change removes.
- **Classify each captured stream on its own.** A traceback split across
  standard error and standard output must not lend its marker to a neighbouring
  watch-limit line in the other stream. Watch-limit evidence is still gathered
  across both streams, because a split watch report is one fact; the phrase
  evidence itself is judged per stream.
- **Treat recovery wording as handled evidence.** A line such as
  `prerequisite: recovered from No space left on device` records a condition
  the process already survived. Counting it would let a passing prerequisite
  mask a later ordinary lint failure in the same invocation. A write word
  inside the recovered condition (`recovered from write failure: ...`) still
  describes that handled condition; only a separate later clause reporting its
  own write failure is evidence.
- **Collect watch-limit evidence only from report lines.** The disk classifier
  already skipped source excerpts, expectation lines, and recovery messages,
  but the cross-stream watch-limit scan did not. A test quoting the watch-limit
  phrase could therefore mark a genuine disk report as watch-limit noise. The
  same exclusion now applies before watch evidence is collected, while the
  correlation across streams is kept. The exclusion suppresses errno-only
  evidence, not an explicit write failure that shares the line with a warning;
  a disk phrase counts only when its own clause reports the write failure, and
  an `ENOSPC` report counts when its own or immediately preceding clause does;
  neither counts when that clause is itself the watch report. That keeps a code
  in the next clause connected without letting a watch operation's own verb
  validate its errno. A recovery line is the exception: each of its clauses is
  scanned up to its recovery phrase, so a watch failure before or after the
  recovered condition counts, while a watch phrase inside that condition stays
  handled.
- **Judge each clause on its own, excluding only the recovered condition.**
  A write word in one clause and an `ENOSPC` identifier mention in another must
  not combine into a write failure. Conversely, a genuine disk failure before
  unrelated recovery wording must not be discarded with the whole line.
  Classification splits the line on sentence or semicolon breaks, removes only
  the text of a recovered condition, and joins the remaining clauses before
  judging them. That keeps a write error and its reported code connected while
  still excluding an identifier mention.
- **Measure the build's effective fallback, not the first full candidate.**
  `tempfile` skips a candidate whose write probe fails, so returning that
  candidate measured a volume the build would not use and could miss a low
  writable fallback. Selection now returns every full candidate it meets before
  the first selectable one, plus that fallback, so both kinds of volume are
  measured; the full and cleanup-rejected candidates are returned alone when
  none is selectable. `tempfile` rejects a candidate whose close or unlink
  raises, including a probe file another cleaner removed, so a cleanup failure
  does not end the search; the candidate's volume is still measured and the
  cleanup error is logged.
- **Share stream classification across every adapter that raises errors.**
  The target runner already classified raw and ANSI-stripped streams with
  cross-stream watch correlation. The Netsuke enumeration adapter built one
  combined message, so an escape inside a watch phrase could hide the watch
  limit or hide a disk phrase. `streams_report_exhaustion` now lives in
  `exhaustion.py` and both adapters use it; `classified_error` accepts the
  captured streams.
- **Keep domain policy free of infrastructure and text parsing.**
  `disk_space.py` holds only pure values and the threshold; probes live in
  `disk_probe.py`; the classifier lives in `exhaustion.py`. `HookError` carries
  the adapter's `disk_exhausted` classification, so `failure_policy` never
  imports the classifier. `probe_conventional_temp_dirs` returns its probe
  errors in `TempDirSelection`, matching `TempDirProbe` and `SpaceCheck`.
  Volume measurements and write probes are reached through a narrow
  `TempFilesystem` port, injected at `prepare_run_stop_checks`.
- **Report cleanup failures beside a confirmed full outcome.**
  `TempDirProbe.cleanup_error` keeps the probe-file cleanup failure visible
  without replacing the `ENOSPC` write error or downgrading `full` to
  `unusable`.

## Outcomes & retrospective

The hook now distinguishes "the change is wrong" from "the machine cannot
answer". Quality failures keep their authority; disk exhaustion allows the stop
once, with a message a person can act on.

Lessons worth keeping:

- A test suite that reads ambient machine state silently becomes
  environment-dependent; the autouse fixture is now the guard.
- The `No space left on device` family is not one string. Matching all three
  documented spellings, word-bounded, was necessary for the child-process test
  that prints the GNU spelling while Rust tools print `os error 28`.
