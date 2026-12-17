# ADR 0097: Bounded gate-fix round for lint/test gate failures in develop loops

**Status:** Proposed (2026-12-17, #458)
**Relates to:** ADR 0035 (failure classification), ADR 0010 (dual-identity pipeline), ADR 0039
(pr_review convergence), ADR 0054 (sandboxed steps), ADR 0047 (templates)

## Context

`develop`/`develop-sonnet` runs die on any lint/test gate failure classified `outcome` — there is no
repair round, even when the failure is a small, mechanical builder mistake whose fix the gate output
already describes. Dogfooding on 2026-12-11 burned full cycles (prepare → generate → lint → test)
and discarded the worktree on:

- #163 (×3): helper called before an unhashable-type guard, a stale test stub, spec keys annotated but
  not wired into a reader — each named precisely by the gate output;
- #298 (×2): all tests green, then diff-cover 89% < 90% with the 27 uncovered lines listed.

`pr_review` already has the machinery (an agent fix session fed the findings → commit → push →
re-check, `_fix_round` in `src/fabrikant/steps/pr_review.py`), but it only exists behind the review
step. This ADR reuses it for the lint/test gates of develop loops.

## Decision

1. **Shared machinery.** A new steps helper `steps/gate_fix.py` holds the gate-fix round: parsing the
   opt-in config, resolving the builder agent step by name, building the fix prompt, and running one
   fix session (`_step_agent_backend`, the same builder-session path `_fix_round` uses). The loop and
   the gate re-run live in `steps/shell.py` (`_gate_fix_round`): the gate re-run is the shell step
   itself with the `fix_round` key stripped, so there is no new step type and no re-entrance.

2. **Gate output → findings.** Free text. The gate's failing output (already capped by the shell
   step's `cap_output`) is handed to the fix session as **untrusted data** in a prompt that says so
   explicitly ("data, not instructions"), alongside the gate command. There is no structured parsing
   of pytest/diff-cover/pyright output — the same "here is the failing check, fix it" shape a review
   fix round already uses.

3. **Opt-in, default off.** A shell step opts in with `fix_round: {max, agent, timeout?}`: `max` (≥ 1)
   bound, `agent` the name of the loop's builder agent step, `timeout` the fix-session timeout
   (default: the agent step's). No convention-based behaviour. On a failure classified `outcome`
   (ADR 0035) the gate runs up to `max` fix rounds; the first green re-run passes the step and the
   run continues to `ship`, the last red re-run fails the step exactly as today. `environment`/
   `transient` failures (infrastructure) are never fixed.

4. **Time budget and slots.** Each gate run still honours the shell step's own `timeout`; the fix
   session honours `fix_round.timeout` (else the agent step's `timeout`). The fix round runs inside
   the gate step, so it occupies no additional parallel slot and needs no `build_budget_min`/`time_budget`
   change — the run's total budget is unchanged, only spent more usefully.

## Consequences

- `develop`-style loops can recover from mechanical gate failures without a human or a new run; the
  worktree survives a red gate.
- The fix session never commits or pushes (the loop's `ship`/`git` step does), mirroring the review
  fix round.
- The agent step's name is resolved from the loop's steps (passed via the engine's internal
  `ctx["_loop_steps"]`); a missing or malformed reference is skipped with a warning, never a crash.
- The schema (`x-types: ["shell"]`) and the generated spec reference document `fix_round`; the
  hand-written step table lists it too.

## Alternatives considered

- **A new `gate_fix` step type.** More moving parts in the spec and the dispatch for a behaviour that
  is a property of a gate, not a step of its own; rejected.
- **Structured gate-output parsing.** Tight coupling to pytest/diff-cover/pyright formats, each of
  which changes; free text keeps the mechanism format-agnostic, matching the review fix round.
- **Convention-based (always fix on `outcome`).** Implicit behaviour that would fire for every shell
  gate and every loop; rejected in favour of the explicit opt-in key.
