# ADR 0081: Sandbox-run observability — partial flush and byte-level liveness in run log and record

Status: Accepted (2026-12-14; root-cause half of #427)

Implements ADR 0035 decision 2 for one-shot backends with byte-level evidence (Decision 3);
it does not amend ADR 0035.

## Context

Sandboxed one-shot CLI runs (opencode/claude_code/codex/copilot in a container or pod)
were unobservable in flight: on a hang the step timeout discarded the CLI's buffered
stdout/stderr unflushed. Every hang produced the same undiagnosable
`agent timeout … unknown` signature (#427).

## Decision

1. **Incremental drain with snapshots, flushed to run log and record.** `_PipeDrain`
   reads stdout/stderr in reader threads (fallback to `communicate()` for processes
   without streams, closing the pipes after EOF like `communicate()` did) and
   continuously tracks the last-activity time and byte count. A snapshot (bounded
   stdout/stderr tails, idle seconds, byte count; the tail is sliced inside the lock)
   is available while the process runs and is flushed into the poll result on stale,
   failure and cancel (before the kill and refreshed after EOF). The agent step emits
   the tails and liveness into the run log and carries the triage evidence — partial
   tail, idle/byte counts, pod diagnostics (Decision 4) — capped and redacted in the
   step record's `output`, so the record itself answers "what did it print, was the
   pod OOMKilled/restarted, was the session alive?" without the log. Typed
   step-record fields (no Kubernetes substrate name in the core model) stay with
   #472, together with their contract tests. The execution-side `diagnostics()`
   itself is an optional port extension (ADR 0075): the Kubernetes adapter
   implements it, host/Docker report nothing.
2. **Byte-level liveness for every one-shot backend, retryable.** Staleness in the
   one-shot poll loop is the time since the last byte on either stream, not the
   session's total age, so a slowly producing backend (a slow local model included)
   is never killed for being slow overall. opencode and Claude Code no longer opt
   out (`_stale_after()` returns the step's `stale_after` like every other one-shot
   backend, #466): a silent session fails `retryable` and the existing agent-step
   retry (`step.retries`) restarts it. The only opt-out left is explicit operator
   configuration — a step's `stale_after: 0` disables the check; the step timeout
   remains the backstop either way. Two backends that can be silent *while working*
   (claude_code, opencode_cli: a long tool execution, a slow first token) floor the
   effective window at 1800 s (`SILENT_TOOL_STALE_FLOOR_S`), so a merely silent-but-
   working session is not killed and restarted into the same long silent step;
   operators set `stale_after` above the longest expected silent tool to extend it.
3. **Timeout classification from byte evidence (ADR 0035 decision 2, unchanged).**
   The flushed partial output and liveness counts go to the run log and, capped, the
   step record's `output`. At a one-shot step timeout that evidence now decides the
   class the way ADR 0035 prescribes for observable sessions: no bytes at all, or
   none within the effective staleness window (Decision 2, floor included) → `transient` (hanging session); bytes still
   flowing → `outcome` (still working). Without any snapshot the timeout stays
   `unknown` (ADR 0035 decision 4: no guess). The classification window is computed
   once per path — `stale_after` for observable sessions, the floored window of
   Decision 2 for one-shot backends, the whole run when `stale_after: 0` opts out — so an opted-out but actively working
   observable session is not misclassified `transient` by a zero window.

4. **Pod/execution diagnostics captured before the discard.** On a non-zero end the
   Kubernetes client captures the pod's status summary (phase, per-container
   restart count, state/lastState terminated reason — `OOMKilled` included) onto its
   stderr sink before deleting the pod. The container log is not captured: its main
   process is the hold loop, the CLI output arrives over the exec stream and is
   already in the snapshot (no `pods/log` permission). An OOM kill that takes only
   the CLI and leaves the container running is not visible in the pod status; reading
   the cgroup's `memory.events` is left to #284. The poll extracts that block
   from the *untruncated* stderr into the separate `execution_diagnostics` key — the
   bounded `stderr_tail` alone could cut
   the marker/status summary off behind later output — and the agent step emits
   the full block in log and record (the truncated
   copy inside the stderr section is dropped). Only when the client wrote none does
   poll ask the still-live execution; re-querying a pod the client already deleted
   would only add misleading `… unavailable` lines. On cancel/timeout the client is
   killed with its group, so the server instead reads the same diagnostics through
   the execution's optional `diagnostics()` before `discard()` deletes the pod, and
   the agent step emits them with the failure evidence. Both paths are best effort
   (an unavailable part degrades to an `… unavailable` line) and bounded. Typed
   step-record fields (`execution_diagnostics` naming) stay with #472; until then
   the diagnostics ride the record `output` text.

Per-step resource history (cgroup throttling, memory over time, network) and full
transcripts stay with the profiling umbrella #284 (Prometheus/cAdvisor) and #472;
the idle/byte evidence here is the in-run triage minimum, not a metrics system.

## Consequences

- Known limitation: a step whose timeout is shorter than the staleness window (1800 s for
  claude_code/opencode_cli, so the 900 s review steps of #427) gets evidence and a class,
  but no restart: a step timeout is not retried inside the step.
- A hang now leaves evidence in the run log *and* the run record: last CLI output,
  idle/byte counts, and the pod's status captured before its deletion — enough
  to triage (including "was the pod OOMKilled/restarted?") from the record alone,
  without the pod still existing or the log at hand.
- A stalled one-shot session (opencode/claude_code included) fails `retryable` after
  `stale_after` silent seconds and the existing `step.retries` restart fires, instead
  of running unobserved into the step timeout; a timeout that still beats staleness
  classifies from the byte evidence (`transient`/`outcome`, ADR 0035).
- Raw agent output (up to 4000 chars per stream) now enters the run log and the
  record `output` on failure with pattern-based redaction; as with ADR 0026,
  pattern redaction can miss secrets in novel formats (false negatives accepted
  for this evidence).
