# ADR 0083: Run Log Port — File and Database Adapters

**Status:** Proposed (2026-12-14; amends ADR 0034 decision 7 — needs approval; stage 2 of epic #114, ADR 0075)
**Affects:** ADR 0034 (decision 7: run logs remain files), ADR 0038 (live streaming reads through the port),
ADR 0075 (stage 2 run-log port; open question 4 on size limits answered by the cap below).

## Context

The run log is a file next to the store (`runs/<project>/<id>.log`, ADR 0034 decision 7). A run orchestrator
running in a Kubernetes Job (ADR 0075 stage 3) cannot write the server's file, and a second server process
cannot read it. ADR 0075 plans a run-log port for stage 2: append chunks as they arrive, read from an
offset, close; readable by the server while the orchestrator writes.

## Decision

A run-log port (:mod:`fabrikant.runlog`): `append(project, run_id, data)`, `read_from(project, run_id,
offset, limit)`, `exists`, `read_text`, `close` (context manager; both adapters open per call). Offsets are
byte offsets into the UTF-8 log — the SSE stream's `Last-Event-ID` contract is unchanged.

| Adapter | Where | Default |
|---|---|---|
| `file` | `<runs>/<project>/<run_id>.log` (or under `FABRIKANT_RUN_LOG_DIR`); behaviour byte-identical to today | host, Docker sandbox |
| `database` | ordered `BLOB`/`bytea` chunks of 64 KiB in the run store (`run_log_heads` + `run_log_chunks`, migration 0016; SQLite and PostgreSQL) | Kubernetes |

The adapter is an operator setting per installation (`FABRIKANT_RUN_LOG_STORE=file|database`), never chosen
by a spec — the same rule as the run-artifacts port (ADR 0082). Unset: `database` on Kubernetes
(`KUBERNETES_SERVICE_HOST` set), else `file`; an unknown value is refused at resolution.

Rules for every adapter:

- **Size cap (ADR 0075 open question 4):** a run log is capped at 64 MiB per run; an append beyond the cap
  fails (`RunLogTooLarge`) and nothing of it lands. Object storage for larger raw transcripts can be added
  later behind this same port; the cap keeps the database bounded until then.
- **Append serialisation (database):** a head row per run (next chunk sequence + total size), locked in the
  append transaction, so concurrent appends from the orchestrator and the server neither reuse a sequence
  nor lose bytes. No foreign key to `runs`: a line can be appended before the run record exists (rejection
  notes on a queued placeholder), as with `run_leases`.
- **Reads are tolerant:** invalid ids/projects and missing logs read as empty/`None`/`False` — the
  pre-port `get_run_log` contract. `project=None` on read means "the run's log, whichever project holds it"
  (run ids are unique installation-wide).
- **Executions never write to the database** (ADR 0075): the orchestrator redacts and appends; steps stream
  their output to the orchestrator. Today shell steps and one-shot CLI agents still deliver their output
  when the process ends — streaming it while the command runs is runtime-port work that lands with the
  adapters (stage 1/3), not with this storage port.
- **Live streaming reads through the port** (ADR 0038): the SSE reader pages `read_from` in bounded
  windows and cuts at line boundaries, identical for both adapters.

## Consequences

- ADR 0034 decision 7 is amended (below): run logs may live in the store; the file remains the default
  outside Kubernetes. Switching the setting does not migrate existing logs — a run's log is written and
  read by one installation's one setting, and runs are short-lived.
- The engine's `emit`, the chat/CLI rejection notes, `GET /api/run/<id>/log`, the SSE stream and the
  notify log tail all go through the port; one contract test suite covers both adapters (SQLite locally,
  PostgreSQL in CI).
