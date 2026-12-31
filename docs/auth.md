<sub>📚 [Docs](README.md) › [Secure it](README.md#-secure-it)</sub>

# Authentication and roles (ADR 0030)

`FABRIKANT_AUTH=none` (default): loopback bind only. `FABRIKANT_AUTH=local`: login with local users
(`state/users.json`, scrypt), session cookie (HttpOnly, SameSite=Strict, `FABRIKANT_SESSION_TTL` seconds, default
28800) and a CSRF header `X-CSRF-Token` on writing requests. Roles: `viewer` (read), `operator` (+ start runs,
approve/reject, pause, chat), `admin` (+ LLM providers, branch switch, spec `apply`). `FABRIKANT_TOKEN` stays as
an API token (= admin, without CSRF) for CLI/automation; it is a machine principal and never decides a decision
request or a run gate (`403`, ADR 0078 decision 5). With `FABRIKANT_AUTH=none` every caller without a token is an
`operator` (no login), agents on the same host included: "agents never decide" holds only with `local` or `oidc`
(#341). Binding to a non-loopback address
(`fabrikant serve --host 0.0.0.0` / `FABRIKANT_HOST`) without `local` or `oidc` is refused; TLS via a reverse
proxy (+ `FABRIKANT_COOKIE_SECURE=1`).

**Session cookie name.** `FABRIKANT_COOKIE_NAME` sets the session cookie name (default
`fabrikant_session`); the value must consist of cookie-token characters only and an invalid name is
rejected with an error. Browsers scope cookies by host and ignore the port, so two installations on
one host — e.g. a local `fabrikant serve` on `localhost:8321` and a port-forwarded installation on
`localhost:8322` — overwrite each other's session unless they use different names. Configure a
distinct name per installation. The configured name is used as given. With `FABRIKANT_COOKIE_SECURE=1` the
cookie is sent with `Secure` and `Path=/` and no `Domain` attribute, so the name can carry the `__Host-` prefix,
which keeps other hosts of the same domain from setting it: `FABRIKANT_COOKIE_NAME=__Host-fabrikant_session` is
recommended there. In 0.6.0 that becomes the default name with secure cookies; until then the server logs a warning
at startup while the name is not set. A `__Host-` or `__Secure-` name without secure cookies is rejected (matched
case-insensitively, as in browsers). Changing the name logs existing browser sessions out once; sessions live in
memory and a restart ends them anyway.

```bash
export FABRIKANT_AUTH=local
fabrikant user add anna operator        # the password is prompted for (or --password-stdin)
fabrikant user passwd anna
fabrikant user role anna admin
```

**Stale CSRF token.** The UI keeps the CSRF token from `/api/session` in memory. If a write is answered with
`403` for an invalid CSRF token (e.g. the session changed in another tab or installation), the UI refreshes the
session once and retries the request if the session still belongs to the same user; if the user changed or is
signed out, or the retry fails again, it asks the user to reload the page.

Run records contain `started_by`, `approved_by`, `rejected_by`.

**The chat copilot's tools need a login** (ADR 0078 "Chat copilot", ADR 0064 "Profiles"): only a session user's
chat request gets them, as `chat:<user>/<session id>` with the user's role — read tools need `viewer`, a tool that asks for a
change `operator`, checked on every call. With `FABRIKANT_AUTH=none`, the API token or `fabrikant chat` the copilot
has no tools. The chat MCP listener (`FABRIKANT_CHAT_MCP_LISTEN`, `FABRIKANT_CHAT_MCP_URL`) is refused at start
without `local` or `oidc`, and accepts only the per-request tokens of logged-in users ([chat](chat.md#tools)).

## OIDC login (`FABRIKANT_AUTH=oidc`, ADR 0046)

Sign-in via a central IdP (authorization code flow + PKCE, `state`/`nonce`, ID token validation via JWKS). Needs
the extra: `pip install 'fabrikant[oidc]'` (`uv sync --extra oidc`); without it `fabrikant serve` aborts with a
message. Register the redirect URI `https://<host>/api/oidc/callback` at the IdP (https required, `http` only for
loopback) and create a confidential client with a secret. The `state` is additionally bound via a short-lived
cookie (`fabrikant_oidc_state`, `SameSite=Lax`) to the browser that started the login (protection against login
CSRF). Logging out ends only the fabrikant session, not the one at the IdP; the UI doesn't automatically
redirect to the IdP again afterwards.

| Variable | Meaning |
|---|---|
| `FABRIKANT_OIDC_ISSUER` | Issuer URL (discovery: `<issuer>/.well-known/openid-configuration`) |
| `FABRIKANT_OIDC_CLIENT_ID` / `_CLIENT_SECRET` | Client credentials |
| `FABRIKANT_OIDC_REDIRECT_URI` | must be registered at the IdP |
| `FABRIKANT_OIDC_ROLE_MAP` | `group=role,...` (roles `viewer`/`operator`/`admin`; the highest wins) |
| `FABRIKANT_OIDC_GROUPS_CLAIM` | Groups claim (default `groups`) |
| `FABRIKANT_OIDC_USERNAME_CLAIM` | ID token claim used as the user name first (e.g. `cognito:username`); unset: `preferred_username`, `email`, `sub` |
| `FABRIKANT_OIDC_SCOPES` | Default `openid profile email` |

Anyone not in a mapped group is rejected (403). Examples:

```bash
# Keycloak (group mapper "Group Membership" → claim "groups", full group path off)
export FABRIKANT_OIDC_ISSUER=https://kc.example.com/realms/acme
export FABRIKANT_OIDC_CLIENT_ID=fabrikant FABRIKANT_OIDC_CLIENT_SECRET=...
export FABRIKANT_OIDC_ROLE_MAP="fabrikant-admins=admin,fabrikant-ops=operator"

# Entra ID (enable the groups claim in the app registration; groups arrive as object IDs)
export FABRIKANT_OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
export FABRIKANT_OIDC_GROUPS_CLAIM=groups
export FABRIKANT_OIDC_ROLE_MAP="11111111-aaaa-...=admin,22222222-bbbb-...=operator"
```

The token request uses `client_secret_post` when the discovery document lists it, otherwise
`client_secret_basic` (`Authorization` header). Without `token_endpoint_auth_methods_supported`
it keeps `client_secret_post`; a list with neither method fails the login. Authorization,
token and JWKS endpoints are always taken from the discovery document, so a hosted login domain
may live on another host/path than the issuer.

### AWS Cognito example

1. Create a user pool in `eu-central-1` (issuer
   `https://cognito-idp.eu-central-1.amazonaws.com/<pool-id>`), and create groups, e.g.
   `fabrikant-admins` and `fabrikant-ops`, with users as members.
2. General settings → App clients: create a confidential app client with a generated client secret
   and configure the OAuth flow in the app client (hosted UI / managed login domain). Enable the
   `openid` scope and set the callback URL to
   `https://fabrikant.example.com/api/oidc/callback`.
3. Sign-in: Cognito puts the user name in `cognito:username` (often no `preferred_username`)
   and the groups in `cognito:groups`. Set both claims explicitly.

```bash
export FABRIKANT_AUTH=oidc
export FABRIKANT_OIDC_ISSUER=https://cognito-idp.eu-central-1.amazonaws.com/eu-central-bla123f
export FABRIKANT_OIDC_CLIENT_ID=<app-client-id>
export FABRIKANT_OIDC_CLIENT_SECRET=<app-client-secret>
export FABRIKANT_OIDC_REDIRECT_URI=https://fabrikant.example.com/api/oidc/callback
export FABRIKANT_OIDC_SCOPES=openid
export FABRIKANT_OIDC_GROUPS_CLAIM=cognito:groups
export FABRIKANT_OIDC_USERNAME_CLAIM=cognito:username
export FABRIKANT_OIDC_ROLE_MAP="fabrikant-admins=admin,fabrikant-ops=operator"
```

The user pool issuer serves discovery; all other endpoints come from the issuer's discovery
document, which may name another host: for Cognito the managed login domain is the
`authorization_endpoint`, and the token endpoint lives there too. No separate hosted-login
setting is needed.

Helm chart values (the client secret comes from a pre-created Secret, never from the values
file):

```yaml helm-values
auth:
  mode: oidc
existingSecret: fabrikant-oidc  # contains FABRIKANT_OIDC_CLIENT_SECRET
env:
  FABRIKANT_OIDC_ISSUER: https://cognito-idp.eu-central-1.amazonaws.com/eu-central-bla123f
  FABRIKANT_OIDC_CLIENT_ID: <app-client-id>
  FABRIKANT_OIDC_REDIRECT_URI: https://fabrikant.example.com/api/oidc/callback
  FABRIKANT_OIDC_SCOPES: openid
  FABRIKANT_OIDC_GROUPS_CLAIM: cognito:groups
  FABRIKANT_OIDC_USERNAME_CLAIM: cognito:username
  FABRIKANT_OIDC_ROLE_MAP: fabrikant-admins=admin,fabrikant-ops=operator
```

```bash
kubectl -n fabrikant create secret generic fabrikant-oidc \
  --from-literal=FABRIKANT_OIDC_CLIENT_SECRET=<app-client-secret>
```

The published server image supports both `local` and `oidc`; for pip installations install the extra:
`pip install 'fabrikant[oidc]'`.
