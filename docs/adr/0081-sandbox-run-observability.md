# ADR 0081: Sandbox-run observability — partial flush, byte-level liveness, pod diagnostics

Status: Accepted (2026-12-12; implements the root-cause half of #427)

## Context

Sandboxed one-shot CLI runs (opencode/claude_code/codex/copilot in a container or pod)
were unobservable in flight: on a hang the step timeout discarded the CLI's buffered
stdout/stderr unflushed, the sandbox pod was deleted losing its logs and container
status, and no staleness check ran for backends whose `_stale_after()` returned `None`.
Every hang produced the same undiagnosable `agent timeout … unknown` signature.

## Decision

1. **Incremental drain with snapshots.** `_PipeDrain` reads stdout/stderr in reader
   threads (fallback to `communicate()` for processes without streams) and continuously
   tracks the last-activity time and byte count. A snapshot (bounded stdout/stderr tails,
   idle seconds, byte count) is available while the process runs and is flushed into the
   poll result / run log / step record on stale, failure and cancel (before the kill and
   refreshed after EOF).
2. **Byte-level liveness replaces age-based staleness for one-shot backends.** Staleness
   is the time since the last byte on either stream, not the session's total age, so a
   slowly producing local model is never killed for being slow overall. `OpenCodeCliBackend`
   no longer disables the check; a silent session fails `retryable` and the existing
   agent-step retry restarts it. Claude Code keeps its documented opt-out (step timeout
   is the backstop) but still flushes partial output on cancel/timeout.
3. **Pod diagnostics captured before discard.** The Kubernetes runtime exposes
   `diagnostics(session_id)` (bounded pod-log tail + container statuses incl.
   terminated reason/`OOMKilled` and restart count). It is read through an optional,
   duck-typed `diagnostics()` on the execution — the `Execution` port (ADR 0075) is
   unchanged, transports without diagnostics return `{}`. Capture happens before
   `finish()`/`discard()` deletes the pod, best-effort (never masks the real failure),
   and lands in the run log and the step record.

Per-step resource history (cgroup throttling, memory over time, network) stays with
the profiling umbrella #284 (Prometheus/cAdvisor); the idle/byte evidence here is the
in-run triage minimum, not a metrics system.

## Consequences

- A hang now leaves evidence: last CLI output, idle/byte counts, pod phase/status/log.
- Timeout classification improves from `unknown` to `transient` when the byte-level
  evidence shows a full staleness window of silence; stale sessions are retried.
- Pod log text is untrusted: it is bounded (tail lines/chars) and redacted like any
  other agent output before it enters the log/record.
