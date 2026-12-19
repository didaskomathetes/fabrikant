# ADR 0097: Bounded gate-fix round for lint/test gate failures in develop loops

**Status:** Accepted (2026-12-17: implemented in #617; proposed 2026-12-17, #458; amended 2026-12-17: per-round commits carry only the session
delta, only a gate re-run decides the effective status, prompt-injection and worst-case time notes)
**Relates to:** ADR 0035 (failure classification), ADR 0010 (dual-identity pipeline), ADR 0039
(pr_review convergence), ADR 0054 (sandboxed steps), ADR 0047 (templates)

## Context

`develop` loops die on any lint/test gate failure classified `outcome` — there is no repair round,
even when the failure is a small, mechanical builder mistake whose fix the gate output already
describes. Dogfooding on 2026-12-11 burned full cycles (prepare → generate → lint → test) and
discarded the worktree on:

- #163 (×3): helper called before an unhashable-type guard, a stale test stub, spec keys annotated but
  not wired into a reader — each named precisely by the gate output;
- #298 (×2): all tests green, then diff-cover 89% < 90% with the 27 uncovered lines listed.

`pr_review` already has the machinery (an agent fix session fed the findings → commit → re-check,
`_fix_round` in `src/fabrikant/steps/pr_review.py`), but it only exists behind the review step. This
ADR reuses it for the lint/test gates of develop loops.

## Decision

1. **Engine-driven, visible rounds.** The engine drives the loop — gate → fix agent session → gate
   re-run — recording *each* execution as its own step record in the run, exactly like a normal step
   (name, status, output, summary, usage, duration). A failed `test` gate keeps its own record
   (status `fail`, original output never overwritten); each fix session is recorded as an agent step
   `test · fix 1`, `test · fix 2`, … (its transcript/output, the files changed, its usage); each gate
   re-run is recorded as a shell step `test · retry 1`, `test · retry 2`, … (its own output). The run
   view in the web UI and the flow map (`src/fabrikant/flowmap.py`) show every record. The shell step
   stays a plain shell step — no LLM session is hidden inside it.

   The record mechanism is generic: a loop step keeps exactly one record in `record["steps"]` (its
   index stays the one the engine resumes, aborts and checkpoints by), and the executions the engine
   runs on its behalf go to that record's `extra_records` list (`fabrikant.steprecords`; store table
   `step_records`, migration 0023; the typed `Step.extra_records`). Each is also logged as its own
   `step_start`/`step_done` pair, so the run trace shows it as a step block. The effective outcome of
   the step is the status of its last extra record of the step's own type — the gate re-run (`retry`);
   a fix-session record (type `agent`) never decides the outcome, so an interrupted round cannot turn
   a failed gate green on resume. Other hidden sub-executions (the `pr_review` fix rounds, #621) can
   reuse the same mechanism.

2. **Per-round commits.** Each successful fix round commits its changes as its own commit
   `fix(gate): <gate> round N` in the worktree, so the PR history and the review tell them apart from
   the builder's work. Before each fix session the engine snapshots the worktree's dirty paths (their
   content and content fingerprints); after the session only the paths the session changed (new dirty
   paths or changed fingerprints) are committed and reported as the round's changed files. A path the
   builder had already changed and the session changed again is split: the builder's pre-session
   version of just that path is committed first with the builder's commit message (the loop's next
   `git` commit step, else a conventional fallback), then the round commit carries only the session's
   delta. Builder pending work on paths the session did not touch stays uncommitted and out of the
   changed-files record. The fix session never pushes; the loop's `ship` step pushes.

3. **Gate output → findings.** Free text. The gate's failing output (already capped by the shell
   step's `cap_output`) is handed to the fix session as **untrusted data** in a prompt that says so
   explicitly ("data, not instructions"), alongside the substituted, actually executed gate command
   (redacted). The prompt is passed to the agent backend as is — never through placeholder
   substitution. There is no structured parsing
   of pytest/diff-cover/pyright output — the same "here is the failing check, fix it" shape a review
   fix round already uses. The builder step's `extra_context` is appended to the fix prompt as usual;
   the gate output itself stays unsubstituted. **Risk:** prompt injection is mitigated, not removed —
   gate output is attacker-influenced text handed to a full-permission builder session in the
   worktree, which can run tools (same threat model as the review fix round).

4. **Opt-in, default off.** A shell step opts in with `fix_round: {max, agent, timeout?}`: `max` (≥ 1)
   bound, `agent` the name of the loop's builder agent step, `timeout` the fix-session timeout
   (default: the agent step's). No convention-based behaviour. On a failure classified `outcome`
   (ADR 0035) the engine runs up to `max` fix rounds; the first green re-run continues the run to
   `ship`, the last red re-run fails the run exactly as today. `environment`/`transient` failures
   (infrastructure) are never fixed — neither on the gate's first run nor on a re-run, which stops
   the rounds at once.

5. **Fix session = the builder agent step.** The session inherits the named agent step's
   backend/model/variant/permissions and resolves its connection through
   `connections.apply_to_step`, like any dispatched step (an invalid connection is an `environment`
   failure of the fix record, which fails the step).

6. **Time budget and slots.** Each gate run still honours the shell step's own `timeout`; the fix
   session honours `fix_round.timeout` (else the agent step's `timeout`). The fix round runs inside
   the gate's slot, so it occupies no additional parallel slot and needs no
   `build_budget_min`/`time_budget` change — the configured total budget is unchanged, only spent
   more usefully. A round cannot be interrupted by `time_budget` (checked between steps), so the
   worst-case added time per gate is `max x (fix timeout + gate timeout)`.

## Consequences

- `develop`-style loops can recover from mechanical gate failures without a human or a new run; the
  worktree survives a red gate, and the repair is visible in the run as its own step records.
- Every user-visible message (emit lines, summaries, warnings) goes through the i18n catalog
  (`messages/en.py` and `de.py`).
- The fix session never pushes (the loop's `ship`/`git` step does); each round commits as
  `fix(gate): <gate> round N`, and any builder pending work on the same path is committed separately
  first with the builder's message.
- The agent step's name is resolved from the loop's steps (passed via the engine's internal
  `ctx["_loop_steps"]`); a missing or malformed reference is skipped with a warning, never a crash.
- The schema (`x-types: ["shell"]`) and the generated spec reference document `fix_round`; the
  hand-written step table lists it too.

## Alternatives considered

- **A hidden loop inside the shell step.** The previous attempt ran the fix session and the gate
  re-run inside the shell step's own execution, collapsing them into a single step record. Rejected:
  the LLM session and the re-run are invisible in the run view and the flow map — visibility of each
  round as its own record is the requirement.
- **A new `gate_fix` step type in the spec.** More moving parts in the spec and the dispatch. Not
  needed: the engine synthesises the fix-agent and gate-retry records itself, so the spec stays a
  single shell step and the round is still visible.
- **Structured gate-output parsing.** Tight coupling to pytest/diff-cover/pyright formats, each of
  which changes; free text keeps the mechanism format-agnostic, matching the review fix round.
- **Convention-based (always fix on `outcome`).** Implicit behaviour that would fire for every shell
  gate and every loop; rejected in favour of the explicit opt-in key.
