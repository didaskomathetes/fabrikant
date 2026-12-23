# ADR 0046: OIDC login (generic client, optional extra `fabrikant[oidc]`)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-12-02; amended 2026-12-23: client authentication chosen from the discovery document (`client_secret_post` preferred, `client_secret_basic` fallback) and optional `FABRIKANT_OIDC_USERNAME_CLAIM` (#943)
**Affects:** auth modes from ADR 0030 (foreseen there as a follow-up), principle "stdlib + PyYAML".

## Context

In companies, sign-in goes through a central IdP (Entra ID, Okta, Keycloak, AWS Cognito).
Separate passwords per tool are usually not allowed there. All the IdPs named speak OpenID Connect.

## Overview

The login follows the OIDC Authorization Code Flow with PKCE: Fabrikant generates `state`, `nonce`
and the PKCE challenge, the IdP delivers the code, Fabrikant exchanges it for an ID token,
verifies it via JWKS and derives the role from the groups claim.

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant F as Fabrikant
    participant I as IdP (OIDC)

    B->>F: GET /api/login/oidc (no session)
    F->>F: generate state (single use, TTL 10 min), nonce, PKCE (S256)
    F-->>B: redirect to the IdP (Authorization Code Flow)
    B->>I: authorization (state, nonce, code_challenge)
    I-->>B: redirect to /api/oidc/callback with code
    B->>F: GET /api/oidc/callback
    F->>I: token exchange (client auth from discovery)
    I-->>F: ID token
    F->>F: verify JWKS signature + iss/aud/exp/iat/sub + nonce
    F->>F: role mapping (groups claim → roles, highest wins)
    alt mapped role
        F-->>B: set session cookie (role fixed)
    else no role
        F-->>B: 403, no session
    end
```

## Decision

- **One generic OIDC client** instead of individual integrations (`FABRIKANT_AUTH=oidc`, module `oidc.py`).
  Cognito and the like are only documented as configuration examples.
- **Flow:** Authorization Code Flow with PKCE (S256), `state` (single use, TTL 10 min, max. 1000 open
  attempts) and `nonce`. Discovery via `<issuer>/.well-known/openid-configuration`; the `issuer` in the
  document must match the configuration exactly. Token exchange client authentication comes from
  `token_endpoint_auth_methods_supported`: `client_secret_post` when listed, otherwise
  `client_secret_basic` (`Authorization` header); without the field (or a non-list) it stays
  `client_secret_post`, and a list with neither method fails the login. Authorization, token and JWKS
  endpoints come from the discovery document and may live on another host than the issuer.
  Issuer and IdP endpoints must be `https` (`http` only for loopback, e.g. a local test IdP).
- **ID token verification:** signature via JWKS, and `iss`, `aud`, `exp`, `iat`, `sub` required, `nonce`
  checked against the stored value. Asymmetric algorithms only (RS/PS/ES); `none`/HS* are excluded.
- **Role mapping:** `FABRIKANT_OIDC_ROLE_MAP="group=role,…"` onto the roles from ADR 0030, claim via
  `FABRIKANT_OIDC_GROUPS_CLAIM` (default `groups`; Cognito: `cognito:groups`). With several matches the
  highest role wins. **Without a mapped role: no login** (403, no session). The mapping is evaluated once
  at login; the role is fixed in the session (changes at the IdP take effect from the next login).
- **Sessions:** as in `local` mode (cookie, CSRF, TTL). OIDC sessions carry their role themselves and
  do not depend on `state/users.json`. The user name comes from `preferred_username`, `email` or `sub`;
  the optional `FABRIKANT_OIDC_USERNAME_CLAIM` names a claim (e.g. `cognito:username`) tried first, with
  the same fallback when it is absent or empty. `FABRIKANT_TOKEN` stays unchanged as the `admin` API token.
  No refresh token, no single logout.
- **Dependency (deviation from "stdlib + PyYAML"):** signature verification needs crypto (RSA/ECDSA), which the
  stdlib does not offer; an own implementation would be a security risk. Hence the **optional extra
  `fabrikant[oidc]`** (`pyjwt[crypto]`). Without the extra, `fabrikant serve` in `oidc` mode aborts with a clear
  message; all other modes stay dependency-free.
- **Routes:** `GET /api/login/oidc` (redirect to the IdP) and `GET /api/oidc/callback` are public; the
  UI redirects directly to the IdP when there is no session.

## Consequences

- ADR 0030 still names `oidc` as a rejected value; this ADR delivers on it (ADR 0030 stays unchanged).
- The session cookie is `SameSite=Strict`; it is set after the IdP redirect, and API calls of the UI
  are same-site and include it.
- Loss of a role at the IdP only takes effect after the session expires (`FABRIKANT_SESSION_TTL`); choose a short TTL if needed.
- Entra ID delivers groups as object IDs (GUIDs) → use these in the mapping.
