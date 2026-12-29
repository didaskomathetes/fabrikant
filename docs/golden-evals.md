<sub>📚 [Docs](README.md) › [Agents](README.md#-agents)</sub>

# Golden Runs & Eval

Golden runs pin the **stable outcome** of a loop as a reviewable, committed
baseline and, after a pipeline/spec change, check whether the loop regressed.
ADR 0065 (harness) + ADR 0068 (run-store mark + `eval --golden`).

## Concept

- **Golden** = `projects/<project>.golden.json`, kept *next to the spec* and a
  source-control artifact: reviewable, diffable, versioned like code. An old
  baseline is a visible change, not silent drift.
- Only the **stable, decision-relevant surface** is captured: run `status` +
  per step `status`/`verdict`. Never volatile LLM free text (`summary`),
  durations, or token counts — they would make the gate flaky. A vacuous pass is
  still flagged by comparing the re-executed step's duration with the baseline
  run record's duration (below 1/10 is a regression; only baselines of at least
  1 s are judged, so sub-second load jitter is not flagged); a baseline step
  without a duration is not flagged.
- The golden also records the baseline's **sandbox/runtime configuration**
  (sandbox on/off, runtime, effective image). Eval and replay refuse with exit
  `2` when the current configuration differs. If a golden or run record predates
  this field (configuration unknown), eval and replay refuse too; pass
  `--allow-unknown-environment` to run anyway (prints a warning; the eval report
  states the comparison is not environment-checked). Re-capture the golden from
  a run that recorded its sandbox configuration. Runs also record the resolved
  base `sandbox_image` reference in the record details (per-step `image:`
  overrides are in `sandbox.step_images`); a changed image is part of the sandbox
  configuration, so eval and replay refuse it as an environment mismatch (exit
  `2`) before execution instead of comparing it like-for-like.
- **Eval** = a real re-execution of the loop with the pinned inputs of the
  baseline run (via replay, ADR 0061). `diffs == []` → no regression. A changed
  `spec_hash` is *expected* (that is exactly when you eval) and not an error —
  only the outcome comparison decides.

## Workflow

### 1. Capture a baseline

After a known, signed-off run:

```sh
fabrikant golden capture <project> <loop> <run-id> [--name N]
```

Creates `projects/<project>.golden.json` (default name = loop name).
**Best-effort mark:** the run record in the store gets `golden = <name>`
(ADR 0068). Without a run store (e.g. a CI runner without `runs/`) the mark is
skipped — the sidecar file stays the review source. Re-capturing a golden with
a different run moves the mark to the new run.

### 2. Show baselines

```sh
fabrikant golden show <project> [<name>]
```

Lists the goldens of a project (name, loop, baseline run, `spec_hash`,
expectation).

### 3. Run the eval

Two equivalent forms:

```sh
# explicit
fabrikant eval <project> <loop> [--name N] [--yes]

# via the baseline run (ADR 0068) — project/loop/name resolved from the store
fabrikant eval --golden <run-id> [--yes]
```

`--golden` cannot be combined with `project`, `loop` or `--name`, and it is
refused if the run is no longer the golden's current baseline (the golden was
re-captured since).

The eval re-executes the loop (all steps, side effects included — like replay)
and prints a report: changed `spec_hash`, status/verdict deviations per step,
vacuous-duration flags and `diffs`. A timed-out step of the evaluated run also
shows its recorded `timeout_reason` (`deadline` or `idle`) and, for `idle`, the
nodeids of the tests still running (information only; the comparison and result
do not change). An **environment mismatch** (different
sandbox configuration than the baseline) is refused before execution, never
reported as "no regression".

**Exit codes (CI contract):**

| Code | Meaning |
| ---- | ------- |
| `0`  | no regression (gate green) |
| `1`  | regression — the stable surface drifts from the baseline |
| `2`  | infrastructure/usage error or inconclusive (e.g. waiting for approval) |

Without `--yes` the eval asks before re-executing (required without a TTY,
since it is a real re-execution with side effects).

## CI gate (opt-in)

The eval does **not** run on every push/PR. It is an on-demand, blocking
statement: "this pipeline change did not regress my loops". The workflow file is
staged at [`ci/golden-eval.yml`](ci/golden-eval.yml) and is only moved to
`.github/workflows/golden-eval.yml` once the contributing App gets the
`workflows` write permission (ADR 0065, gap 3).

## Re-baseline

A regression (exit `1`) forces a deliberate decision: either the change is
correct → capture again (`fabrikant golden capture …`), or the change is a bug →
revert it. A golden is never "silently outdated" — drift is a visible, blocking
report.
