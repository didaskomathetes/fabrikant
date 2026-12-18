# ADR 0057: Run launcher — port/adapter for the execution substrate

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-18)
**Affects:** ADR 0028 (worktree per run), ADR 0043 (reconcile dedup), P3 (ECS/GKE)

## Context

The engine (`engine.py`) executes trigger runs in a bounded worker pool
(`FABRIKANT_WORKERS`) and priority runs in daemon threads. The
execution substrate is hard-wired in the core: scheduling policy (claim,
dedup, priority, `queued` records) and substrate (threads) are mixed. The
planned P3 (ECS/GKE, see the module layout in `fabrikant/__init__.py`) needs
remote execution (k8s jobs, ECS tasks) — without a separation this would end up as
`if substrate == …` branches in the engine.

## Overview

The core defines the port `RunLauncher` and imports only the registry; the registry maps
the substrate name chosen via `FABRIKANT_LAUNCHER` to an adapter factory.

```mermaid
classDiagram
    class RunLauncher {
        <<port>>
        +submit()
        +submit_priority()
        +status() LauncherStatus
        +shutdown()
    }
    class InProcessLauncher {
        +submit()
        +submit_priority()
        +status()
        +shutdown()
    }
    class Registry {
        +create_launcher()
    }
    class Engine {
        +pool_status()
    }
    RunLauncher <|.. InProcessLauncher
    Registry --> RunLauncher : substrate name → adapter factory
    Engine --> RunLauncher : uses only the port and create_launcher
```

## Decision

1. **Port `RunLauncher` (`fabrikant/launcher/port.py`).** The core defines the
   contract for the execution substrate: `submit` (fire-and-forget work),
   `submit_priority` (isolated context, may wait for capacity),
   `status` (substrate observability as `LauncherStatus`:
   `workers`/`busy`/`queue`) and `shutdown` (drain). Structural
   (duck typing), like `AgentBackend` — adapters need not inherit. The
   scheduling policy stays in the core and is substrate-independent.
2. **In-process adapter (`InProcessLauncher`).** Today's behavior: a thin
   wrapper around the existing worker pool and daemon threads. The pool is
   injected by the core (`pool_factory`/`pool_or_none`), not owned by the
   launcher — no import cycle, existing tests stay valid.
3. **Registry + `FABRIKANT_LAUNCHER`.** `fabrikant/launcher/registry.py` maps
   substrate name → adapter factory (analogous to `fabrikant/backends/registry.py`). The
   core imports only `create_launcher` and the port, never concrete adapters.
   `FABRIKANT_LAUNCHER` selects the substrate (default `inprocess`); unknown
   names fail with a message that lists the available substrates.
4. **`shutdown()` is an anticipatory contract.** The method belongs to the port
   but is not yet connected to the server shutdown — there is currently
   no drain path. It must not be understood as a working shutdown
   routine.

## Amendment (proposed 2026-12-17, #165)

> **Status: amendment proposed (2026-12-17, #165), pending the maintainer's decision.**

The launcher port gains the run-level contract of ADR 0075 stage 3: `start(request)` takes a
serializable :class:`fabrikant.runrequest.RunRequest` and returns a handle; `wait(handle, timeout)`
returns the outcome (`None` on timeout); `cancel(handle)` reuses the RunStore cancel request and
stops the execution (ADR 0098); `adopt(run_id)` re-attaches to a live run after a restart using
run leases, or returns `None` for unknown/finished runs. Booking stays in the core after the
outcome; adapters never book a run. The request also carries the held claim scope (`held_scope`) so the
config-change note stays identical. The in-process adapter passes every request through its
serialized JSON form, and `submit`/`submit_system`/`submit_priority` remain for scheduling
closures.

## Consequences

- (+) New substrates (k8s, ECS) are registered without changing the engine.
- (+) `engine.pool_status()` delegates to the launcher — the schedule view
  reports the status of the configured substrate (one source, no copy).
- (−) The launcher is a module singleton in the engine; tests reset it
  via `engine._launcher`.
- (−) For remote substrates, `submit_priority` has to implement "waiting for capacity in
  an isolated context" itself — the in-process semantics
  (daemon thread) do not carry over 1:1.
