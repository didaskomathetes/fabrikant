# ADR 0081: Sandbox-run observability — partial flush and byte-level liveness in the run log

Status: Proposed (2026-12-12; root-cause half of #427)

Amends: ADR 0035 (failure classification) — see Decision 3.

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
   to the step record: `pod_diagnostics`/`idle_s`/`output_bytes` step fields and their
   migration were dropped in review — structured step-record evidence
   (`execution_diagnostics` naming, no Kubernetes substrate name in the core model)
   moves to 0.4.0 with #472, together with port-level `diagnostics()`/`partial_output()`
   and their contract tests.
2. **Byte-level liveness, staleness opt-outs unchanged.** Staleness in the one-shot
   poll loop is the time since the last byte on either stream, not the session's total
   age, so a slowly producing backend is never killed for being slow overall.
   `OpenCodeCliBackend._stale_after()` keeps returning `None` (owner decision: local
   models are slow; the step timeout is the limit), as does Claude Code's. A silent
   session of a backend with staleness enabled still fails `retryable` and the
   existing agent-step retry restarts it.
3. **Timeout classification unchanged (amends ADR 0035).** The flushed partial output
   and liveness counts go to the run log (and, capped, the step `output` tail as
   before) but do not reclassify a one-shot timeout: `timeout_kind(observable=False)`
   still yields `unknown`. This narrows ADR 0035's observable-evidence rule for
   one-shot backends until #472 adds structured evidence.

Pod log/status capture was designed and then dropped in review, and is deferred:
the sandbox RBAC grants `pods`/`pods-exec` but not `pods/log` (403 in a real
cluster), and the sandbox container's own log is empty anyway — the main process is
the hold loop while the CLI runs over the exec stream whose output the drain already
snapshots. If OOM evidence is needed later, the cgroup `memory.events` `oom_kill`
counter reachable via the already-granted exec access is the source to read.

Per-step resource history (cgroup throttling, memory over time, network) and full
transcripts stay with the profiling umbrella #284 (Prometheus/cAdvisor) and #472;
the idle/byte evidence here is the in-run triage minimum, not a metrics system.

## Consequences

- A hang now leaves evidence in the run log: last CLI output and idle/byte counts —
  enough to triage without the pod still existing.
- Raw agent output (up to 4000 chars per stream) now enters the run log on failure
  with pattern-based redaction; as with ADR 0026, pattern redaction can miss secrets
  in novel formats (false negatives accepted for log evidence).
- Timeout classification for one-shot backends deliberately stays `unknown` until
  #472; triage is human-driven via the log evidence.
