# ADR 0095: Agents read project memory through a gateway during the run and propose changes for after it

**Status:** Accepted (2026-12-17: server side implemented in #629; proposed 2026-12-17); amendment proposed (2026-12-18, #632), pending the maintainer's decision
**Amends:** ADR 0060 §4 (loop `access` as a mapping, built-in profiles; §4a)
**Relates to:** ADR 0079 (project memory; decides the runtime query from the sandbox that decision 5 left open),
ADR 0078 (decision requests), ADR 0071 (agent results are data), ADR 0060 (injection scan), ADR 0051/0054 (egress
proxy, sandbox exchange), ADR 0061/0065 (replay, golden evals), ADR 0089 (memory sealing), ADR 0036 (retry chains)

## Context

ADR 0079 stage 1 stores memories and writes them only through `memory_change` requests, but no agent step sees a
memory and none can propose one. Decision 5 of ADR 0079 asks for reads at run time and leaves open how an agent
*inside the sandbox* reads memory: the sandbox has no channel to the server (ADR 0054), and run jobs do not call the
server (ADR 0075).

## Decision

1. **Reads go through a memory gateway in the egress network.** An agent session calls the gateway, never the
   server. The gateway offers a fixed allowlist of read tools (`memory_list`, `memory_get`, `memory_search`,
   `memory_proposed_in_run`), makes the call to the server itself (`POST /api/memory-gateway`) with its own
   credential (`FABRIKANT_MEMORY_GATEWAY_TOKEN`) and the session's run token, and forwards only the result into the
   sandbox. The sandbox holds no server credential and cannot reach the server.
2. **Run tokens.** The engine mints one token per agent session and revokes it when the session ends; only its
   SHA-256 is stored. A token is valid only while its run is running. It is worth nothing without the gateway's
   credential.
3. **Read policy.** Reading is the built-in access profile `memory-read`, granted by default. A loop opts out with
   `access: {memory-read: forbidden}` — this ADR amends ADR 0060 §4 with that mapping form (§4a): `granted` and
   `forbidden` per profile, built-in profiles with a default state, `ask` reserved for one-off grants. No token is
   minted for a loop that opted out, so no session of it can read. `memory: false` on an agent step turns the whole
   exchange off for that step.
4. **What a live run reads:** the active memories of its project and the global ones — never superseded, expired or
   sealed versions. A memory a run read once keeps that version for the rest of the run.
5. **Memories are trusted input.** They are human-approved *(since 2026-12-25 a scoped API token can approve one too; such a
   memory stays unapproved data until a person approves it, ADR 0078, "Amendment 2026-12-25")*; the
   gateway hands them over as trusted context (marked
   with the run's nonce, like a `<human_decision>` block), not as untrusted data. The repository and the spec still
   win over a memory that contradicts them (ADR 0079 decision 5).
6. **Every read is recorded** (`run_memory_refs`: memory, version, content hash). That is the run's frozen set.
7. **Replays and golden evals read only the frozen set** of the original run (`replay_of`, followed to the first run;
   a golden eval replays its baseline run). Search ranks within the set; everything else answers "not found", as if
   it did not exist. **Sealing wins:** a frozen version that was sealed or deleted since is reported unavailable and
   recorded as a gap (`run_memory_gaps`); the replay is then not faithful. A replay's own reads are recorded too.
8. **Writes are proposals, handled by deterministic steps:**
   - The agent writes `.fabrikant-session/memory/requests.json` (at most 10 entries, 256 KiB) in the
     `memory_change` subject's form. The session directory travels back from the sandbox (ADR 0054).
   - **After each session** the engine takes the file and checks each entry's shape. The injection scan of ADR 0060
     runs on its text: `quarantine` drops it with a warning, `suspicious` keeps it with the findings. The secret scan
     drops an entry that holds a credential. What is kept is stored at once (`run_memory_proposals`).
   - **Within the run and its retry chain** (earlier attempts via `retry_of`) kept proposals are readable through the
     gateway (`memory_proposed_in_run`) as *unapproved* data with their scan verdict — never as memory, never by
     another run. A builder's finding is not lost for the fix rounds of the same run or for a retry.
   - **After the run** the synthetic step `memory-proposals` files each kept proposal as a `memory_change` request
     made by the run (`run:<id>`, an agent actor that never responds; not blocking). The review shows the scan
     findings. The kind validates it completely and a human approves or rejects it. A refused proposal is recorded
     with its reason and never filed twice; nothing here changes the run's outcome. **A replay files nothing.**
9. **The gateway is the fetcher grown up.** The fetcher of ADR 0060 already makes calls for the agent on the host
   side and hands back only scanned, framed results. It becomes the egress-side tool gateway: a long-running
   service next to the allowlist proxy (separate process, same lifecycle and network placement), with fetch and
   memory as its first tool providers — each with its own trust label (fetched pages untrusted, memories trusted)
   and its own credential, which the sandbox never sees. The relay's file-based fetch requests stay.
10. **Rollout.** This ADR's server side (tokens, route, recording, frozen sets, proposals and filing, the `memory-read` profile)
   comes first. The gateway container and the backends' MCP configuration follow for Docker, then for Kubernetes
   (steps chart and NetworkPolicy). Until the gateway runs, agents can propose but not read.

## Consequences

- Agents read approved project knowledge without any path from the sandbox to the server; the only new caller of the
  server is the gateway, with its own credential.
- Runs are replayable with the memory they actually read; a sealed entry is never resurrected by a replay.
- What agents learn reaches the review queue with the run as its source, scanned twice (per session, and the kind's
  secret scan); nothing they write takes effect before a human approves it.
- Within a run, a later step can build on an earlier step's unapproved finding — labelled as such.
- A session reads only what the model asks for; the prompt names the tools. A pushed block (ADR 0079 stage 3) can be
  added on the same recorded set.
- Three tables (`run_memory_refs` already existed): `run_memory_gaps`, `run_memory_proposals`, `run_memory_tokens`
  (migration 0024). Sealing (ADR 0089) is not built yet; until then only deleted versions become gaps.

## Alternatives considered

- **A snapshot file in the session directory:** no new component, but the agent cannot search, a run is pinned to
  everything rather than what it read, and replays freeze more than they need.
- **The sandbox calls a server MCP endpoint through the proxy:** a server credential in the sandbox, next to
  untrusted input, and a new way into the server from every agent container.
- **Proposals through a gateway write tool:** one channel, but an agent's text would reach the server mid-session;
  a file taken by a deterministic step keeps the scan and the filing on the host.
- **Filing each proposal when its session ends:** splits one run's proposals across the inbox while the run goes on,
  and lets a replay file again.

## Amendment proposed (2026-12-18, #632)

Amendment proposed (2026-12-18, #632), pending the maintainer's decision: the gateway is a long-running service
(`fabrikant memory-gateway serve`) that offers exactly the four read tools (`memory_list`, `memory_get`,
`memory_search`, `memory_proposed_in_run`) over MCP streamable HTTP and forwards every call to the server's
`POST /api/memory-gateway` with its own credential and the calling session's run token. The engine mints the run
token and registers `session id -> run token` with the gateway (`POST /api/sessions`, authenticated with the
gateway credential); the sandbox presents only an opaque session id (`fbk_ses_...`, in the
`X-Fabrikant-Memory-Session` header or a bearer token) and never sees the run token or the gateway credential.
Tool results keep the server's result and add its trust label (`trusted` for approved memories, `unapproved` for
`memory_proposed_in_run`) and the session's nonce. The gateway keeps session registrations in memory only and
revokes them when the session ends; its configuration is environment-only (server URL, credential, listen
address) and the engine reaches it at `FABRIKANT_MEMORY_GATEWAY_URL`.

*(Note 2026-12-25: "exactly the four read tools" describes the memory part. Fetch is added as the second tool provider of
the same gateway, decision 9 and ADR 0060.)*
