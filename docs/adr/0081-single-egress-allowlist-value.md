# ADR 0081: Egress allowlist — one value per installation (Kubernetes: a ConfigMap feeds every consumer)

**Status:** Accepted (2026-12-10)
**Relates to:** ADR 0051 (egress default-deny proxy), ADR 0075 (Kubernetes step execution), ADR 0078
(chat copilot — the chat proxy keeps its own list). Issue: the egress allowlist had to be set in several
places and they could disagree.

## Context

On Kubernetes the egress allowlist was set in several places, and they could disagree (issue):

1. The worker pod checked the endpoint host of an LLM connection against its own
   `FABRIKANT_EGRESS_ALLOWLIST` (the `env` map of `runner.json`).
2. The egress proxy rendered its filter at start in an init container from its own copy of the variable;
   the main container had another copy.
3. A host missing in 1 failed before any request; a host missing in 2 failed with
   `ERR_PROXY_TUNNEL: 403 Filtered` from inside the agent session, with no hint which list to change.

Changing the proxy container's variable alone did nothing, because the filter came from the init
container's copy. Sharing only the *loader/check code* between worker and proxy would not have been
enough either: the requirement is a single allowlist **value** — one chart value that feeds the worker
env, the proxy filter and the init container — so an operator adds a host in one place and there is no
second list to update.

## Decision

**One chart value, one ConfigMap key, every consumer reads it.**

- The Helm value `egressProxy.allowlist` of `deploy/helm/fabrikant-steps` is rendered **once** into the
  ConfigMap `<installation>-egress-allowlist` (key `FABRIKANT_EGRESS_ALLOWLIST`,
  `fabrikant.k8s.manifests.allowlist_configmap` computes the same name from `FABRIKANT_K8S_INSTALLATION`).
- The proxy's **init container** (which renders the filter at start) and every **execution pod** (the
  worker's env) read that key via `configMapKeyRef` (optional: a steps chart without the ConfigMap leaves
  it unset — the built-in allowlist, as that chart's proxy then renders). The worker's env and the proxy
  filter carry the same value and cannot disagree. A step's `env:` or `FABRIKANT_AGENT_ENV_EXTRA` cannot
  overwrite it either: the container's fixed names (the client's env file strips them, as in Docker).
- Chat pods are left out: the chat proxy has its own list (`FABRIKANT_CHAT_EGRESS_ALLOWLIST`, the chart's
  `chat.allowlist`) and ignores the steps' one (ADR 0078).

**The server-side pre-flight runs where the server carries the value.** The check of an LLM connection's
endpoint host (`fabrikant.backends.opencode_cli`) reads the process's own allowlist. On Kubernetes the
server does not carry the ConfigMap value — a check there would read the wrong list — so it is skipped
(`configured_runtime() != kubernetes`); the execution pod's env and the proxy enforce the one value.
Without Kubernetes (Docker sandbox) the server's process env IS the value: the check runs and fails the
connection before any request.

**The shared logic lives in core, the adapter imports from it.** The canonical loader/check module is
`fabrikant.egress` (core): `load_allowlist` (the one reading of the value), `host_allowed` (the
pre-flight check of a connection's endpoint host), `allowlist_settings` and `proxy_refusal_hint` /
`annotate_proxy_refusal` (the `403 Filtered` hint). The Kubernetes adapter (`fabrikant.k8s`) and the
chart rendering import **from** core, never the other way round —
`tests/test_import_boundary.py::test_core_does_not_import_adapters_or_their_libraries` enforces it.

**The refusal names host and setting.** A `403 Filtered` of a sandboxed session gets the refused host
(where the backend knows one — the opencode endpoint; a chat CLI's endpoint is not ours to know) and the
setting that controls it (the one chart value; `FABRIKANT_EGRESS_ALLOWLIST` /
`FABRIKANT_CHAT_EGRESS_ALLOWLIST` as the env names) appended to the error — exactly once, appended by the
session's poll (`fabrikant.backends._oneshot`), with the setting of the session's egress profile.

**One place, one restart.** The chart hashes the values into a pod annotation: `helm upgrade` restarts
the proxy pod by itself (its filter is rendered once at start) — that is the only restart; execution
pods are created per run and pick the value up at creation. Without Kubernetes (Docker sandbox) the same
loader reads the process's own `FABRIKANT_EGRESS_ALLOWLIST`: also one place.

## Consequences

- Adding a host is one change (`egressProxy.allowlist`) plus `helm upgrade`; the value reaches every
  execution pod's env and the proxy filter. Documented in the steps chart README and `docs/operations.md`.
- A second list can no longer drift: there is exactly one value per installation, and every consumer
  reads it from the one ConfigMap key.
- An older steps chart without the ConfigMap degrades gracefully (optional `configMapKeyRef`: unset env,
  built-in allowlist only) instead of failing the pod.
