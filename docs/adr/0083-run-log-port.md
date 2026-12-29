# ADR 0083: Run Log Port — File and Database Adapters

**Status:** Accepted (2026-12-14; amends ADR 0034 decision 7 and ADR 0038 decision 1; stage 2 of epic #114, ADR 0075); amended 2026-12-29 (#533): the database adapter falls back to legacy file logs and seeds from them on first append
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
| `database` | ordered `BLOB`/`bytea` chunks of at most 64 KiB in the run store (`run_log_heads` + `run_log_chunks`, migration 0016; SQLite and PostgreSQL); appends coalesce into the tail chunk and each chunk stores its byte start offset, so a read from an offset starts at the containing chunk | Kubernetes |

The adapter is an operator setting per installation (`FABRIKANT_RUN_LOG_STORE=file|database`), never chosen
by a spec — the same rule as the run-artifacts port (ADR 0082). Unset: `database` on Kubernetes
(`KUBERNETES_SERVICE_HOST` set), else `file`; an unknown value is refused at resolution.

Rules for every adapter:

- **Size cap (ADR 0075 open question 4):** a run log is capped at 64 MiB per run; an append beyond the cap
  fails (`RunLogTooLarge`) and nothing of it lands. Object storage for larger raw transcripts can be added
  later behind this same port; the cap keeps the database bounded until then. In the engine, reaching the
  cap stops appending (the trailing lines are lost) but never fails the run: the record is still persisted.
- **Append serialisation (database):** a head row per run (next chunk sequence + total size), created with
  `INSERT … ON CONFLICT DO NOTHING` and then locked (`SELECT … FOR UPDATE`) in the append transaction, so
  concurrent appends from the orchestrator and the server neither race the first insert nor reuse a
  sequence nor lose bytes, and the size cap is checked under that same lock. No foreign key to `runs`: a
  line can be appended before the run record exists (rejection notes on a queued placeholder), as with
  `run_leases`.
- **Reads are tolerant:** invalid ids/projects and missing logs read as empty/`None`/`False` — the
  pre-port `get_run_log` contract. `project=None` on read means "the run's log, whichever project holds it"
  (run ids are unique installation-wide).
- **Executions never write to the database** (ADR 0075): the orchestrator redacts and appends; steps stream
  their output to the orchestrator. **Scope narrowing of issue #164, approved with this ADR:** the issue's
  Decided section also named appending shell/CLI step output *while the command runs* as part of this
  issue and of the runtime-port contract. That incremental drain is **not** part of this storage port and
  is explicitly deferred to the runtime-port work (stage 1/3): until it lands, shell steps and one-shot CLI
  agents keep delivering their output when the process ends, exactly as today. It must land before a
  Kubernetes orchestrator relies on live step output, and is tracked separately from this port.
- **Live streaming reads through the port** (ADR 0038): the SSE reader pages `read_from` in bounded
  windows and cuts at line boundaries, identical for both adapters.

## Consequences

- ADR 0034 decision 7 is amended (below): run logs may live in the store; the file remains the default
  outside Kubernetes. *(Amended 2026-12-29, #533: switching the setting does not run a bulk migration, but
  where the legacy file is reachable the `database` adapter reads it while no database log exists and the
  first append seeds the database with the file's leading bytes up to the cap, once; a database log is
  authoritative once it exists.)*
- The engine's `emit`, the chat/CLI rejection notes, `GET /api/run/<id>/log`, the SSE stream and the
  notify log tail all go through the port; one contract test suite covers both adapters (SQLite locally,
  PostgreSQL in CI).
