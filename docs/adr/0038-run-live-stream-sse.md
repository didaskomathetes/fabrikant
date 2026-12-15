# ADR 0038: Live log and transcript in the run modal (SSE)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented — `GET /api/run/<id>/stream` and `/transcript` in `src/fabrikant/server.py`; proposed 2026-10-23; amended 2026-12-14 by ADR 0083: the source reads through the run-log port)
**Builds on:** ADR 0002 (SessionLog), ADR 0030 (auth/roles).

## Context

The run modal loaded the log once and polled running runs; prompts, tool calls and answers
of the agent session were not visible in the UI.

## Overview

The client opens an SSE stream; the server reads the run log through the run-log port (ADR 0083) tail-style and sends
`log`, `status` and `end` events plus keepalive. An interrupted stream resumes exactly at the offset via
`Last-Event-ID` or `?offset=`; without `EventSource` the log tab falls back to polling.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (run modal)
    participant S as Server (SSE stream)

    C->>S: GET /api/run/<id>/stream (EventSource)
    loop while the run is running
        S-->>C: log events (id = byte offset), status, end
        S-->>C: keepalive every 15 s
    end
    opt reconnect after a dropped connection
        C->>S: GET /api/run/<id>/stream with Last-Event-ID or ?offset=
        S-->>C: resumes exactly at the offset (no duplicates)
    end
    alt no EventSource or permanent connection error
        C->>S: polling of /log (fallback)
    end
```

## Decision

1. **`GET /api/run/<id>/stream`** delivers Server-Sent Events (stdlib, one thread per connection via
   `ThreadingHTTPServer`). Events: `log` (`id` = byte offset after the line), `status`, `end`;
   `: keepalive` every 15 s. The source is the run log, which the server reads tail-style every 0.5 s —
   no new channel between engine and server. *(Amended 2026-12-14 by ADR 0083 (accepted): the source reads
   through the run-log port — file by default, database on Kubernetes; the tail-style polling and the
   `Last-Event-ID` contract are unchanged.)*
2. **Reconnect** via `Last-Event-ID` (or `?offset=`): resumes exactly at the offset, no duplicates.
   Only complete lines are sent; the remainder is flushed only when the run ends.
3. **Redaction:** every `log` payload goes through `secrets._redact`. Thanks to line chunking, a
   secret cannot slip through at a chunk boundary.
4. **Transcript:** `GET /api/run/<id>/transcript?after=&limit=` reads agent turns (`prompt`,
   `tool_call`, `message`) from the SessionLog (paged, `after` = event id). New: the agent step
   writes the prompt as a `prompt` event.
5. **UI:** tabs Overview · Log (live, "follow" toggle) · Transcript. Without `EventSource` or on a
   permanent connection error the log tab falls back to polling `/log`.

## Consequences

- Every open stream holds a server thread (acceptable at homelab scale); `needs_approval` runs
  stay open until the client closes.
- Sessions written before this ADR have no `prompt` event.
