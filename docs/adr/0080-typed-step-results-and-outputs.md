# ADR 0080: Typed step results with declared outputs

**Status:** Accepted (2026-12-06; proposed 2026-12-04; amended 2026-12-10: SQL-only run store (#420))
**Relates to:** ADR 0034 (typed run model), ADR 0017 (`approval_when`), ADR 0078 (decision requests), ADR 0035 (failure classes), ADR 0061/0065
(replay, golden runs), ADR 0054 (sandbox). Issue #92 (typed poll result and run record in the engine).

## Context

Every step returns a plain dict (`ok`, `output`, `summary`, `verdict`, `done`, `approval`, `usage`, …) that the
engine reads key by key; the run record is typed only once it reaches the store (ADR 0034). Issue #92 tracks the
same gap for backend poll results.

Values that later steps can use reach the run context in three special ways: the `http` step's `emit:`, the
`llm` step's schema keys (`_inject_schema_keys`, which already refuses to overwrite an existing key), and the
`pr` step setting `pr_number`/`pr_url` itself. A `shell` step cannot hand anything on: it reports only its exit
code, its output and three markers (`::fabrikant-verdict::`, `::fabrikant-done::`, `::fabrikant-warning::`).
Specs work around it with files that every later step parses again, and an `approval_when` gate (ADR 0017) can
depend only on trigger variables, never on what a step found out (e.g. "this issue requires a trace run").

## Overview

```mermaid
flowchart LR
    S["step executes"] --> R["StepResult<br/>(status, summary, output, verdict,<br/>failure, usage, outputs)"]
    R --> V{"outputs declared<br/>in the spec? type ok?"}
    V -- "no, not gating" --> W["dropped + warning"]
    V -- "no, a gate depends on it" --> F["step fails or<br/>step_run request"]
    V -- "yes" --> C["run context<br/>steps.&lt;name&gt;.outputs.&lt;key&gt;"]
    C --> G["approval_when / templates<br/>of later steps"]
    R --> REC["run record + trace<br/>(replay, golden compare)"]
```

## Decision

1. **One typed `StepResult`** for every step type: `status`, `summary`, `output`, `verdict`, `failure`
   (ADR 0035), `usage`, `done`, `decision`, `outputs`. Steps return it instead of a dict; the engine stops reading
   ad-hoc keys. The backend poll result gets its own typed class in the same change (issue #92). `decision` asks
   for a decision request (ADR 0078): a step names the kind and its subject; the engine owns the request's id,
   status and source, so no step can fill in fields that belong to another kind or to fabrikant.

2. **Declared outputs.** A step declares the outputs it may produce, with a type:

   ```yaml
   - name: gates
     type: shell
     outputs:
       mode: {enum: [develop, analysis-only, blocked]}
       trace_run: {enum: [none, required]}
       runs: {int: {min: 1, max: 5}}
     cmd: python3 scripts/issue-gates.py {issue_number} --outputs
   ```

   Types: `enum`, `int` (with bounds), `bool`, `str` (with `max_len`, default 200), and `json`: a list or dict
   with limits on depth (`max_depth`, default 4) and encoded size (`max_bytes`, default 16 KiB), whose trust
   applies to the whole value (5). `json` values can be passed on and compared for presence, never substituted
   into `cmd`. An undeclared or invalid value is dropped with a warning; a declared output that the step does not
   produce is absent (templates referencing it fail the step as a missing variable, as today). Both rules yield
   to decision 5 for outputs a gate depends on.

3. **Namespace, no overwriting.** Outputs live under `steps.<step-name>.outputs.<key>` and are read-only: a step
   can never overwrite trigger variables (`issue_number`, `pr_head_ref`, …) or another step's outputs. The
   placeholder syntax gains dotted names for exactly this namespace (`{steps.gates.outputs.mode}`);
   `approval_when` accepts the same keys:

   ```yaml
   - name: trace-run
     approval_when: {steps.gates.outputs.trace_run: required}
   ```

4. **Transport per step type.** `shell`: lines `::fabrikant-output::<key>=<value>` on stdout (removed from output
   and summary, like the verdict marker). `http`: `emit:` becomes outputs. `llm`: schema keys become outputs.
   `pr`: `number`, `url`, `title` as outputs. `agent` with a result `schema` (ADR 0071): its validated keys become
   outputs, untrusted. `pr_review`: verdict and finding counts. The old flat variables (`pr_number`, emitted `http` vars, `llm`
   keys) stay as aliases for one release, with a validation warning, then go. So do the flat `decision_*` run
   variables with which ADR 0078 stage 1 hands a decision to the waiting run; the typed `StepResult.decision`
   replaces them (#340). An existing ADR 0071 or `llm` schema that no output type can express is rejected by
   `fabrikant validate` with a migration hint (e.g. "declare `findings` as `json`"), never dropped at runtime.

5. **Trust is a property of the output.** Each output carries `trusted` (bool). A step that reads untrusted input
   (issue or PR text, agent output, a sandboxed step) produces untrusted outputs by default; a spec can mark a
   `shell` step's outputs trusted only if the step is not sandboxed. The engine keeps refusing untrusted values
   inside `cmd` (as for `issue_body` today); comparing them in `approval_when` (string equality against
   spec-defined values) is allowed in one direction only: **an untrusted output may add a gate (a `step_run`
   decision request, ADR 0078), never waive one**, and a sandboxed step's outputs never decide that same run's
   sandboxing — agent code and prompt-injected text must not choose whether they are gated.
   - **Gates fail closed.** An output that an `approval_when` gate depends on is required: if it is missing,
     invalid or cannot be evaluated, the producing step fails or a `step_run` request is created (the gate's
     choice, default: request); it is never dropped into "condition false". Omitting `trace_run` does not
     remove the trace-run gate.
   - **Composition is monotonic.** Static gates (`approval: true`), tier gates and server policy are evaluated
     independently of outputs; the gates of a step are their union. An untrusted output can add a gate, never
     remove one that another source requires.

6. **Persisted and visible.** Outputs are stored with the step in the run record (a column or child table in the
   SQL store, ADR 0034) and shown in the run view and trace. Replay (ADR 0061) compares
   them; a golden baseline (ADR 0065) may pin selected outputs as expectations.

7. **Static checks.** `fabrikant validate` reports references to undeclared outputs, references to a step that runs
   later or not at all, and `approval_when` values outside an output's `enum`.

## Consequences

- Gates that depend on what a step found out become declarative `approval_when` gates with the normal approval
  flow, instead of scripts that re-derive and enforce decisions themselves.
- The three special variable paths collapse into one mechanism; aliases ease the migration of existing specs.
- A refactor across every step type and the engine (bigger than adding a marker), plus a run-store migration;
  staged: (1) `StepResult` + outputs for `shell`/`http`/`llm`/`pr`, (2) persistence + UI, (3) typed poll result.
- Dotted placeholders are a spec-language change; existing `{name}` placeholders keep working.
- Outputs do not make a value trustworthy: switches that weaken a security boundary (scope guard, running agent
  code with credentials) must still come from a trusted source (spec, maintainer-only labels), read into outputs.

## Alternatives considered

- **A `::fabrikant-set::name=value` marker writing flat context variables:** small, but needs an allowlist against
  overwriting trigger variables, has no types or static checks, and adds a fourth special path.
- **Files in the carry directory read by every later step:** what specs do today; no gating, decisions spread over
  scripts, and a sandboxed step can rewrite the file.
