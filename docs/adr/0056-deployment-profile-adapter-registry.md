# ADR 0056: Deployment profile (`homelab|cloud`) with an adapter registry at the composition root

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-12-02; amended 2026-12-10: SQL-only run store (#420)
**Affects:** ADR 0034 (SQLite/Postgres storage), follow-up issues (Postgres registry/queue; cloud profile, epic #114)

## Context

Several planned issues (a Postgres registry/queue, the cloud profile in epic #114) distinguish
`homelab` and `cloud`. Without a central mechanism this ends up as `if profile == …` or a
feature flag in the business logic.

## Decision

1. **Profile instead of feature flags.** A deployment profile `homelab|cloud` is selected via
   `--profile` (CLI) > `FABRIKANT_PROFILE` (env) > default `homelab`. Invalid values
   fail with a message that lists the allowed values.
2. **Adapter selection at the composition root.** An `AdapterRegistry` maps `(profile, port)` to
   an adapter factory. Resolution happens once at startup (`cli.main` →
   `profiles.compose`); the business logic receives ready-made adapters and does not know the profile name.
3. **Extensible.** New ports (secrets, queue, worker) and adapters are registered, the
   selection logic stays unchanged. For now only the port `storage`: `homelab` = local store
   (the SQL run store, ADR 0034), `cloud` = placeholder (`NotImplementedError`, follow-up issues).
4. **Safeguard:** `tests/test_profiles.py` fails if a profile name or `Profile` shows up in the code
   outside `profiles.py` and `cli.py` (composition root).

## Consequences

- (+) Profile differences are visible in one place; cloud adapters are added without touching the engine.
- (−) With `--profile cloud` every command aborts until a cloud storage adapter exists (intended, fail fast).
- (−) For the time being the adapter object (`LocalStorage`) is only a description of the local paths; the
  storage interface itself is defined by ADR 0034 (`RunStore`).
