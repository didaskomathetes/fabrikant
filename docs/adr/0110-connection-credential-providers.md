# ADR 0110: Credential providers on connections — short-lived secrets are minted before the step that needs them

- Status: Proposed (2026-12-22, revised 2026-12-24 and 2026-12-25 after review; #721; pending the maintainer's decision)
- Issue: #721
- Builds on: ADR 0035 (failure classes), ADR 0036 (run retry), ADR 0050 (agent env allowlist), ADR 0052 (named
  connections), ADR 0054/0075 (sandbox, Kubernetes execution), ADR 0091 (observability), ADR 0102 (dispatcher mode)
- Related: ADR 0093 (code-host tokens minted per step attempt; Proposed), ADR 0095 decision 9 (egress-side tool
  gateway), #184 (explicit auth mode per connection), #439 (cloud identity per step), #477 (credentials design),
  #878 (`claude_code` connections authenticate with their own secret; merged 2026-12-25), #931 (model access through
  the tool gateway)
- Would amend: ADR 0052 (a connection's secret can come from a provider; see "Follow-up amendments")

## Context

A connection (ADR 0052) carries one static, encrypted secret. Some credentials an agent or LLM step needs are
short-lived by design: an Amazon Bedrock short-term API key is valid for the shorter of 12 hours and the session of
the identity that generated it, cannot be extended and cannot be revoked on its own (only by invalidating the
generating session or denying `bedrock:CallWithBearerToken`). Other providers issue expiring tokens the same way.

Today such a value is refreshed outside fabrikant: a helper spec or a cron job generates it and writes it into an
env file or the connection. That has three weaknesses (#721):

- **Late failure.** A run starts with an expired value when the refresh failed, and nobody notices until the agent
  step fails with an authentication error deep into the run.
- **A loop of its own.** The refresh can fail silently, and the race window is structural: whenever the refresher
  lags (a sleeping laptop, a paused cron), every step in the window fails. ADR 0093's context and the evidence
  collected in #778 show the same failure for GitHub installation tokens.
- **No masking by value.** A value written into an env file the server never reads as a secret is not registered
  for value-based masking (ADR 0026, `secrets.register_secret`).

ADR 0093 answers the same problem for code-host tokens: mint on demand from a long-lived identity that never leaves
the host side, scope and register each value, and never depend on a shared refreshed file. This ADR applies that
pattern to connection secrets. #931 goes one step further for model access and removes even the short-lived value
from the sandbox; this ADR is the step before and must not stand in its way.

## Decision

### 1. A connection can name a credential provider instead of a static secret

A connection gets an optional `credential_provider`. It is mutually exclusive with a stored `secret` (the API
rejects both); everything else about the connection (driver, endpoint, models, default flag) is unchanged.
Where the engine uses the secret of one selected connection (an agent session, a call of an `llm` step or the chat, the
connection check), it asks the provider for a current value instead. Minting is an explicit call for that one
connection. Loading or listing connections (`GET /api/connections`, `llm.list_providers()`, the step intent) never
mints.

Provider kinds, in this order:

- **`command` (first).** A trusted command, configured by an admin (ADR 0030 role, Settings or
  `PUT /api/connections/<name>`). Specs, loops and agents cannot set or change it; it is connection configuration,
  not spec content. It is an argv list (no shell), runs on the host side (section 2) with a timeout (default 60 s),
  and gets an allowlisted environment, not the engine's (the idea of ADR 0050): a base list, the cloud SDK variables
  and the names the admin adds on the connection. `FABRIKANT_SECRET_KEY`, the database URL and the code-host tokens
  are never passed. The argv is shown to admins only, not to viewers of `GET /api/connections`. The command receives
  `FABRIKANT_CREDENTIAL_TTL_S`, the lifetime the step needs (section 3), so it can request a matching expiry. It
  prints one JSON object on stdout: `{"value": "...", "expires_at": "<RFC 3339>"}` (`expires_in` seconds is accepted
  instead of `expires_at`). A value without an expiry is treated as valid for the configured `max_age` (default 1 h).
- **Built-in cloud providers (later).** For example `aws-bedrock`: a short-term Bedrock API key generated
  in-process from the engine's own cloud identity (default credential chain), with the expiry set to the step's
  need. Same contract as `command`, minus the subprocess and the extra tool in the image. Each built-in is a
  slice of its own and does not change this decision.

The command comes first because it covers both deployments without fabrikant knowing any cloud: on a laptop it
uses the operator's own cloud login, on Kubernetes the default credential chain of a workload identity (section 7).
A built-in provider is convenience and hardening (no shell-out, known expiry semantics), not a prerequisite.

### 2. The minting identity lives only on the host side

The provider runs in the process that dispatches the step: the server in `inprocess` mode, the run Job in `dispatcher`
mode (ADR 0102). The server holds `FABRIKANT_SECRET_KEY` and so every stored connection secret. The run Job holds it
only if the operator lists it in `dispatcher.runJobSecretKeys`; by default its pods carry only the database URL. The
minting identity is a new capability for both: a stored secret can only be read, this identity can issue new
credentials. (With `existingSecret`, the variables named in `FABRIKANT_AGENT_ENV_EXTRA` are forwarded to the run Job
as well; that is the Bedrock route section 8 replaces.) A run Job uses a provider connection only if the operator gave
its service account or its environment that identity; otherwise the mint fails as in section 5. The provider **never**
runs in a step pod or a sandbox, and the sandbox never gets the long-lived or the minting credential.

The sandbox gets at most the short-lived value, through the same path as a connection secret after #878, with one
difference. Today a secret is fixed once per dispatch: `apply_to_step` puts it into `password`, and `create_backend`
takes it before the loop that starts the sessions. A minted value is needed per session (section 3), so the engine
hands the backend a fresh value before each session, the way `_refresh_identity_env` does for the GitHub identity. The
sandboxed `opencode` backend does not read `password`: its key is the secret of the LLM connection named in
`<connection>/<model>`, resolved once and cached for the whole backend (`_resolved_target`). There the fresh value
must replace the secret of that resolved target before each session. The value then travels in `ExecutionRequest.env`
(Docker reads it from the docker CLI's environment, Kubernetes uploads it as the env file, never in argv or the pod
spec), and the backend maps it to the CLI's variable. Which variable that is follows the connection's auth mode
(#184); for Bedrock it is `AWS_BEARER_TOKEN_BEDROCK` next to `CLAUDE_CODE_USE_BEDROCK=1` (slice 3). This answers
#721's question "env, a file, or the token channel": env, as for every other connection secret.

**Blast radius, stated explicitly.** Moving the minting identity onto the host side trades two risks:

- A compromised server or run Job can mint values for as long as it runs, and with a cloud identity possibly more
  than that. So the minting identity must be least-privilege: on Bedrock, allow only invoking the configured models
  (and `bedrock:CallWithBearerToken`, restricted to short-term keys with the `bedrock:bearerTokenType` condition),
  and explicitly deny key and credential management (`iam:CreateServiceSpecificCredential` and the rest of
  `iam:*`, `sts:AssumeRole` onward). It must not be able to create long-lived keys.
- A prompt-injected agent can read and send out the short-lived value it was given. Its damage is bounded by what
  the minting identity may do and by the value's lifetime, so the value is minted as short-lived as the provider
  allows (section 3), never "12 hours because that is the maximum".

This is strictly better than both alternatives on the table: a static key in the sandbox (works anywhere until
someone rotates it) and a cloud role on the step pods (one compromised sandbox holds a cluster-wide identity, #931).

**Relation to #931.** #931 removes the value from the sandbox: the tool gateway holds the upstream credential and
the sandbox gets a per-run gateway token. The provider of this ADR is the natural source of that upstream
credential: when #931 lands, the same `credential_provider` feeds the gateway instead of the step's env, and the
connection configuration does not change. Nothing here adds a sandbox-side dependency that #931 would have to
remove.

### 3. Timing: minted before every agent session, never during one

- **When.** Before every agent session, after the connection is resolved and before the sandbox or CLI starts. One
  dispatch of a step is not enough: `_step_agent_backend` starts up to `retries + 1` sessions (default 3), each with
  the full `timeout`. The gate-fix session (`engine._run_fix_session`) and the fix round of `pr_review` start sessions
  without going through `_dispatch_step`; they mint as well, from the connection whose login that session uses (for a
  fix round by the rules of the ADR 0052 amendment in #878), never from another one. An `llm` step and the chat mint
  before the call. There is no background refresh loop: nothing can lapse between mints, and nothing runs when no step
  needs a value. A paused run that resumes (approval gate, ADR 0099) is a new attempt and mints again.
- **Lifetime asked for.** The session's budget: its timeout plus a margin (default 10 min), passed as
  `FABRIKANT_CREDENTIAL_TTL_S`. A provider that can set the expiry (the Bedrock token generator can) mints exactly
  that.
- **Reuse: per session by default.** Each session gets a fresh value, similar to ADR 0093's `per_attempt_mint`. A
  connection can opt into `reuse: shared`: the engine process keeps the value in memory (keyed by connection) and
  hands it to further sessions and runs as long as `expires_at` is later than now plus the session's budget; otherwise
  it mints again. Only one mint per connection runs at a time. The value is dropped when the connection is edited or
  the provider rejects it. In dispatcher mode each run Job is its own process, so nothing is shared across runs there.
  `shared` is for providers whose minting is slow or rate-limited; it widens who holds the same value
  and is therefore opt-in. Values are never written to the database, the run record, a checkpoint or a file.
- **Sessions that outlive the value.** The environment of a running CLI cannot change, so there is no refresh during a
  session. If even a fresh value expires before the session's budget (the provider's maximum, or the generating cloud
  session, is shorter than the timeout), the session still starts with the fresh value; the engine records a warning
  event and a note on the step record. An authentication failure after `expires_at` is reported as `auth`, the class
  `main` uses for rejected agent credentials since #893, with the message "credential of connection X expired mid-step
  (valid N min, step timeout M min)". Some hosts answer an expired token with 403, which has no fixed class
  today: `classify_agent_error` (Copilot) maps the status to `environment`, while for `claude_code` the class depends
  on the error text (`classify_agent_output`). After `expires_at`, a 403 counts as this authentication failure too.
  For GitHub tokens `main` does the opposite since #895: it refuses a sandboxed step whose token would expire during
  it, unless the token file is refreshed meanwhile. The difference is intended here, because most sessions end long before their
  timeout; whether to keep it is open question 7. The remedies are a longer session for the minting identity, a
  shorter step (relay tasks, ADR 0037) or #931. The connection check (section 6) shows the lifetime the provider
  actually returns, so the mismatch is visible before a run hits it. For Bedrock, note that a key generated from
  workload-identity session credentials lives only as long as that session.

### 4. Masking

Every fresh value is registered with `secrets.register_secret` before it is handed anywhere, the same as ADR 0093's
minted tokens and the push credential. The provider's stdout is never logged or quoted, not even in part: if it cannot
be parsed, the value is unknown and cannot be redacted. Messages contain the exit code, the kind of parse error and the
stderr, redacted with the known secrets. A value too short for the masking (under 8 characters) is refused. The
registration is removed some time after `expires_at`, so that a long-lived server does not collect values without end.

### 5. Failure: before the next session starts, classified

A provider that fails (non-zero exit, timeout, unparseable output, empty value, an `expires_at` already in the
past or shorter than the minimum useful lifetime of 1 min) fails the step before the next session starts, with a message
that names the connection and the redacted reason: "credential provider of connection X failed: …". Before the first
session this means no cost and no half-done work. Before a restart or a fix round, an earlier session has already run:
its usage stays on the step record, and its changes are handled as after any other failed session.

The class follows ADR 0035 and the sysexits convention fabrikant's shell steps already use (`failures.py`):
`environment` by default (a broken login or policy needs a human), `transient` when the command exits 75
(`EX_TEMPFAIL`) or times out, so ADR 0036's run retry applies to a cloud endpoint that is briefly unavailable.

### 6. Visibility and audit

- **Connection check** (Settings → Test, `connection_check.py`) runs the provider once, registers the value and uses
  it for the check that a stored secret gets today. For an HTTP LLM connection that is a request to the endpoint. For a
  one-shot CLI such as `claude_code` the secret is not tested today, so the check proves the mint but not that the key
  is accepted, and stays not fully verified. The check then discards the value and shows: provider
  kind, `ok`, the returned `expires_at` and lifetime, and the last refresh (time, outcome, run and step). The API and
  UI never return the value. In dispatcher mode the check runs in the server while real mints run in the run Job,
  under another service account and environment. The result then says nothing certain about the runs, so it is shown
  as not fully verified (`CheckResult.verified`), next to the last refresh a run Job recorded.
- **State without values.** The engine records per connection the last refresh time, outcome, `expires_at` and the
  last error (redacted) in the store, so every process and the check see the same state. No value is stored.
- **Audit.** Each mint is an event (ADR 0091): connection, provider kind, purpose (session, LLM call or check), run,
  step, session number, requested and returned lifetime, outcome, duration and a short hash of the value for
  correlation — never the value. Failed mints are counted in `/api/metrics`.

### 7. Laptop/Docker and Kubernetes

Both are supported by the same `command` provider; only where its own identity comes from differs.

- **Laptop / Docker sandbox.** The server runs on the operator's machine; the command uses the operator's cloud
  login (for example an SSO profile). The sandbox containers never see that login. When the login itself expires,
  the mint fails with `environment` before the step, with the command's message — the same signal the operator
  would see on the command line.
- **Kubernetes.** The server (and, in dispatcher mode, the run Job) needs an identity of its own. Two options:

  | | Trusted command with mounted credentials | Workload identity (e.g. IRSA / EKS Pod Identity) |
  |---|---|---|
  | Long-lived secret | yes, in a Kubernetes Secret mounted into the server pod; must be rotated | none; the platform rotates session credentials |
  | Portability | any cloud or tool the command supports | one cloud per identity; the command (or a built-in provider) uses the default chain |
  | Exposure if the server pod is compromised | the long-lived key leaks and works anywhere until rotated | the identity is usable from that pod while it runs; nothing to carry away beyond short-lived sessions |
  | Session length | as configured for the key | bounded by the platform's session duration, which bounds the minted value (section 3) |
  | Who else gets it | everything that can read the Secret | every pod running under the bound service account |

  Workload identity is the recommended setup on a cloud the cluster runs in; the mounted credential is the
  fallback for other clouds and providers. In both, the identity belongs to the server's and the run Job's
  service accounts only, and is least-privilege per section 2. Because workload identity follows the pod's service
  account, step pods must run under an account that is not bound to it. Step pods name no service account and so use
  the `default` account of the step namespace; ADR 0075 gives them no ServiceAccount token, but no admission policy
  enforces that yet (`deploy/helm/fabrikant-steps/README.md`, "Limits"). Helm cannot see a binding made on the cloud
  side, so the deployment docs must tell the operator to leave that account unbound.

  **Relation to #439.** That open issue proposes the other direction for steps that need cloud access themselves: a
  dedicated service account on the execution pod, "never on the server's account". The two cover different needs. In
  #439 the step's own code calls the cloud. Here only the model login is needed, and the sandbox gets a short-lived
  value instead of an identity. Whether that split is accepted is open question 6.

### 8. Migration

Static secrets keep working unchanged. Existing external refresh loops (a helper spec or a cron job writing a value
into an env file or a connection) keep working too: nothing reads them differently. An installation moves by
setting a provider on the connection (which clears its stored secret) and then stopping the external loop. For Bedrock
this replaces the route that `docs/backends.md` ("Amazon Bedrock") describes today, with the key in
`FABRIKANT_AGENT_ENV_EXTRA` and a restart for every new key; the docs gain a how-to for the change.

## Alternatives considered

- **Keep the external refresh loop.** Rejected: it keeps all three weaknesses of the context.
- **A background refresher in the server** that renews values before they expire. Rejected: it is the external
  loop moved inside, with the same lag window when the process sleeps, and it holds values nobody needs. Minting
  before each session has no window.
- **The server mints and stores the value encrypted in the database for run Jobs.** Rejected: it persists live
  secrets and makes every value shared; a run Job that is allowed to use the connection can mint for itself.
- **A cloud role on the step pods.** Rejected: one compromised sandbox holds the identity, and on a cluster that
  identity is shared by every step (#931).
- **Built-in cloud providers first.** Deferred: the command covers the same cases now, and each built-in needs its
  own SDK dependency and tests.
- **Shared (per-process) cache by default.** Rejected as the default: a value per session keeps its lifetime and
  audience to that session; `shared` remains for providers that need it.
- **Model access through the tool gateway now (#931).** The better end state, but a larger change (gateway route,
  run-token minting, backend wiring, Helm); this ADR fixes the late-failure and masking problems first and feeds
  #931 later.

## Consequences

- (+) A failed mint stops the step before the session that needs the value, with a clear `environment` or `transient`
  message, instead of a late authentication error. Before the first session nothing has been spent yet; overnight runs
  work because every session gets a fresh value.
- (+) Every short-lived value is masked by value and audited without the value.
- (+) No refresh loop to monitor; the connection check shows expiry and the last refresh.
- (−) The engine process gains a minting identity or a command with its own credentials; it must be least-privilege,
  and that is the operator's responsibility (the docs give an example policy; fabrikant cannot enforce it).
- (−) A trusted command is code an admin runs on the server. It is restricted to admins and to the connection
  configuration, never spec content. Today `PUT /api/connections/<name>` only stores data; with this kind, a stolen
  admin session can run commands next to the minting identity (open question 8).
- (−) A step longer than the value's maximum lifetime still fails at the expiry; this ADR makes it visible, #931
  removes it.
- (−) A short-lived value in the sandbox can still be exfiltrated within its lifetime; #931 removes that.

## Follow-up amendments

- ADR 0052: a connection's secret is either stored or provided by a `credential_provider`; the connection check
  reports the provider's state.
- ADR 0052, amendment 2026-12-24 (#878; needed for slice 3): it allows exactly two login variables for `claude_code`,
  keeps `CLAUDE_CODE_USE_*` and `AWS_BEARER_TOKEN_BEDROCK` out of the step when the connection has a secret, and knows
  only the billing kinds of these two logins. A Bedrock mode changes all three rules.

## Slices (to be filed after the decision)

1. **Provider model and `command` kind:** connection columns (migration), API and validation (mutually exclusive with
   `secret`, admin only), mint before every session with per-session or `shared` reuse, masking, failure
   classification. Typed at the subprocess boundary: a provider configuration and a minted credential with value and
   expiry, the value kept out of its `repr`. The slice says whether it shares ADR 0093's `StepCredential`. A provider
   connection has no secret when it is saved, so the auth mode that #878 checks together with a stored secret is
   required there as well. The minted value replaces the backend's own secret, and a provider connection never
   falls back to the server's login. A mint failure keeps the usage of earlier sessions. Tests cover at least: no
   server login in a step of a provider connection, a mint failure before the second session, both fix-round paths,
   malformed output that contains the value, concurrent `shared` mints, and a listing that must not mint.
2. **Visibility:** refresh state in the store, connection check and Settings UI (expiry, lifetime, last refresh),
   audit events and metrics.
3. **Bedrock auth for `claude_code` connections** (builds on #878, part of #184): a connection in Bedrock mode
   puts its secret into `AWS_BEARER_TOKEN_BEDROCK` with `CLAUDE_CODE_USE_BEDROCK=1` and the region, and grants the
   Bedrock runtime endpoint for the region in the egress allowlist (ADR 0087). **Bedrock needs this slice before or
   together with slice 1:** #878 knows only the modes `api_key` (refuses a value without the prefix `sk-ant-api`) and
   `subscription` (sends it as `CLAUDE_CODE_OAUTH_TOKEN`), and drops the server's Bedrock variables, so a key minted
   by slice 1 alone would be refused or fail at the login.
4. **Deployment docs and Helm:** workload identity on the server and run Job service accounts (never the steps'),
   a least-privilege policy example with the explicit denies, the laptop how-to, and the migration away from a
   helper spec.
5. **Built-in `aws-bedrock` provider** (later, optional).

## Open questions

1. **Env connections.** Should `source: env` connections get a provider too (e.g.
   `FABRIKANT_LLM_<NAME>_CREDENTIAL_COMMAND`), or are providers for UI/database connections only?
2. **Mid-step refresh.** For steps that must outlive the value before #931 lands: a value file on a read-only mount
   that the host renews, read by the CLI through a helper (the mechanism of #534/#573, and for Claude Code its
   `apiKeyHelper` setting), or no mid-step refresh at all and wait for #931?
3. **Revocation.** Bedrock short-term keys cannot be revoked individually. Should the `command` kind accept an
   optional revoke command for providers that can (called when the attempt ends, best effort, as in ADR 0093
   section 4)?
4. **Retry after rejection.** #778 asks for one re-mint and retry when a host rejects a fresh credential. For
   in-process `llm` steps and chat this is cheap. For agent steps a restarted session mints anyway (section 3), but an
   `auth` failure is not retried today. In scope here, or a slice of its own?
5. **Where the command's own credential is stored** on Kubernetes when no workload identity is available stays
   with #477 question 1.
6. **Minting on the server's and the run Job's accounts.** Is that accepted for model access, with #439 limited to
   steps whose own code needs the cloud?
7. **A fresh value shorter than the session's budget:** start with a warning (this ADR), refuse as #895 does for GitHub
   tokens, or a setting per connection?
8. **Should the `command` kind be off** until the operator enables it in the server's environment, so that admin access
   to the API alone is not enough to run commands?
9. **Order:** does slice 1 ship together with slice 3? (#878, which both build on, is merged.)
