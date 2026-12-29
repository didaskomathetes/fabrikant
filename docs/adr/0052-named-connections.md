# ADR 0052: Named connections — configuring LLM providers and agent backends in the UI

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-06) — with the merge of its implementation PR; together with a warning in `fabrikant validate`
for an unknown `connection:` and a UI hint for secrets below the masking limit. Proposed 2026-11-04; references fixed 2026-12-02.
Amendment 2026-12-09: connections may carry a list of models — one endpoint and credential set per provider, a model
picker in the chat, bare-`<connection>` or `<connection>/<model>` resolution everywhere, collision-safe provider naming and optional
per-model pricing (see the amendment below).
Amendment 2026-12-24 (with #878): a connection's secret can be the login of a CLI agent backend, first for
`claude_code`.
**Builds on:** ADR 0030 (auth/roles), ADR 0034 (SQL run store), ADR 0049 (UI i18n). Implements the settings requirement from `features.md` (first stage).

## Context

LLM providers (`FABRIKANT_LLM_<NAME>_*`) and the agent backend (`FABRIKANT_AGENT_*`) can only be configured
via env file; every change needs file access and a restart. Credentials (API keys, opencode password)
are stored in plain text in `fabrikant.env`. What is wanted are **named connections** that an admin maintains in a
settings menu of the UI and that steps reference by name.

First stage: LLM providers and agent backends. GitHub, GitHub Apps and SonarQube follow with the same
model (own `kind` values) once the token refresh flow (ADR 0010) has been adapted for it.

## Overview

When a step is dispatched, the precedence is step fields > `connection:` > default connection > env;
env providers appear as read-only connections.

```mermaid
flowchart TD
    A["dispatch of an agent/review/pr_review step"] --> B{"step fields set (backend/endpoint/model/…)?"}
    B -- "yes" --> Z["step fields apply"]
    B -- "no" --> C{"explicit connection: in the step?"}
    C -- "yes" --> C1{"known and backend matches?"}
    C1 -- "no" --> E["environment error"]
    C1 -- "yes" --> D["named connection (UI)"]
    C -- "no" --> F{"default connection fits (backend missing or driver matches)?"}
    F -- "yes" --> G["default connection"]
    F -- "no" --> H["env connection (read-only, source: env)"]
```

## Decision

1. **Data model:** table `connections` in the SQL store (Alembic revision 0002, always via
   `FABRIKANT_DB_URL`, independent of the run store backend): `name` (PK), `kind` (`llm` | `agent`), `driver`
   (agent: backend name; LLM: `http` or CLI name), `endpoint`, `model`, `username`, `secret`,
   `is_default`. One default per kind.
2. **Secrets encrypted:** `secret` is a Fernet token (`cryptography`). Key from
   `FABRIKANT_SECRET_KEY`, otherwise `state/secret.key` (created with mode 0600 on first use). The API
   never outputs secrets (`secret_set`); on save, a missing `secret` keeps the old value,
   `clear_secret` deletes it. Decrypted values are included in log/record masking
   (`secrets.register_source`). If the key is lost, the secret is empty
   (warning in the log) — the admin enters it again.
3. **Env stays valid:** env providers and `FABRIKANT_AGENT_*` appear as read-only
   connections (`source: env`; agent connection `env`). On a name clash the UI connection wins
   ("Override" in the UI). No migration, no breaking change.
4. **Resolution in the step:** before dispatch (`engine._dispatch_step`), `connections.apply_to_step` fills in
   `backend/endpoint/model/username/password` of an `agent`/`review`/`pr_review` step. Precedence:
   **step fields > `connection:` in the step > default connection > env.** The default connection only applies
   if the step `backend` is missing or matches its driver; an explicit `connection:` with a
   differing `backend` or an unknown name is an environment error. The backends stay
   unchanged. LLM connections flow into the existing provider selection via `llm.list_providers()`
   (`provider:` in the step, active provider in chat).
5. **API and permissions:** `GET /api/connections` (viewer; list without secrets + selectable drivers),
   `PUT`/`DELETE /api/connections/<name>` (admin). Write access goes through the existing
   origin/CSRF check.
6. **UI:** a ⚙ button in the header opens the dialog "Settings · Connections" (list, create,
   edit, delete; i18n de/en).

## Not part of this decision

- Connection test ("Test" button), rotation of `FABRIKANT_SECRET_KEY`, GitHub/SonarQube connections.
- Per-project assignment of connections (a step selects by name).

## Consequences

- New dependency `cryptography`.
- The DB file contains encrypted secrets; key and DB do not belong in the same backup without protection.
- Several fabrikant processes on the same DB only see changes to the masking cache after a restart.
- `pr_review` fix rounds take over the builder's backend/model (ADR 0010), not the reviewer's connection.

## Amendment 2026-12-09: multi-model connections

**Context.** A provider endpoint serves many models under one credential set: a self-hosted vLLM,
OpenRouter's catalog, the OpenCode Go subscription. With one `model` per connection, every additional
model meant editing the connection (losing its default) or duplicating the credentials into a second
connection. On top of that, the opencode backend used the connection name as the opencode provider id
verbatim: a connection named `opencode-go` collided with opencode's built-in provider id and the
gateway routed the request through the wrong route (HTTP 404 for models the built-in catalog does not
carry). ADR 0022 keeps model choice configuration; this amendment only changes how a connection
resolves models.

**Decision.**

1. **Model list per connection:** `connections` gains a `models` list (model id plus optional
   per-model pricing, USD). The existing `model` column stays as the connection's default model.
   One connection keeps one endpoint and one credential set (`secret`), shared by all its models.
2. **Resolution — bare `<connection>` or `<connection>/<model>`:** `<connection>` resolves to the
   default model, `<connection>/<model>` selects from the list. Chat (provider dropdown gains a model
   picker per provider), agent steps (`apply_to_step`) and llm steps (`provider:` plus the existing
   `model:` override) share this resolution. A model outside the list passes through unchanged —
   the list drives the picker and the pricing, it is not a gate (OpenRouter-style catalogs are large).
3. **Collision-safe provider naming:** a backend never uses the raw connection name as the provider
   id when it collides with a built-in provider id of that backend (opencode 2.x carries `opencode`
   and `opencode-go`). The backend registers the connection under a safe internal name; the
   connection name in the spec and the UI stays as the administrator chose it.
4. **Per-model pricing:** the optional pricing entries of a `models` entry feed the run cost
   (the motivation of the proposed run-cost pricing ADR). For DB connections they replace the per-connection
   `FABRIKANT_LLM_<NAME>_COST_JSON` environment variable.
5. **API and UI:** the `PUT /api/connections/<name>` payload gains `models`; `GET` returns them; the
   settings dialog edits the list; the chat picks the model per provider.

**Not part of this amendment.** Drivers beyond OpenAI-compatible HTTP (AWS Bedrock with SigV4/IAM,
Vertex, Anthropic-native protocols) — each such provider is a driver of its own; connection test;
per-project assignment.

**Consequences.**

- Existing connections (single `model`, empty list) behave exactly as before; the env contract is
  unchanged — one model per env provider, several models only via DB connections.
- The chat's model picker shows the connection's models; picking one sets the active provider plus
  model together (still one persisted active choice, ADR 0052 §5).
- Connection names and opencode provider ids diverge: debugging must map the internal name back to
  the connection (the backend logs both).

## Amendment 2026-12-24: a connection's secret as the login of a CLI backend

**Status:** Decided by the maintainer on 2026-12-24. It takes effect with the merge of #878.

**Context.** Decision 4 fills `password` of an agent step from the connection and says "the backends stay unchanged".
Only the `opencode` backend reads that field, as the password of its server. A `claude_code` connection with a secret
therefore ran on the server-wide Claude login without any hint. A deployment could not use Bedrock by default and a
Claude subscription or an API key for selected loops.

**Decision.**

1. **A CLI backend may use the connection's secret as its login.** `claude_code` is the first. For it, "the backends
   stay unchanged" in decision 4 no longer applies. A backend that does not support this keeps its present behaviour.
2. **One variable per secret.** The secret reaches the CLI as exactly one environment variable: `ANTHROPIC_API_KEY`
   for an Anthropic API key, `CLAUDE_CODE_OAUTH_TOKEN` for a subscription token. **The connection states which kind it
   is** in an explicit authentication mode (`api_key` or `subscription`, part of #184). The kind is never derived from
   the secret. The known key format only serves as a check: a secret that does not fit the mode is refused when the
   connection is saved. A `claude_code` connection with a secret but without a mode is an error that names the missing
   setting, both when it is saved and when a step uses it.
3. **No mixing with the server-wide login.** If the connection carries a secret, the server's own Claude login and
   routing variables are kept out of that step's environment: the other login variable, every `ANTHROPIC_*`, the
   `CLAUDE_CODE_USE_*` switches and `AWS_BEARER_TOKEN_BEDROCK`. This also holds for names listed in
   `FABRIKANT_AGENT_ENV_EXTRA` (ADR 0050). Values the step sets itself are kept.
4. **A secret stays with the backend it was resolved for.** It is never handed to another backend.
   `FABRIKANT_AGENT_PASSWORD` is the password of an OpenCode server and applies to `opencode` only.
5. **Fix rounds of `pr_review` use the builder's connection.** The run records the name of the connection the builder
   step used, together with its backend, model and variant, and never the secret. The fix round resolves that name
   again. The first matching case applies:

   | Case | What the fix round uses |
   |---|---|
   | The fix backend differs from the builder's (without a builder: from the reviewer's) | the normal default of the fix backend, nothing from the reviewer |
   | A builder connection is recorded | that connection |
   | A builder ran without a recorded connection, and the reviewer names a connection or uses another backend | the server-wide setup, nothing from the reviewer |
   | Otherwise | the reviewer step's values, as before |

   If the recorded connection was deleted or now has another driver, the round fails as `environment`. It does not
   fall back to another account.
6. **Protection of the secret is unchanged.** It is masked in logs, never stored in the run record or the step intent,
   and never passed on a command line. In a sandbox it is part of the step's environment, so the agent can read it, as
   it can read the server-wide login today.
7. **Billing** follows the login used: `api` for an API key, `subscription` for a subscription token.

**Not part of this amendment.** Cloud logins (Bedrock, Vertex) as a connection secret, an authentication mode for other
backends (#184), short-lived secrets (proposed in #932), a default connection per loop.

**Rollout (2026-12-26).** The settings page requires the mode from 0.5.0 on. A secret stored without a mode, earlier or
by an API client that does not send the field, is not an error yet: its steps run on the server-wide login and a
warning names the connection. A step's own `password` without a mode stays unused with a warning too: the step runs
with its connection's secret if that has a mode, otherwise on the server-wide login. In 0.6.0 both become the error
described above.

**Consequences.**

- Behaviour changes in two minor versions for an existing `claude_code` connection that already has a secret but no
  mode. In 0.5.0 the secret stays ignored, as until now, and a warning names the connection. From 0.6.0 on its steps
  fail as `environment` until an admin sets the mode or removes the secret. Once the mode is set, its steps log in and
  are billed with the secret. The release notes of both versions must say so.
- A connection without a secret behaves as before.
- In dispatcher mode the run Job needs `FABRIKANT_SECRET_KEY` (`dispatcher.runJobSecretKeys`), as for every stored
  connection secret.
