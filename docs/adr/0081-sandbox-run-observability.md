# ADR 0081: Sandbox-run observability — partial flush and byte-level liveness in the run log

Status: Proposed (2026-12-12; root-cause half of #427)

Implements ADR 0035 decision 2 for one-shot backends with byte-level evidence (Decision 3);
it does not amend ADR 0035.

## Context

Sandboxed one-shot CLI runs (opencode/claude_code/codex/copilot in a container or pod)
were unobservable in flight: on a hang the step timeout discarded the CLI's buffered
stdout/stderr unflushed. Every hang produced the same undiagnosable
`agent timeout … unknown` signature (#427).

## Decision

1. **Incremental drain with snapshots, run log only.** `_PipeDrain` reads stdout/stderr
   in reader threads (fallback to `communicate()` for processes without streams,
   closing the pipes after EOF like `communicate()` did) and continuously tracks the
   last-activity time and byte count. A snapshot (bounded stdout/stderr tails, idle
   seconds, byte count; the tail is sliced inside the lock) is available while the
   process runs and is flushed into the poll result / run log on stale, failure and
   cancel (before the kill and refreshed after EOF). No structured evidence is written
   to the step record — `idle_s`/`output_bytes` and the pod diagnostics (Decision 4)
   reach the run log through the poll result/`partial_output()`; typed step-record
   fields (`execution_diagnostics` naming, no Kubernetes substrate name in the core
   model) stay with #472, together with their contract tests. The execution-side
   `diagnostics()` itself is an optional port extension (ADR 0075): the Kubernetes
   adapter implements it, host/Docker report nothing.
2. **Byte-level liveness for every one-shot backend, retryable.** Staleness in the
   one-shot poll loop is the time since the last byte on either stream, not the
   session's total age, so a slowly producing backend (a slow local model included)
   is never killed for being slow overall. opencode and Claude Code no longer opt
   out (`_stale_after()` returns the step's `stale_after` like every other one-shot
   backend, #466): a silent session fails `retryable` and the existing agent-step
   retry (`step.retries`) restarts it. The only opt-out left is explicit operator
   configuration — a step's `stale_after: 0` disables the check; the step timeout
   remains the backstop either way.
3. **Timeout classification from byte evidence (ADR 0035 decision 2, unchanged).**
   The flushed partial output and liveness counts go to the run log (and, capped,
   the step `output` tail as before). At a one-shot step timeout that evidence now
   decides the class the way ADR 0035 prescribes for observable sessions: no bytes
   at all, or none within the staleness window → `transient` (hanging session);
   bytes still flowing → `outcome` (still working). Without any snapshot the
   timeout stays `unknown` (ADR 0035 decision 4: no guess).

4. **Pod/execution diagnostics captured before the discard.** On a non-zero end the
   Kubernetes client captures the pod's status summary (phase, per-container
   restart count, state/lastState terminated reason — `OOMKilled` included) and a
   capped log tail (`read_namespaced_pod_log`, `pods/log` added to the executor
   Role) onto its stderr sink before deleting the pod; the lines ride the drain
   into the run log. On cancel/timeout the client is killed with its group, so the
   server instead reads the same diagnostics through the execution's optional
   `diagnostics()` before `discard()` deletes the pod, and the agent step emits
   them with the failure evidence. Both paths are best effort (an unavailable part
   degrades to an `… unavailable` line) and bounded. Structured step-record fields
   (`execution_diagnostics` naming) remain run-log only here — the typed record
   half stays with #472.

Per-step resource history (cgroup throttling, memory over time, network) and full
transcripts stay with the profiling umbrella #284 (Prometheus/cAdvisor) and #472;
the idle/byte evidence here is the in-run triage minimum, not a metrics system.

## Consequences

- A hang now leaves evidence in the run log: last CLI output, idle/byte counts, and
  the pod's status/log captured before its deletion — enough to triage (including
  "was the pod OOMKilled/restarted?") without the pod still existing.
- A stalled one-shot session (opencode/claude_code included) fails `retryable` after
  `stale_after` silent seconds and the existing `step.retries` restart fires, instead
  of running unobserved into the step timeout; a timeout that still beats staleness
  classifies from the byte evidence (`transient`/`outcome`, ADR 0035).
- Raw agent output (up to 4000 chars per stream) now enters the run log on failure
  with pattern-based redaction; as with ADR 0026, pattern redaction can miss secrets
  in novel formats (false negatives accepted for log evidence).
