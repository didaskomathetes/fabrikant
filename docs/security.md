<sub>📚 [Docs](README.md) › [Secure it](README.md#-secure-it)</sub>

# Security controls

Summary of the controls in the code. The map of trust boundaries and gaps is the [threat model](threat-model.md);
decisions are in the ADRs. Agent-process isolation (env allowlist, egress proxy, sandbox) is in
[backends.md](backends.md#security-layers-for-agent-processes).

- The server binds to **127.0.0.1 only by default**; other addresses only with `FABRIKANT_AUTH=local` or `oidc`
  ([auth](auth.md))
- The API is hardened against cross-origin: writing requests (`POST`, `PUT`, `DELETE`) are accepted only from the
  own origin (no `Access-Control-Allow-Origin: *`), so that an arbitrary web page in the operator's browser can't
  fire shell steps (drive-by RCE). Optional: `FABRIKANT_TOKEN` enforces a bearer token for all writing endpoints
- Decision requests are answered only by a human: a logged-in operator in the UI or the local operator with the
  CLI. The API token `FABRIKANT_TOKEN` is a machine credential and never responds. With `FABRIKANT_AUTH=none` every
  local caller counts as the operator — a single-user convenience, not a boundary against an agent with shell
  access on the host (issue #341)
- Pushing to a protected branch is refused by every push path: `main`/`master`, the repository's default branch, the
  project's `protected_branches`, branches GitHub rulesets restrict and branches with push-restricting classic
  GitHub protection when the token in use may read them (`administration: read`, a broad permission for a read-only
  check, so it is optional and silently skipped without it) (the spec's `protected:` list is legacy and informational
  only). A run pushes only to its one bound branch, and a `git_push` request only to its run's
  bound branch. The branch is bound at run start from the loop's branch template and the run's start variables, never
  from what steps, LLMs or agents produced (also not when a paused run resumes). Start variables are only as trusted
  as whoever can start runs: a manual, API or MCP start passes `initial_vars`, so anyone allowed to start a run of
  the loop picks its branch within what the template allows (protected branches still apply)
- The push policy judges the run's own change: content the run merged in from published commits (e.g. `main` merged
  into a PR branch) is not checked against `protected_paths` and is never squashed into the run's commit
- Substituted branch/head names (`git`/`pr` step) are validated before git/API calls (allowlist `[A-Za-z0-9._/-]`, no `..`, no leading `-`, max length)
- Git commands fabrikant runs on the host run without the repository's hooks and `core.fsmonitor`
  (`fabrikant.gitenv`): a hook the worktree's content can select would run with fabrikant's rights. Operator
  hooks (`pre-commit`, `commit-msg`, git-lfs `pre-push`) therefore do not run either; run those checks as a
  `sandboxed: true` shell step and LFS uploads with `git lfs push` in a shell step
- No step can read outside `workdir`/`WEB_DIR` (path traversal check); `report.write` paths must stay inside the
  project root
- LLM steps inject only schema keys into the ctx (no overwriting of trusted variables — untrusted input stays
  data)
- Secrets are masked from logs **and** run records (env + `fabrikant.env` + spec env values); git error messages
  are redacted
- Alert issues are posted to the (public) repository: before posting, the log tail (issue body, slack, webhook)
  and the issue title are scrubbed of secrets **and** PII — deployment paths (`/data/…`, `/home/<user>/…`),
  local hostnames (`localhost`, `gpu01:8080`, `*.duckdns.org`, `*.ts.net`, `*.internal`, …), private IPs
  (incl. IPv6 unique-local), email addresses, long base64/hex token shapes — plus operator patterns from
  `FABRIKANT_REDACT_PATTERNS` ([triggers](triggers.md)); if redaction fails, the original text is withheld
  and a short fixed text is posted instead (with a warning in the server log that omits the text)
- Webhook/alert intake is HMAC-signed; webhooks can add replay protection (`replay_protection`, [triggers](triggers.md))
- SonarQube: use only the cached token from `state/sonar-token.txt` (`state/` and `fabrikant.env` are
  gitignored); `SONAR_ADMIN_PASSWORD` serves exclusively to mint a fresh token — never write it to the repo,
  issues, commits or logs
- Spec changes from the LLM chat are written only after `apply`
- Agent containment: file tools confined to the workdir; shell access requires a non-root/container deployment
  for real isolation
- The Kubernetes egress proxy is default-deny: it reaches the internet on 443 (and 80 unless `egressProxy.httpsOnly:
  true`, or `chat.httpsOnly` for the chat proxy) except the private, link-local and
  other special-purpose ranges (ADR 0051/0075). The one opt-in is `egressProxy.privateHosts` of the
  `fabrikant-steps` chart — an additive NetworkPolicy that lets the **proxy pods only** (never execution or sandbox
  pods) reach the listed CIDRs on the listed ports; the schema allows a `/32` or a small prefix (never wider than
  `/24`) only within the private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) — loopback, link-local
  (cloud metadata) and other special-purpose ranges are rejected, so the opt-in cannot pierce the ranges the
  default policy excepts. Trade-off: each entry makes that host reachable for every agent whose name allowlist
  (`egressProxy.allowlist`) includes it — a private-network LLM host must be in both lists. Without the value the
  default-deny behaviour is unchanged. See [helm values](helm-values.md).
