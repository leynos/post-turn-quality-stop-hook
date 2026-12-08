# Issue 32 mutation evidence

Evidence branch for PR #242, at head `ee044a7`. This branch is for inspection
only and is not intended to merge.

## Contents

- `run_isolated.py` — partitions the 8,730 mutant identities and runs one
  child per mutant, recording each exit code in a JSON checkpoint.
- `run_one_child.py` — puts `mutants/` first on `sys.path`, loads mutmut's
  persisted stats, sets `MUTANT_UNDER_TEST`, and restores it before every
  test through a small pytest plugin.
- `mutmut-results.txt` — raw `uv run --with mutmut==3.6.0 mutmut results
  --all true` output for all 8,730 mutants after the HEAD-only statuses were
  written into `mutants/*.meta`.
- `aggregate.txt` — the status summary derived from the same data.

## Result

`mutmut results --all true` produced 8,730 lines:

```text
   7042 killed
   1626 survived
     59 no tests
      2 check was interrupted by user
      1 timeout
```

Every symbol named by issue #32 has zero lines. The three replacement helpers
appear only as killed (43, 39 and 45).

## Deviation from a literal `mutmut run`

A literal `uv run --with mutmut==3.6.0 mutmut run` was attempted repeatedly at
`f02c52b` and at HEAD. The host terminates long background runs at session
boundaries, and mutmut 3.6.0 clears per-file statuses whenever it regenerates a
run, so a restarted run loses its completed work.

To obtain a HEAD-only result, the runner above executes each mutant in a fresh
child interpreter using mutmut's own `PytestRunner`, `load_stats()` and
`tests_by_mangled_function_name` test selection. This matches mutmut's fork
isolation: each mutant is applied by the trampoline in a fresh process, and an
environment-clearing test cannot mask it. The resulting exit codes were then
written back into `mutants/*.meta` and inspected with the planned
`mutmut results --all true` command.