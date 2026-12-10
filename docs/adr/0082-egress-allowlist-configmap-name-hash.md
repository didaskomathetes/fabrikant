# ADR 0082: Egress allowlist ConfigMap name — hash suffix against installation-name collisions

**Status:** Accepted (2026-12-10)
**Relates to:** ADR 0081 (one egress allowlist value per installation), ADR 0075 (Kubernetes step
execution). Issue: the egress allowlist — several places that can disagree. Review round 3 (2026-12-10):
installation-name collisions in the ConfigMap slug.

## Context

ADR 0081 derives the allowlist ConfigMap name from the installation
(`<installation>-egress-allowlist`, `fabrikant.k8s.manifests.allowlist_configmap` mirrored by the chart
helper `steps.allowlistConfigMap`). An installation is a label value: `K8sSettings._LABEL_VALUE_RE` and the
chart schema accept `_` and uppercase, but a ConfigMap name is a DNS-1123 subdomain. The slug therefore
lowercases and replaces every run outside `[a-z0-9]` with `-` — and that normalization is case- and
punctuation-insensitive: `Prod`/`prod` and `a_b`/`a.b` render the **same** ConfigMap name. Two such
installations in one namespace then either fail (`AlreadyExists` on the second Helm release) or silently
share one egress allowlist — a second source of truth, exactly what ADR 0081 removes.

## Decision

**Append a short hash of the raw installation name to the slug — chart helper and server alike.**

`_configmap_slug` (and the mirrored chart helper `steps.allowlistConfigMap`) compute
`<slug>-<hash>`, where `slug` is the previous normalization (lowercase, runs outside `[a-z0-9]` → `-`) and
`hash` is the first 8 hex digits of the SHA-256 of the **raw** installation string (UTF-8). Distinct
installations — even those that normalize alike — get distinct ConfigMap names, so they can never share an
allowlist or collide on `AlreadyExists`. The hash is of the raw value (not the slug) so chart and server
agree by construction; both sides are covered by tests (`tests/test_k8s_isolation.py`,
`tests/test_helm_steps_chart.py`).

The alternative — rejecting non-DNS-1123 installation names at validation time — was rejected: it would
narrow the accepted installation values (a breaking change for existing installations named `my_inst`) and
still need normalization for the DNS-1123 check; the hash keeps every accepted name working.

## Consequences

- The ConfigMap name changes for every installation (`inst` → `inst-9db333d8`). The feature is new
  (ADR 0081, same release): no released installation depends on the old name. An execution pod whose
  ConfigMap is missing degrades gracefully (optional `configMapKeyRef`: unset env, built-in allowlist).
- The name stays a valid DNS-1123 subdomain: the slug never starts/ends with `-` (the installation is
  validated to start and end with an alphanumeric) and the hash is hex.
- The single source of truth is unchanged: still exactly one chart value (`egressProxy.allowlist`) per
  installation; only its ConfigMap name gained the hash.