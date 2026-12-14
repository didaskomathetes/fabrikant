# ADR 0079: Project memory — approved facts and decisions that runs recall

**Status:** Accepted (2026-12-06; proposed 2026-12-04; amended 2026-12-08: the identifiers of decision 1, stage 1;
amended 2026-12-10: SQL-only run store (#420)); amendment proposed 2026-12-08, revised 2026-12-10, **not accepted**:
deleting memories — mode 1 `seal` (pseudonymisation) first, mode 2 complete erasure later and opt-in (#428) (see the
end of "Decision")
**Relates to:** ADR 0078 (decision requests; the proposed amendment makes one exception to its immutable subject),
ADR 0034 (run store), ADR 0061/0065 (replay, golden evals), ADR 0064 (MCP server), ADR 0028 (agent state)

## Context

Agents start every run from the repository and the issue. Knowledge that is not (yet) in either is lost between
runs: ad-hoc decisions ("we aim for milestone release X and do architecture change Y anyway — take it into
account when building the API"), sprint goals, conventions a reviewer had to repeat, gotchas a run found out the
hard way. Humans hold this in their heads or in chat; the next run repeats the mistake.

`agent_state` (ADR 0028) is not this: it is key-value bookkeeping ("already processed") for loops, not text a
model reads. Repository docs (AGENTS.md, ADRs) are the right home for stable knowledge, but they need a PR and
fit badly for short-lived goals.

Memory is also an attack surface: text that is injected into every matching prompt as trusted context makes a
prompt injection permanent if it can be written without review.

## Overview

```mermaid
flowchart LR
    W1["agent / MCP / chat"] -- "memory_change request (ADR 0078)" --> H{"human review<br/>(diff)"}
    H -- "approve" --> M[("memories<br/>(run-store DB)")]
    M --> F["scope filter<br/>(deterministic)"]
    F --> K["full-text rank"]
    F --> V["vector rank<br/>(optional)"]
    K --> RRF["fusion + token budget"]
    V --> RRF
    RRF --> I["inject at run start<br/>(project memory block)"]
    RRF --> Q["recall(query)<br/>(MCP / chat tool)"]
    I --> REF["run_memory_refs<br/>(id + version per run)"]
```

## Decision

1. **Memories live in the run-store database** (SQLite and PostgreSQL, ADR 0034), table `memories`: `id`,
   `project` (or global), `kind` (`decision`, `goal`, `convention`, `fact`, `gotcha`, extensible), `title`,
   `body` (text), `scopes` (see 2), `tags`, `status` (`active | superseded | expired`), `valid_until`,
   `supersedes_id`, `version`, `content_hash`, `created_by`, `approved_by`, `request_id`, `source_run_id`,
   timestamps. **Every version is its own immutable row:** a change inserts a new row with `version + 1` and
   `supersedes_id` pointing to the previous one, which becomes `superseded`; nothing is edited in place. The
   system never deletes entries, it only expires or supersedes them, so audit and replay keep working. An admin
   can **hard-delete** an entry (e.g. it holds personal data that must go): all its versions go, and
   `run_memory_refs` keep id, version and content hash, so a replay reports the entry as deleted.

   *Amended 2026-12-08 (stage 1, #380): the identifiers.* Each version row has its own `id` (`mv_…`), which
   `supersedes_id` names; the memory across its versions is `memory_id` (`mem_…`), and that is the "id" a run
   reference, the API and the UI use. An expiry also records `expired_at`, `expired_by` and the request
   (`expire_request_id`); scopes and tags are child rows of a version. Nothing of the decision changes.
   *Stage 1 builds no hard delete:* `expire` is the only way out of use; deleting is designed again in an amendment
   of its own.

2. **Scopes are configurable.** A scope is a named type built from a fixed, extensible set of match rules in the
   code (`project`, `loop`, `paths` (globs against the issue's or diff's files), `label`, `issue_parent` (epic),
   `milestone`) plus expiry rules (`expires_on: issue_closed | milestone_closed`, `expires_after: 14d`).
   `issue_parent` and `milestone` read the issue host through its port (ADR 0076): GitHub sub-issues and
   milestones, GitLab epics (where the tier has them) and milestones; a host without the concept reports the
   scope as unsupported at validation instead of silently never matching.
   fabrikant ships defaults; the global configuration or a project's spec adds or overrides scope types:

   ```yaml
   memory:
     scopes:
       project:   {}
       loop:      {match: loop}
       paths:     {match: paths}
       epic:      {match: issue_parent, expires_on: issue_closed}
       milestone: {match: milestone, expires_on: milestone_closed}
       sprint:    {expires_after: 14d}
   ```

   A memory carries one or more scope bindings (e.g. `epic: #123` and `paths: src/eval/**`). Configuration
   cannot add match logic, only combine the rules, so selection stays deterministic and testable. An expiry
   event sets the memory to `expired`.

3. **Writing goes through decision requests only** (ADR 0078, kind `memory_change`): agents, MCP sessions and the chat (on a
   human's request) propose; a human approves after seeing the diff. The review shows similar existing entries
   (same scope, full-text match), so a near-duplicate becomes an update instead of a second entry, and the
   The ADR 0078 limits (decision 7) keep agents from flooding the review. Which sources may propose, and whether a
   human may write directly, is part of the ADR 0078 policy (decision 7, server configuration), so RBAC can tighten it later. Proposals are
   secret-scanned; a memory never contains credentials.

4. **Recall is hybrid, deterministic first:**
   1. hard filter: project, `active`, not expired, scope bindings matching the run (loop, labels, parent issue,
      milestone, paths of the issue or diff);
   2. full-text rank (SQLite FTS5, PostgreSQL `tsvector`);
   3. vector rank, **optional**: an embedding table (`memory_id`, `model`, `dim`, vector) is part of the schema
      from the start, pgvector on PostgreSQL, a brute-force cosine fallback on SQLite (enough for a few thousand
      entries). Embeddings come from an `Embedder` interface, the same pattern as the injection detector
      (ADR 0060, stage C): a small local text-embedding model runs **in the server process**, shipped as an
      optional extra (`fabrikant[memory-embeddings]`, CPU, pinned model revision and a configurable model
      cache, no network call per query); a remote provider via a named connection can be added behind the same
      interface. Without the extra, recall uses full text only; a configured but missing extra fails loudly at
      start. A changed model re-embeds without touching the memories. With the Kubernetes runtime (ADR 0075) the
      model is loaded only by the long-running server, where memory vectors are computed when a request is
      applied. Run orchestrator jobs recall with full text and do not call the server (ADR 0075 removes
      orchestrator-to-server calls); vector recall for them needs the model in the job or an embedding
      connection and is decided when needed;
   4. reciprocal rank fusion, then a token budget.

   v1 ships 1, 2 and 4, plus 3 when the extra is installed. Ranking is deterministic per backend (FTS5 and
   `tsvector` score differently); replay does not depend on it, because a run pins the entries it got (6).

5. **Both push and pull.** At run start the engine injects the recalled memories into agent prompts as a marked
   block ("Project memory, approved by …"), separate from untrusted issue text. **Precedence:** the repository's
   own guidance (AGENTS.md/CLAUDE.md, ADRs) and the spec win over memory; the block says so, and a memory that
   contradicts them is a candidate for promotion (8), not an override. **The block is never read back from
   anything a step can write.** The carry directory is two-way (a sandbox's changes come back through it), so
   memory is not taken from it: the engine rebuilds the block from the database on every use, verifies each
   entry's hash against the pinned `run_memory_refs` hash (6), and delivers it to the sandbox through a
   read-only, one-way input channel (like the step's other inputs, ADR 0054/0075). A mismatch or a missing entry
   fails the step closed; the block is never injected partly. During a run or a chat, `recall(query)`
   is offered as an MCP and chat tool. A runtime query *from inside the sandbox* needs a host channel through
   the egress proxy and is decided separately.

6. **Runs record what they were given:** `run_memory_refs` stores memory id, version and content hash per run. Replay
   (ADR 0061) and golden evals (ADR 0065) pin that set, so a replay sees the same memory, and "why did the agent
   build it this way" stays answerable.

7. **Visibility:** every memory is readable by every signed-in user (ADR 0030 has no per-project access yet).
   Restricting reading by role or project is a later RBAC decision; it needs no schema change, because every
   memory carries its project and scopes.

8. **Promotion to the repository.** Memory is for knowledge that does not belong in the repo yet. A memory that
   has stayed stable can be promoted: fabrikant proposes a PR that moves it into AGENTS.md or an ADR, and the
   memory is superseded once that PR is merged.

## Amendment (proposed 2026-12-08, revised 2026-12-10): deleting memories — seal first, erasure later

*Proposed, not accepted. Decisions 1 to 8 above, with the stage-1 amendment of decision 1, stay in force until a
maintainer accepts this section. If it is accepted, it replaces the hard delete of decision 1 ("all its versions
go"); nothing else above changes. Part of #380.*

### Context

Decision 1 lets an admin hard-delete a memory that holds personal data. That hard delete was **never built**:
stage 1 (#382) ships `expire` as the only way out of use and leaves deleting to this amendment, so the amendment
replaces a design, not code. The design had two problems:

- **The audit goes with it.** Once the rows are gone nobody can check later what was deleted, why, and whether
  the deletion was right. A memory is an approved decision that steered runs, so a wrongful deletion is a loss
  in its own right.
- **It is incomplete.** The text also sits in the `memory_change` requests that proposed and changed the memory
  (ADR 0078: their subjects are immutable, and they hold the entry "old and new" and the reason), in their
  scope and tag rows, and (from stage 2 on) in the full-text index and the embedding table. The unsalted
  `content_hash` (sha256 over project and content) lets anyone who holds a hash confirm a guess of the text,
  e.g. "the memory said that X's address is Y".

This amendment keeps the audit skeleton and makes only the text unreadable. Deletion has **two modes**:

- **Mode 1, `seal`** (built first, the default): the text is encrypted under a per-memory key that is wrapped to
  a key pair of the deployment. Holders of the private key (admins) can reveal it again, as an audited action.
- **Mode 2, `erase`** (**later and opt-in**, #428): complete erasure. The keys are thrown away (the wrapped DEK is
  deleted, see C) and the remaining copies in fabrikant's database are removed, so nobody can read the text
  again.

**`seal` is pseudonymisation, not erasure.** The operator (the controller) can decrypt a sealed text by design,
so under the GDPR it is still personal data: sealing restricts its processing (Art. 18) and pseudonymises it
(Art. 4(5)), but it does **not by itself satisfy an erasure request (Art. 17)**. Until mode 2 ships, an operator
who must erase does it by hand in the database (M). Copies at LLM providers are outside fabrikant in either mode
(J); they do not lower the obligation for fabrikant's own stores.

**Why mode 2 comes later.** Seal answers the more common need (a memory must stop being shown, reversibly, with
an audit trail) and builds everything erase needs: the envelope, the keyed hashes, the "no text" read paths. Erase
then adds the irreversible part and the cleanup of the remaining copies (I). `seal` must respect the requirements
listed under I so that erase can be added without migrating sealed data.

### Decision

**A. What deletion keeps and what it makes unreadable.** Deletion acts on a memory (`memory_id`), never on one
version: every version is deleted together.

| Kept in plaintext (the audit skeleton) | Made unreadable (the text) |
|---|---|
| `id`, `memory_id`, `version`, `supersedes_id`, `project`, `kind`, `status`, timestamps | `title`, `body` |
| `created_by`, `approved_by`, `request_id`, `source_run_id`, `expired_*` | scope **values** (the scope names stay) |
| the deletion record (`memory_deletions`): mode, who, when, the `memory_delete` request — its mandatory `reason` is sealed with the text (E) | the tags (`memory_tags` rows, see below), `valid_until` |
| every `memory_change` request: id, op, status, requester, decider, times, `base_version`, the structure of the subject, `response` | the same fields inside those subjects (`base`, `new`), the subject's `reason`, and the request's `context`, `note` and `result` columns |
| `content_hash` values (keyed, see D) | — (`run_memory_refs` keep id, version and hash unchanged) |

The `decision_requests` columns of a `memory_change` request, one by one (`runschema.py`): `subject` holds the
text (sealed field by field, E); `context` is the creator's free-form display context (ADR 0078 decision 1) and
can repeat it, so it is sealed whole; `note` is the human's decision note, sealed; `result` is fabrikant's own
message (it names ids only, but a failure stores an exception's text), sealed; `response` is `approve` or
`reject` for this kind and stays.

The tags cannot be emptied in place: `memory_tags` has the primary key `(memory_version_id, tag)`, so two tags of
one version emptied to `""` would collide. Their rows are **deleted** and the tags are sealed with the version's
other fields. Scope values are emptied in place (primary key `(memory_version_id, position)`); the scope names
stay. The full-text index rows and the embedding rows of the memory are **deleted**, not sealed: they are derived
data and can be rebuilt from an unsealed text. The deletion state lives in a per-memory record, a
`memory_deletions` table keyed by `memory_id` (`mode` — `sealed`, later also `erased` — `deleted_at`,
`deleted_by`, `delete_request_id`): `memories` is one row per version, so columns on the version rows would
let a later version inserted without them resurrect the memory under the same `memory_id`. Every write path
checks that record: inserting a version of, or updating/expiring, a memory with a deletion record is refused.
The versions' `status` stays as it was, and every read path (recall, injection, the API's text fields, MCP,
chat) treats a memory with a deletion record as having no text. The list and
the memory page show the skeleton with "sealed on … by …, reason: …". The text columns hold the empty string
(the schema's non-empty checks admit it only when a deletion record exists). Plaintext padding: each sealed
field set is encrypted as an 8-byte big-endian length prefix followed by the field-set bytes, the payload then
padded with random bytes to a multiple of 256 bytes, so the ciphertext does not reveal the exact length and
unsealing removes the padding by the stored length (C).

**B. Who deletes: a `memory_delete` decision request, applied directly by a human admin.**
- Deleting is a new ADR 0078 kind, `memory_delete`, internal effect (decision 13: the effect commits with the
  status change, in one transaction). Subject: `{memory_id, mode: seal, reason}`; later also `mode: erase` (I).
  The `memory_id` may also name a memory that was never created (a rejected, withdrawn or stale `create`, E).
- Only a **human principal with the `admin` role** creates one (UI, CLI). Agents, MCP sessions, the chat copilot
  and `FABRIKANT_TOKEN` (a machine principal, ADR 0078 decision 5) can neither propose nor decide a deletion. With
  auth `none` the CLI acts as the local admin (the convention of #341).
- **Applied directly by default** (`direct`, ADR 0078 decision 7): the admin who creates it applies it in the
  same action; the request is stored as `applied` and is the audit record. A deletion reduces exposure, and in
  `seal` mode a wrong one can be reviewed through an unseal, so it does not wait for a second person. The server
  policy is per mode (`memory_delete.direct`, H: `seal` direct by default, `erase` never direct by default);
  a mode set to not-direct is an ordinary pending request that a second admin approves.
- **The reason is mandatory.** It is readable while the request is pending (the approver must read it), and
  sealing the deletion seals the `reason` of the `memory_delete` and `memory_unseal` requests with the text
  (E), because a human-typed reason may name the very personal data the deletion is about. Until application,
  the UI says the reason must not repeat the personal data, the secret check refuses secret-shaped values, and
  a personal-data check, if adopted (see L), warns.
- Why a request and not a bare admin endpoint: one audit trail and one inbox history for everything a human
  decides (ADR 0078 decision 1), and the second-admin option comes for free.

**C. Crypto: HPKE to the deployment key, around a per-memory data key.**
- **Two layers (envelope).** Every memory gets a random 256-bit **data key** (DEK) when its `memory_id` is
  assigned, i.e. when its `create` request is created, not when its first version is written:
  `memory_change.build_subject` (`src/fabrikant/decisions/memory_change.py`) assigns the `memory_id` and computes
  `new.content_hash` at request creation, and the keyed hash (D) needs the DEK then. Order: the create path
  generates the DEK and passes it into `build_subject` (which stays pure — it only derives the keyed hash from
  the DEK it is given), and the key row is inserted inside the request's transaction
  (`DecisionStore.create`'s `write_tx`), so a request is never stored without its key row. A `create` that never becomes a memory (rejected, withdrawn, stale) keeps its key row
  without a `memories` row; that is intended, because its subject holds text that a deletion must still be able
  to seal (E). Sealing encrypts every text field set of the memory with AES-256-GCM under the DEK (a fresh 96-bit
  nonce per field set; the associated data binds `"fabrikant/memory-seal/v1"`, the `memory_id` and the location,
  e.g. `version:mv_…` or `request:dr_…:new`, so a ciphertext cannot be moved to another row). The DEK is then
  **wrapped** with HPKE (RFC 9180) to the deployment public key: suite `DHKEM(X25519, HKDF-SHA256)`,
  `HKDF-SHA256`, `AES-256-GCM`, `info` = `"fabrikant/memory-seal/v1"` ‖ `memory_id` ‖ key id. Raw RSA or raw
  X25519 on the text is never used.
- **Library: `cryptography` (pyca), already a core dependency** (`cryptography>=50.0.2`, used by the Fernet
  connection secrets of ADR 0052). Its `hazmat.primitives.hpke` (since 47.0.0) implements RFC 9180 single-shot
  HPKE; `AESGCM` covers the inner layer. No new dependency. Alternatives weighed: PyNaCl (libsodium
  `crypto_box_seal`; sound, but a second native crypto dependency for one feature), `pyrage` (the `age` format,
  interoperable with the `age` CLI; a Rust extension maintained by one person, and the format would decide our
  key formats). pyca/cryptography is maintained by the Python Cryptographic Authority, ships binary wheels and
  has a long public advisory record with fast fixes; it is the library the project already trusts with secrets.
- **Formats.** Keys: the private key as PKCS#8 PEM (passphrase-encrypted on export, `BestAvailableEncryption`),
  the public key as SubjectPublicKeyInfo PEM; the **key id** is the hex sha256 of the raw 32-byte public key. A
  sealed field set is stored as `{v: 1, alg: "A256GCM", nonce, ct}`; a wrapped DEK as `{v: 1, suite:
  "X25519-HKDF-SHA256/HKDF-SHA256/AES-256-GCM", key_id, enc_ct}`. The suite is stored per wrap, so a later suite
  (e.g. the post-quantum hybrid `MLKEM768_X25519` that `cryptography` also offers) needs a new key, not a migration.
- **Storage.** A table `memory_keys` (`memory_id`, `dek` while the memory is live, `wrapped_dek` and `key_id`
  once sealed) and a table `memory_sealed_texts` (`memory_id`, `location`, the sealed field set). The text
  columns and the subject fields are replaced in place (A, E). The DEK of a live memory sits in plaintext next to
  plaintext text, which adds nothing an attacker would not already have; sealing replaces `dek` with
  `wrapped_dek` in the same transaction.
- **Database remnants.** SQLite keeps deleted content in free pages. `secure_delete` is a per-connection pragma,
  and the plaintext pages of a memory are freed earlier by other connections too (a superseding version, from
  stage 2 the FTS updates), so the run store sets `PRAGMA secure_delete = ON` on **every** connection (in its
  `connect` hook next to `journal_mode=WAL`, `runstore_sql.py`). After a deletion it runs `PRAGMA
  wal_checkpoint(TRUNCATE)`, not a passive checkpoint, so older WAL frames with the plaintext pages do not stay in
  the `-wal` file; truncating does not zero the disk blocks (K). If the checkpoint fails (a busy database), the
deletion stays applied, the failure is logged and shown on the deletion's result exactly as in the PostgreSQL
case below, and the checkpoint is retried at the next deletion or server start. PostgreSQL keeps old row versions until `VACUUM`
  and in WAL archives and replicas. `VACUUM` cannot run inside a transaction, so it is a **separate step after the
  deletion's commit** on the touched tables; it releases the dead rows (their bytes may stay on disk until
  overwritten). If it fails, the deletion stays committed, the failure is logged and shown on the deletion's
  result, and the next deletion or an operator's `VACUUM` catches up. The operator documentation treats WAL
  archives and replicas as backups (J).

**D. Hashes: keyed per memory, unconfirmable once sealed.**
- `content_hash` becomes `h1:` + HMAC-SHA256 with a **hash key derived from the DEK** (`HKDF-SHA256(DEK, info =
  "fabrikant/memory-hash/v1")`) over the existing canonical JSON, unchanged (project, kind, title, body, scopes, tags, valid_until; NFC-normalised text, sorted tags). Every
  place that stores a hash keeps its value: the version rows, the subjects (`base_hash`, `new.content_hash`) and
  `run_memory_refs`.
- While a memory is live the server can compute and check the hash as before. Once it is **sealed**, the hash
  key is reachable only through the private key: a stored hash no longer confirms a guess. Once it is
  **erased** (later), the hash key is gone for good and the hash is meaningless; nothing has to be rewritten.
  This also covers the hashes agents already hold: `get_memory` (MCP, chat) hands out `content_hash` as the
  `base_hash` of an update, so a run's transcript keeps it; keyed, it no longer confirms a guess once the memory
  is sealed.
- **Migration from stage 1.** Stage 1 (#382) stores plain sha256 hashes; stage 3 has not written any
  `run_memory_refs` yet. The seal implementation adds the DEKs and recomputes every stored version hash in one
  migration, before stage 3 ships. A pending `memory_change` request created before the migration carries a
  legacy `base_hash`; its stale check accepts either form while the memory is live (both can be computed from
  the plaintext). Decided requests keep their legacy hash until the memory is sealed; sealing treats a legacy
  (unkeyed) hash in a subject as text and seals it with the other fields.
- **Stage 3 (injection, refs, replay).** Injection rebuilds the block from the database and checks each entry's
  HMAC against the pinned hash (decision 5). A sealed memory has no text: an entry pinned for a run and sealed
  before the step starts fails the step closed, as a missing entry does today; the next attempt recalls without
  it. `run_memory_refs` keep id, version and hash. A replay (ADR 0061) of a run that used a sealed memory runs
  without the entry and its report names it "deleted (sealed on …)", marking the replay as not faithful; a
  golden eval (ADR 0065) pinning a sealed memory fails with "pinned memory deleted" and needs a new baseline. An
  unseal does not make the memory available to runs again (F).

**E. The exception to ADR 0078's immutable subject, and pending requests.**
- **The one exception:** an applied `memory_delete` may replace, in the subjects of `memory_change` requests of
  that memory, exactly the text fields listed in A (and a legacy unkeyed hash, D) with a reference
  `{"sealed": "<location>"}` into `memory_sealed_texts`, and replace the request's `context`, `note` and
  `result` the same way (A). Keys, structure, op, ids, versions, keyed hashes, status, `response` and every other
  field stay byte for byte. The request records `redacted_at`, `redacted_by` and `redaction_request_id`. A kind
  declares the fields it allows to be sealed (`sealable_fields`); only `memory_change` declares any. The same
  sealing covers the `reason` fields of the memory's `memory_delete` and `memory_unseal` requests (B, F): a
  reason may name the personal data the deletion is about, so it does not stay plaintext through an erase.
  Every other
  subject of every kind stays immutable without exception. This changes ADR 0078 decision 1 ("a request never
  changes after creation"), so ADR 0078 points to it from there, in its status line and in its index entry.
- **Pending requests become `stale` first.** In the deletion's transaction, every `pending` `memory_change`
  request of the memory is set `stale` with the reason "memory deleted" (the compare-and-set of the ADR 0078
  amendment of 2026-12-08, so an approval racing the deletion either wins before the lock or is refused), and is
  then sealed like the decided ones. `memory_change` is non-blocking, so no run waits on them. Stage 1 already
  makes pending requests of a vanished memory stale (#382); the reason changes, the rule does not.
- **A request that never became a memory** (a pending, rejected, withdrawn or stale `create`) still has a
  `memory_id`: `build_subject` assigns it when the request is created and stores it in the subject, and the DEK
  exists from then on (C). An admin seals it with an ordinary `memory_delete` on that `memory_id`; no separate
  `request_id` target is needed. A pending one becomes `stale` first, as above. (A proposal that fails
  validation is refused before anything is stored, so it leaves no request to seal.)

**F. Unseal: a `memory_unseal` request with four eyes.**
- An admin asks to read a sealed memory with a `memory_unseal` request (subject `{memory_id, reason}`);
  **a second human admin approves** (self-approval refused for this kind regardless of the server's
  `self_approval`). A deployment with a single admin may allow `memory_unseal: {four_eyes: false}`; the server
  warns about it at start, like `self_approval: false` with one operator.
- **The effect reveals, it does not restore.** The plaintext is shown once to the requesting admin (UI or CLI)
  and never handed to any agent, MCP session or the chat. The approval is valid for one reveal within the
  configured validity (`FABRIKANT_MEMORY_UNSEAL_VALIDITY`, H; default 24 hours); each reveal is recorded in a
  `memory_reveals` table (`request_id`, `revealed_at`, `revealed_by`) — `decision_requests` has no reveal
  columns, and one reveal per request is enforced against that table. Bringing the content back means a new `memory_change` `create`,
  reviewed like any other.
- **Scope of a reveal: the whole memory.** One DEK covers every location of a memory (every version and every
  request subject, C), so an unseal reveals all of them and lets the holder derive the hash key (D); a request
  cannot be narrowed to single locations. The approver approves exactly that, and the UI says so.
- **What "not stored, cached or logged" means.** On the server path fabrikant enforces it: the reveal endpoint
  answers with `Cache-Control: no-store`, request and response bodies of that endpoint are never logged, and the
  plaintext is not written to the database, a file or a run. On the CLI path the requester receives the wrapped
  DEK and decrypts locally; what happens on that machine (terminal scrollback, a copy) is outside the product's
  control, which the CLI states when it prints.
- **Where the private key is.** With the key **offline** (recommended), the server cannot decrypt: after
  approval the requester's CLI fetches the wrapped DEK and the sealed field sets of the memory
  (`GET /api/decision-requests/<id>/sealed`, `Cache-Control: no-store`, only for the approved requester, within
  the validity) and decrypts locally (`fabrikant memory unseal <request id> --key <file>`). With the key **on the
  server**
  (`FABRIKANT_MEMORY_SEAL_PRIVATE_KEY_FILE` set), the server decrypts after approval and shows the result.
- **Limit, stated plainly:** anyone who holds both a copy of the database and the private key can decrypt without
  any request. The audit covers the product's path; key custody (G) covers the rest.

**G. Key lifecycle.**
- **Generation, local.** `fabrikant init` generates the X25519 key pair. A local server (SQLite run store in
  its persistent `state/` directory) with no registered seal key does the same on first start.
- **Generation, Kubernetes: never in the cluster.** The private key should never be in the cluster, `state/`
  may be ephemeral there (a generated private key would be lost silently and turn every later seal into an
  erase), and several server replicas would race to generate two keys. So a server whose run store is not a
  local SQLite file (PostgreSQL, and every Kubernetes deployment) **never generates** a key. The operator runs
  `fabrikant memory-key init` offline, keeps the private key (G, "Backups"), and provisions only the public key
  (a Secret or ConfigMap mounted at `FABRIKANT_MEMORY_SEAL_PUBLIC_KEY_FILE`). Without it the server starts, and
  deletions fail with an error that names the missing key.
- **Registration.** The key id is registered in the database (table `memory_seal_keys`: `key_id` primary key,
  `public_key`, `created_at`, `retired_at`), with a partial unique index that admits **one active key**
  (`retired_at` null). Replicas that start with the same provisioned key insert the same `key_id` and the
  duplicates are ignored; a different key while one is active is refused, and only `memory-key rotate` retires
  the old one. A server that has registered keys but finds no public key file does **not** generate a new one
  silently: deletions fail with an error that names the missing file, and the start logs a warning.
- **Storage.** Public key: `state/memory-seal.pub` locally, or the configured path (on Kubernetes the mounted
  Secret or ConfigMap). The server encrypts only to a public key whose id matches a registered, non-retired key, so a
  swapped file is refused rather than used. Private key: written once to `state/memory-seal.key`, mode 0600,
  outside the database. **Recommended: export it to the admins and remove it from the server**
  (`fabrikant memory-key export --out <file>` writes it passphrase-encrypted and offers to delete the server
  copy). While it stays on the server, every start logs a warning. It never goes into the database, an
  environment file read by agents (ADR 0050), a run, a sandbox or a log. On Kubernetes it should never be in the
  cluster.
- **Backups.** The private key is backed up **separately** from database backups (a password manager, an
  offline medium or an HSM held by at least two admins), never in the same backup as the database.
- **Loss.** A lost private key makes every text sealed to it permanently unreadable: in effect an erase, with
  the audit skeleton intact. The server keeps working; new seals need a new key pair (rotation).
- **Rotation.** `fabrikant memory-key rotate` generates a new pair, registers it and marks the old one retired;
  new seals use the new key. Old seals stay readable with the old private key. **Re-wrapping** (unwrap each DEK
  with the old private key, wrap it to the new public key; the text ciphertexts are untouched) is a CLI operation
  run where the old private key is (`fabrikant memory-key rewrap --old-key <file>`), in batches, each batch one
  transaction. If the old key is offline and is not brought back, re-wrapping is impossible; the old key then has
  to be kept as long as its seals should stay readable. A compromised private key: rotate and re-wrap at once;
  database backups taken before the re-wrap stay readable with the compromised key.
- **KMS later.** Wrapping and unwrapping sit behind a `KeyWrapper` interface (local HPKE now); AWS KMS, Vault
  Transit or a cloud HSM can be added as another implementation without changing the sealed formats, because
  only the DEK wrap changes.

**H. Configuration.**

| Key | Default | Meaning |
|---|---|---|
| `FABRIKANT_MEMORY_DELETION` | `seal` | The default mode of a `memory_delete`. Only `seal` in the first implementation; `erase` is reserved and fails the start with "not implemented" until mode 2 (#428) |
| `FABRIKANT_MEMORY_SEAL_PUBLIC_KEY_FILE` | `state/memory-seal.pub` | The deployment public key (PEM) |
| `FABRIKANT_MEMORY_SEAL_PRIVATE_KEY_FILE` | unset | Set only to let the server unseal itself; unset = offline key, unseal by CLI with `--key` |
| server policy `memory_delete: {direct: {seal: true, erase: false}}` | see key | per mode: `false` makes that mode an ordinary pending request a second admin approves (B, I) |
| `FABRIKANT_MEMORY_UNSEAL_VALIDITY` | `24h` | how long an approved `memory_unseal` stays valid for its one reveal (F) |
| server policy `memory: {personal_data: warn}` | `warn` | personal-data check on `memory_change` proposals and `memory_delete` reasons: `warn` \| `refuse` \| `off` (L) |
| server policy `memory_unseal: {four_eyes: true}` | `true` | `false` (single-admin deployments only): the requester may approve; warned at start |

The policy keys live in the server configuration with the other ADR 0078 decision 7 limits, never in a spec.

**I. Mode 2: complete erasure (later, opt-in, #428; not part of the first implementation).**
- **Concept: throw away the keys, then the copies.** Erase deletes the memory's key: the `wrapped_dek` of a
  sealed memory (erase after seal, no private key needed) or the `dek` of a live one (which is sealed under it in
  the same transaction first). Without the DEK the sealed texts and the keyed hashes are meaningless. It then
  removes the remaining copies in the run-store database: the `memory_sealed_texts` rows, the `memory_tags` rows
  and scope values of every version, the `context`, `note` and `result` columns of the memory's
  `decision_requests` — `response` (`approve`/`reject`) stays: it holds no text and is part of the audit
  skeleton (A) — and, as far as the operator confirms, the copies in the proposing run and the request's run
  (J). On SQLite it runs `PRAGMA wal_checkpoint(TRUNCATE)` (with `secure_delete` on, C); on PostgreSQL `VACUUM`
  of the touched tables as a separate step after the commit (C).
- **Opt-in.** A deployment enables erase explicitly; `FABRIKANT_MEMORY_DELETION=erase` makes it the default
  mode. Erase is irreversible, so it needs a second admin by default (`memory_delete.direct.erase: false`, H),
  configurable per mode. The remaining configuration keys are settled in #428.
- **What `seal` must already respect, so erase needs no migration:**
  1. The envelope of C: the text is never encrypted directly to the deployment key, only under a per-memory DEK,
     and the wrapped DEK lives only in `memory_keys` (never copied into another table, a log or an export).
  2. The hash key is derived from the DEK (D), so destroying the DEK also destroys hash verifiability.
  3. The sealed formats are versioned and identical for both modes; `memory_deletions.mode` admits `erased`; the
     `memory_delete` subject has `mode` from the start (`seal` the only accepted value in v1).
  4. Every read path already handles "no text" (A); an erased memory differs from a sealed one only by the
     missing key and copies.
  5. Unseal checks for a wrap and reports "erased, cannot be unsealed" when there is none.
- Erase does not reach copies outside the live database (G, J): a backup taken while the memory was sealed still
  holds the wrapped DEK, and one taken before still holds the plaintext. Backup retention bounds that.
- **Provider-side copies** stay outside fabrikant (J); the operator documentation names examples to check, not
  guarantees.

**J. Out of scope, and what operators must do.** Deletion acts on the run-store database only. It does not reach:
- **Run logs and agent transcripts.** Already in stage 1 the **proposing** run holds the text: memories are
  proposed through the MCP tool `propose_memory` and the chat copilot, so the transcript, the events
  (`run_events.data`) and the artifacts of the `source_run_id` run and of the request's `run_id` can contain
  it. From stage 3 on, every run that received the memory has the injected
  block too. The deletion's result lists all of them: the source run, the request's run, and the runs in
  `run_memory_refs`, so the operator can delete or prune those runs' logs; run-log retention should be set
  accordingly.
- **MCP session logs and chat transcripts**, where a memory was proposed or read through `propose_memory`,
  `get_memory`, `list_memories` or `recall`: retention and manual deletion by the operator.
- **External backups** of the database, WAL archives and replicas (PostgreSQL), and file-system snapshots: the
  operator sets a retention period that fits the erasure obligations and documents it.
- **LLM providers**, who received the text in prompts: their data processing agreement and retention settings.
  What a provider keeps depends on the provider, the product and the contract, and changes over time; options
  such as a provider's zero-data-retention agreement or a cloud service's statement that it does not store
  prompts are examples the operator must check against their own agreement, not something fabrikant can assume.

**K. Threat model (summary for `docs/threat-model.md`, updated with the implementation).**
- New assets: sealed memory texts and the seal private key.
- New controls: deletion only by a human admin (never an agent or `FABRIKANT_TOKEN`); text sealed with HPKE to a
  deployment key whose private half is recommended offline; unseal only through a four-eyes request, revealed
  once, never to agents; keyed per-memory hashes close the confirmation attack on stored hashes, references and
  subjects; derived index and embedding rows are deleted.
- Residual risks: `seal` is pseudonymisation, not erasure (until mode 2, erasure is the manual procedure of M);
  a deletion/unseal reason is plaintext while its request is pending (the approver must read it) and is sealed
  at application (B, E) — pending requests of a sealed memory are an operator-visible remainder until then;
  a holder of the database and the private key decrypts without audit; text in run logs, transcripts, backups,
  WAL archives and at LLM providers stays until their own retention; `wal_checkpoint(TRUNCATE)` and `VACUUM` free
  the space but do not zero the disk blocks; ciphertext length is padded but not hidden; a compromised server key
  reveals every text sealed to it, including in older backups; with auth `none` the local admin is a convention
  (#341).

**L. Prevention before deletion (proposed).** The cheapest deletion is the one never needed. Beside the secret
check, `memory_change` proposals are checked for obvious personal data (e-mail addresses, phone numbers, IBANs,
and similar patterns). Default `warn`: the review shows a marked warning next to the field and the reviewer
decides. The server policy can switch to `refuse` (the request is refused like a secret) or `off`
(`memory: {personal_data: warn | refuse | off}`). The same check warns on a `memory_delete` reason (B). Pattern
checks miss names and free-text details, so this lowers the rate of deletions; it does not replace them.

**M. Complete erasure until mode 2 ships: by hand in the database.** An operator who must erase a memory
before #428 ships does it directly in the run-store database, for its `memory_id` (stop the server or hold the
write lock; take no backup in between):
1. Delete every `memories` row with that `memory_id` (the `memory_scopes` and `memory_tags` rows go with them,
   `ON DELETE CASCADE`; in a plain `sqlite3` shell only after `PRAGMA foreign_keys = ON`, so delete them
   explicitly there), and, once they exist, its `memory_keys`, `memory_deletions`, `memory_reveals`,
   `memory_sealed_texts`, full-text and embedding rows.
2. For every `decision_requests` row whose `subject` names the `memory_id` (kinds `memory_change`, and once they
   exist `memory_delete` and `memory_unseal`): delete the row, or overwrite `subject`, `context`, `note` and
   `result` with values that hold no text. `run_memory_refs` hold only id, version and hash; with keyed hashes
   (D) they may stay, with stage 1's plain sha256 hashes they are deleted too.
3. Prune the copies of J: the source run's and the request's run's transcript, `run_events`, `run_artifacts`,
   and chat transcripts.
4. SQLite: `PRAGMA secure_delete = ON` before the deletes, `PRAGMA wal_checkpoint(TRUNCATE)` after (or
   `VACUUM`). PostgreSQL: `VACUUM` the touched tables after the commit.
The step-by-step procedure goes into the operator documentation (`docs/memory.md`) with the seal implementation.
This is the manual form of what #428 automates.

### Consequences (of this amendment)

- A deleted memory keeps its audit trail; only its text goes, and in `seal` mode a wrongful deletion can still
  be reviewed by two admins.
- `seal` alone does not meet an erasure request; until mode 2 (#428) an operator erases by hand (M).
- One narrow, declared exception to ADR 0078's immutable subjects (decision 1 there points to it).
- Every memory carries a DEK and a keyed hash from now on; stage 1's plain hashes are migrated once, before
  stage 3 pins any.
- Operators get a key to look after; losing it turns every sealed text into an erased one.
- No new dependency.

### Alternatives considered (for this amendment)

- **Hard delete (decision 1 as written):** loses the audit, misses the copies in request subjects, and leaves
  confirmable hashes.
- **Plain tombstone redaction** (overwrite the text with nothing): simple and irreversible, i.e. what `erase`
  does without the crypto; but no review of a wrongful deletion is possible, and it leaves confirmable hashes;
  the reversible `seal` is the chosen default, erase follows as opt-in mode 2.
- **A symmetric deployment key** (Fernet, like the connection secrets of ADR 0052): the server can always
  decrypt, so any server compromise reveals every deleted text, and the key cannot leave the server without
  breaking sealing.
- **Per-memory envelope keys alone,** stored in plaintext: no better than not encrypting. Adopted as the inner
  layer, wrapped to the deployment key, because it is what makes erase-after-seal and rotation cheap.
- **A KMS (AWS KMS, Vault Transit) now:** good custody and its own audit, but a hard dependency on a service most
  homelab deployments do not run. Kept as a later `KeyWrapper` implementation.
- **RSA-OAEP plus AES-256-GCM:** equivalent in security, larger keys and ciphertexts, more parameters to get wrong;
  HPKE with X25519 is the standardised form of the same idea.

## Consequences

- Runs get project context that is neither in the repo nor in the issue, with a human decision on every entry and
  a record of which entries each run used.
- Time-bound goals expire with their epic, milestone or deadline instead of steering agents months later.
- Two more tables and a migration per run-store backend; FTS needs SQLite's FTS5 (standard in CPython builds) or
  PostgreSQL full-text search.
- Prompt size grows by the memory block; the token budget caps it.
- Memory can contradict the repository; precedence keeps the repo authoritative, and promotion moves lasting
  knowledge there instead of letting the two drift.
- Vector search is opt-in: the `memory-embeddings` extra adds a model download (once, cached) and CPU work in the
  server process at write time and per recall query; without it nothing changes.

## Alternatives considered

- **Memories as files in the repository** (a `MEMORY.md`): every write is a PR and every short-lived goal stays in
  history; no scoping, expiry or recall per run.
- **Free writes by agents with later cleanup:** fast, but a poisoned memory reaches every matching run before a
  human sees it.
- **Vector search only:** non-deterministic and hard to explain why an entry was or was not injected; scope
  filters and full text come first.
