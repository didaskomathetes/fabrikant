<sub>📚 [Docs](README.md) › [Secure it](README.md#-secure-it)</sub>

# fabrikant threat model

**Status:** DRAFT — not an ADR. A living document: update it when a trust boundary or
a control changes, and link the ADR that made the change. Individual decisions stay in
ADRs; this page is the map that connects them.

**Reviewed against:** ADRs 0008, 0010, 0026, 0030, 0050, 0051, 0054, 0060 (incl. its
stage-C amendment), 0064, 0065, 0066, 0078 (chat copilot amendment). Items marked *(verify)* were derived from ADR text
and not checked against the code.

## 1. What is being protected

| Asset | Why it matters |
|---|---|
| Forge credentials (GitHub/GitLab tokens, reviewer identity) | Merge/push rights are the factory's real-world effect |
| LLM provider keys | Spend and abuse |
| Target repositories and their secrets | Source of truth; may hold deploy credentials |
| The host (developer machine / homelab) | Agents execute code there unless sandboxed |
| Run store, specs, goldens | Integrity of audit trail and of "what passed" |
| Approval decisions | The human gate is the last control before an effect |
| Budget (tokens, CI minutes, API quota) | Runaway loops cost real money |

## 2. Who attacks, and how

fabrikant's core premise: **an agent is a process that reads untrusted input and can act.**
Design for the case where the model is fully controlled by an attacker.

| Actor | Capability | Typical vector |
|---|---|---|
| Content author (issue/PR text, web page, search result, dependency, README) | Puts instructions in text the agent reads | Prompt injection |
| Malicious or compromised upstream (repo code, packages, MCP client) | Runs code or sends tool calls | Supply chain, confused deputy |
| Other local user/process on the same machine | Reaches localhost ports, files, stdio servers | Unauthenticated local endpoints |
| Network attacker | Controls DNS/hosts the fetcher or agents contact | SSRF, DNS rebinding |
| The model itself (error, not malice) | Hallucinates a destructive step | Over-eager tool use |
| An authorised but careless operator | Approves without reading | Approval fatigue |

Out of scope: a compromised host kernel, a malicious fabrikant maintainer, physical access.

## 3. Trust boundaries

```
 untrusted input ──► [ fetcher / parsers ] ──► [ agent (model) ] ──► [ tools / forge / shell ]
 issues, PRs, web      scan = signal only        UNTRUSTED actor        effects happen here
 search results        (never grants)            ▲                      ▲
                                                 │ capability limits    │ human gate (approve)
 MCP client ──► [ fabrikant server ] ───────────────┴──────────────────────┘
 (stdio, local)   run store · specs · goldens · audit log
```

Boundaries that matter, in order of how much they carry:

1. **Agent ↔ credentials and network.** What an injected agent can reach.
2. **Agent ↔ effects.** What it can change without a human.
3. **Control plane ↔ its callers.** Who may start, approve, reject runs (HTTP, CLI, MCP).
4. **Fetcher ↔ internal network.** SSRF.
5. **Evaluator ↔ the thing evaluated.** Goldens and judges must not be editable by the
   change they judge.

## 4. Design rules

1. **Assume the scan missed.** Content scanners (injection patterns, quarantine) are
   *detection and telemetry*. They may route work (e.g. quarantine → human review). They
   must never *grant* anything: a `clean` verdict unlocks no capability the agent would
   not already have.
2. **Capabilities, not instructions.** Limits live in the platform (env allowlist,
   network, container, tool set), never in the prompt.
3. **No fetch plus write in one loop** without a human gate between them.
4. **The builder is not the reviewer** (ADR 0010); one identity must not both start and
   approve a run.
5. **Evaluators are not self-editable.** A change must not be able to re-baseline the
   golden or alter the judge that scores it in the same change.
6. **Every re-execution is metered.** Replay, eval and optimisation multiply spend and
   side effects; they need a cost/blast-radius cap before they run unattended.
7. **Fail closed.** Unparseable address, unknown role, malformed golden → deny/error,
   never "treat as empty".
8. **The deployment profile decides authentication.** Local single-user setups need no
   auth (the OS user is the identity); a hosted/cloud profile must have authentication,
   a per-caller identity and RBAC, and must refuse to start without them (the same
   principle as `auth.check_bind` in ADR 0030). One profile setting drives every
   control-plane surface (HTTP, MCP) so they cannot drift apart.

## 5. Existing controls

| Control | Boundary | Source | Status |
|---|---|---|---|
| Untrusted values reach shell steps via `env:`, not inline substitution | 2 | ADR 0008 | Accepted |
| Dual identity: builder ≠ reviewer | 2 | ADR 0010 | Accepted |
| Protected paths: pushes in the server process (`git` step, `pr_review` fixer) are checked (child processes get the policy through their environment: cooperative only, #338); `decide` paths become a `git_push` decision request a human operator approves on the rendered patch (agents and the `FABRIKANT_TOKEN` machine credential never respond; auth `none` trusts every local caller as the operator, #341), pushed as one commit by a separate host-only identity (`contents`+`workflows`, one repo), so the builder never holds `workflows` | 2 | ADR proposal 0078 | Stage 1 (GitHub) |
| Pattern-based secret redaction in alert log tails | 1 | ADR 0026 | Accepted |
| Local users, roles (`viewer`/`operator`/`admin`), CSRF, loopback bind, audit fields | 3 | ADR 0030 | Accepted; default mode `none` |
| Agent env allowlist — agents do not inherit `os.environ` | 1 | ADR 0050 | shipped (`agentenv.build_agent_env`, used by the one-shot backends) |
| Egress default-deny via allowlist proxy; internal sandbox network | 1 | ADR 0051 | Accepted, implemented |
| Per-run agent container (cap-drop, read-only, limits) | 1, 2 | ADR 0054 | Opt-in; image/host-exec points open |
| Fetcher: approval by domain/URL, SSRF guard, scan stages A/B/C (C = in-process detector; scan is signal only, a verdict never grants capability), quarantine, ledger | 4 | ADR 0060 | Accepted (2026-11-19) |
| Chat copilot: tools only for logged-in users (no tools with auth `none`, the API token or `fabrikant chat`); one read-only tool set (specs, runs, logs, schedule, decision requests; nothing that starts, pauses or decides, no connections or secrets), masked and size-limited, RBAC per tool checked in the registry, acting as `chat:<user>/<session id>` that never responds; CLI providers only in the sandbox, behind a chat egress profile of their own (Docker network + proxy; Kubernetes chat pods + chat proxy + NetworkPolicies, verified by the isolation gate and `helm test`), reaching the tools on a listener of their own (only `POST /api/chat/mcp`) with a token per chat request bound to the user (memory only, hash in the server, expiry, call budget); at most two chat CLI executions per user; HTTP providers get the same tools as function calling, run in-process | 1, 3 | ADR 0078 "Chat copilot", ADR 0064 "Profiles" | Docker and Kubernetes |
| Stored chat sessions: reachable by their owner only (not by an `admin`; database access and backups hold them all), messages, answers and size-limited tool calls masked before the write (best effort, as in ADR 0026); replayed turns count as untrusted (they can quote logs and model output): never in the system prompt, prompt tags such as `<human_decision>` and the markers of the common chat templates neutralized, one JSON line per message for CLI providers, tool output not replayed. Injected text can still influence the model; what it can do stays limited by the tools above | 1, 3 | #740 | implemented; no retention limit yet (#742) |
| Spec changes are `spec_change` decision requests (ADR 0078 stage 3): complete subject, stale `base_hash`, introduced secrets and masked values on changed lines refused, only a human operator decides (a projects-directory spec: written on approval with a compare-and-set on its hash; a target-repository spec: its pull request's merge decides); the old JSON proposals and their endpoints are gone. A target-repository request commits to the branch `fabrikant/spec-change/<request id>` and opens its pull request **when it is created**, through the code-host API, outside the push service and `protected_paths`: a second push path (#338) | 2, 3 | ADR 0078 | Stage 3 |
| Project memory (ADR 0079 stage 1): a memory is written only through a `memory_change` decision request a human operator approves (agents, the chat copilot and the API token never respond); complete subject, secret-shaped values refused, a stale base refused at creation and stale at the response, the write in the response's transaction with the base checked again under the row lock; the chat's `propose_memory` needs `operator`; nothing deletes a memory in stage 1 (`expire` is a request; deletion follows separately). Runs are not given memories yet (stage 3 adds the injection, pinned by hash and delivered one-way) | 2, 3 | ADR 0079, ADR 0078 | Stage 1 |
| Hosted MCP profile (`/api/mcp`, opt-in `FABRIKANT_MCP_HTTP=1`): refused without authentication; a per-user API token per client (256 bits, SHA-256 at rest, shown once, optional expiry, revocable — checked on every request, so revocation cuts a client off on its next call; void after a password change or re-creation of the user; no token self-service for OIDC sessions below admin); the token user's ADR 0030 role checked on every `tools/call` (`403` before the tool runs, re-checked in the writing tools), `FABRIKANT_MCP_READONLY` on top; audit actor `mcp:<user>`; results masked like the local profile; not reachable through the webhook tunnel host; any request with an `Origin` header is refused (DNS rebinding) | 3 | ADR 0064 "Hosted profile" | Accepted (amended 2026-12-16) |
| MCP server: stdio only; `--read-only` wins over every opt-in; no approve/reject tools at all (run gates are decision requests only humans decide, ADR 0078; `--allow-approvals` has no effect); `spec_change` requests (`--allow-spec-write`) are off by default; secret-looking values masked; spec changes only as requests a human decides. Other mutating tools (e.g. `start_run`) are on by default unless `--read-only` | 3 | ADR 0064 | Accepted (amended 2026-11-23) |

## 6. Known gaps and residual risk

Ordered by how much damage they allow.

1. **MCP control plane: auth must follow the deployment profile.**
   - *Local (stdio):* no auth is acceptable; the caller is whoever spawned the process.
     Residual risk: a prompt-injected agent that has the server configured can start
     runs and approve its own. Mitigations: `--read-only`, and either keep
     `approve_run`/`reject_run` off unless explicitly enabled, or forbid the client that
     started a run from approving it.
   - *Hosted/cloud:* stdio does not apply. Needs an authenticated HTTP transport, one
     identity per client, RBAC reusing the ADR 0030 roles (`viewer` read tools,
     `operator` start/approve/reject, `admin` the rest), the real identity in the audit
     actor instead of the constant `mcp`, and a refusal to start without auth.
   - *Today:* both exist (ADR 0064 amendment 2026-12-16): the local profile and the hosted profile at `/api/mcp`
     (authentication required, a personal API token per client, roles per call, `mcp:<user>`); the chat copilot's
     tools are a narrower hosted profile (a token per chat request bound to the user). Residual risk of the hosted
     profile: a stolen token acts as its user until it expires or is revoked (set an expiry; revoke on loss), and
     an operator's token can start runs and ask for spec changes. MCP cannot approve
     or reject at all (ADR 0078: run gates are `step_run` decision requests, decided by a human
     principal only), and spec changes go through `spec_change` requests a human decides.
2. **The chat copilot reads text that others wrote.** Specs, run logs and decision requests carry issue text,
   agent output and PR titles; a model that follows injected instructions in them can at worst read more
   fabrikant data through its tools — masked, size-limited, the same the user could read in the UI — and answer
   with it to the user who asked, and create a `spec_change` request (its one write tool) that a human reviews in the
   inbox — the whole diff and the complete new spec, secrets it would add refused. It cannot start, stop or decide
   anything, cannot reach connections or secrets,
   and a sandboxed CLI reaches only its LLM API and the MCP endpoint. What the tools return also goes to the LLM
   provider (as before, when the server pasted specs into the prompt — now masked). Residual: masking is
   pattern-based; a secret under an innocuous key in free text can pass. A change a human approves can add shell
   steps (= code execution): the review is the control, as for any spec edit. The chat MCP endpoint is a narrow hosted MCP profile
   (gap 1): only with authentication, one path on a listener of its own, a token per chat request bound to the user,
   ADR 0030 roles. See the review below.
3. **Auth mode defaults to `none`.** Safe only while bound to loopback and used by one
   person. Any shared deployment must set `local`/`oidc`.
4. **Fetcher auto-approves URLs that came from search results.** The search engine is
   therefore part of the attack surface (SEO'd page → approved fetch). Read-only egress
   plus an injected page still permits exfiltration through URLs and queries (accepted
   residual in ADR 0060). *Needed:* approve for the fetch only, never for links followed
   from fetched content; per-session byte/rate caps on outbound traffic.
5. **Replay and eval re-execute real side effects.** There is no dry-run or recorded-I/O
   mode, so an eval can comment on PRs or notify. Gated only by a confirmation prompt.
6. **Goldens sit next to the spec.** A change to the pipeline can re-baseline its own
   evaluator in the same PR.
7. **No budget enforcement yet** (issue [#75](https://github.com/didaskomathetes/fabrikant/issues/75)). Re-executing features can multiply spend.
8. **Several security ADRs are still Proposed or Draft** although the features ship, so
   later ADRs rely on foundations whose status says otherwise.
9. **Secret lineage is not tracked** — which run touched which credential is not
   recorded.
10. **Versioning is undefined** for specs and golden files; a migrated spec against an
   old golden reads as a spurious regression.

### Chat copilot: architecture and security review (ADR 0078 "Chat copilot", #363)

**Trust boundaries.** (1) Browser → server: `POST /api/chat` needs a session with `operator` and CSRF; only then does
the request get a tool scope. (2) Server → chat container/pod: the prompt over stdin, the system prompt in the
throwaway exchange repository (a summary, no spec text), the token in memory (Docker `-e NAME`; Kubernetes the
memory-only env file). (3) Container → LLM provider through the chat proxy: the provider sees the prompt and every
tool result (masked), as it saw the unmasked specs before. (4) LLM → MCP → server: the listener takes only a live
token; the registry checks the role on every call; 64 calls per token.

**The token.** Lifetime ≤ the chat timeout + 30 s, revoked at the end of the request, usable only on the listener,
only for that user's role. Inside the container it is the CLI's credential, so whoever controls the CLI can replay it
until it expires; the model cannot read it because the CLIs get no tool besides MCP (`claude`: no built-in tools,
strict MCP config; `copilot`: the allowlist `--available-tools` names only the fabrikant tools, and shell, write,
read, url and memory are denied besides; `opencode`: no tools in the chat at all). For copilot 1.0.129 the tool list
of a request, a call of an offered tool and the refusal of other calls were checked with a stand-in model; a model
reply through the real service is not checked yet, and none of it runs in CI (#370). On the network it is
encrypted from the CLI to the listener when the listener has a certificate (`FABRIKANT_CHAT_MCP_TLS_CERT`, #365);
without one it travels in clear text between the container, the chat proxy and the listener. With Docker, `docker inspect` shows it while the container lives (docker socket = host root, #369).

**Prompt injection** (issue text in run logs, agent output, spec comments). The worst case: the model reads more
fabrikant data (masked, the same the user sees in the UI) and answers the user with it, or — with `spec_change`
(#364) and an `operator` — creates a request that a human must approve in the inbox, where the whole diff is shown.
For a spec in a target repository that request already writes to the code host before anyone decides: a commit with
the complete new spec on `fabrikant/spec-change/<request id>` and a pull request (see "Interactions"); CI that runs on
pull requests runs on it. It cannot start, stop or decide anything, read secrets or connections, or reach any host
but its API and the listener. Residual: masking is pattern-based; a reviewer can approve their own chat's request (`self_approval`,
#343); a human who approves without reading can accept a harmful spec (shell steps).

**Exfiltration paths.** The LLM provider (by design; choose the provider as you would for the data). The chat proxy
allowlist: only API hosts that accept nothing an attacker can read back, and the listener. MCP responses go only to
the container. DNS: none on Kubernetes; on Docker the embedded resolver is a defence-in-depth gap (#368). The answer
itself goes only to the user who asked.

**RBAC.** Read tools `viewer`, `create_spec_change` `operator` (#364); the chat endpoint itself needs `operator`, so
`viewer` matters for callers of the registry, not the web chat. Roles are global: no per-project scoping (#367).

**Denial of service.** Per token 64 calls; per request 8 rounds, 8 calls per round, the chat timeout; per user two
chat CLI executions. No global cap on chat sandboxes or concurrent HTTP-provider loops, no rate limit (#366).

**The dedicated listener.** It serves one path, over TLS once a certificate is set (else plain HTTP), only chat tokens, and 404 while authentication is off. With an `https://` URL the chat proxy also permits tunnels to that port on the other allowlisted hosts (its `ConnectPort` is not tied to a host);
the main server stays on loopback. Docker: bind it to the host side of the chat proxy's own bridge
(`fabrikant-chat-egress`), which no other container is on — not `docker0`, which every container on the default
bridge reaches; with rootless Docker or Docker Desktop that bridge is not a host address, and the residual risk is
other containers reaching the listener, which still needs a live chat token (agents' proxy has no
allowlist entry for it; agent containers have no route). Kubernetes: a port, a Service and a NetworkPolicy that admit
only the chat proxy; the step proxy cannot reach private ranges — verified on a Calico kind cluster (#371 automates
it).

**Interactions.** ADR 0075 stage 3: chat pods are created by the server's client process like step pods; when the
run orchestrator creates pods, the chat profile and the memory-only token channel go with it. #338 (one push path):
**a second push path.** A `spec_change` of a target repository (#364) writes a ref at request creation — a commit of
the complete spec to `fabrikant/spec-change/<request id>` and a pull request, with the server's hosting credential
through the code-host API — outside the push service and its `protected_paths` check, and a prompt injection in the
chat of an `operator` can trigger it. Bounds: the branch name is derived from the server-made request id only and
checked against that pattern before anything is written (never a default or protected branch, never a name the
creator picks); the commit changes one file, the spec at the path fabrikant resolved, with content that validated,
adds no secret and holds no mask; it starts at the commit the spec was read from; merging stays a human's act on the
host, under its branch protection. Tracked on #338 until every ref write goes through the push service.
#341: auth `none` is the local-operator convention, and there the chat has no tools at all; with authentication on,
`fabrikant chat` (the CLI) gets no tools either, so a host shell user is never a chat principal.

## 7. Where truth lives

| Data | Location | Consequence |
|---|---|---|
| Specs, goldens | Git (target repositories) or the projects directory; `spec_change` requests in the run-store database | Reviewable, tamper-evident |
| Run records and logs | Local run store | A golden's `baseline_run` id exists only on the machine that made it; CI cannot resolve it |
| Approvals / audit actor | Run record | Only as good as the identity recorded |
| Credentials | Environment / env files | Must not reach agent processes (ADR 0050) |

## 8. Open questions for the owner

- ~~Single-user or shared MCP?~~ Decided: it depends on the profile — no auth locally,
  authentication + identity + RBAC when hosted (rule 8). Approve/reject are not offered over
  MCP at all since ADR 0078 stage 2 (`--allow-approvals` has no effect).
- Should replay/eval default to recorded I/O with live re-execution as an explicit mode?
- Where should the budget cap live (per run, per project, per day), and what happens at
  the cap (stop, queue, ask)?
- Does the fetcher belong in the core product or in a separate profile with its own
  threat model?

## 9. Keeping this current

Update this file in the same PR whenever a change adds a caller of the control plane,
a new place content enters the system, a new way to execute code, or a new store of
credentials. Review the gaps list each release and turn items into issues.
