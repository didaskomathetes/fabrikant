# ADR 0044: ACP backend (OpenHands via SDK/ACP) — observe, do not adopt

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-11-26
**Related:** `docs/roadmap.md` phase 3 ("ACP backend (if it becomes a standard)"), `docs/backends.md`.

## Context

The framework draft foresees an ACP backend (Agent Client Protocol; e.g. OpenHands via
SDK/ACP) as an optional worker standard — but only once ACP has become established.
Fabrikant today has pluggable backends (`opencode`, `claude-code`, `codex`, `copilot`,
oneshot; see `docs/backends.md`) that cover the need.

## Decision

- **For now:** no ACP code, no dependency, no placeholder backend. Status:
  **observe**. The current state is re-assessed at every review of this ADR.
- **Adoption** (new backend adapter, own ADR + issue) only once **all** criteria
  are met:
  1. **Stability:** the ACP spec in a version marked as stable (no preview/0.x
     with breaking changes in the last 6 months).
  2. **Adoption:** at least two of the agents Fabrikant uses (opencode,
     Claude Code, Codex, Copilot) speak ACP natively or via a maintained adapter.
  3. **Equivalence:** an ACP client can fulfill the backend interface
     (`docs/backends.md`: session, prompt, polling/streaming, cancel, permissions,
     token usage) without special paths in Fabrikant; permission requests can be
     mapped onto the approval flow (ADR 0011).
  4. **Added value:** it replaces more backend code than it adds (e.g. one adapter
     instead of N backend modules) or opens up an agent that Fabrikant cannot
     otherwise connect.
  5. **Operations:** a reference client is maintainable (active releases, compatible license)
     and runs in CI without external services (fake server).
- **Observation status (2026-10-23):** criteria 1–5 not substantiated/not checked;
  adoption not recommended. Re-review: on release announcements of the agents named,
  at the latest quarterly.

## Consequences

No code change. The decision is reversible; the backend interface remains the
adapter boundary, and a later ACP backend would be another module behind it.
