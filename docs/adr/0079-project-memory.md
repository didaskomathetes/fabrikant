# ADR 0079: Project memory — approved facts and decisions that runs recall

**Status:** Accepted (2026-12-06; proposed 2026-12-04); amendment proposed 2026-12-08, not accepted: deleting
memories — seal now, erase later (see the end of "Decision")
**Relates to:** ADR 0078 (decision requests), ADR 0034 (run store), ADR 0061/0065 (replay, golden evals),
ADR 0064 (MCP server), ADR 0028 (agent state)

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

1. **Memories live in the run-store database** (SQLite and PostgreSQL, ADR 0034; the JSON store does not
   support memory), table `memories`: `id`,
   `project` (or global), `kind` (`decision`, `goal`, `convention`, `fact`, `gotcha`, extensible), `title`,
   `body` (text), `scopes` (see 2), `tags`, `status` (`active | superseded | expired`), `valid_until`,
   `supersedes_id`, `version`, `content_hash`, `created_by`, `approved_by`, `request_id`, `source_run_id`,
   timestamps. **Every version is its own immutable row:** a change inserts a new row with `version + 1` and
   `supersedes_id` pointing to the previous one, which becomes `superseded`; nothing is edited in place. The
   system never deletes entries, it only expires or supersedes them, so audit and replay keep working. An admin
   can **hard-delete** an entry (e.g. it holds personal data that must go): all its versions go, and
   `run_memory_refs` keep id, version and content hash, so a replay reports the entry as deleted.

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

## Amendment (proposed) 2026-12-08: deleting memories — seal and erase

*Proposed, not accepted. Decisions 1 to 8 above stay in force until a maintainer accepts this section. If it is
accepted, it replaces the hard delete of decision 1 ("all its versions go"); nothing else above changes. Part of
#380.*

### Context

Decision 1 lets an admin hard-delete a memory that holds personal data. Hard delete has two problems:

- **The audit goes with it.** Once the rows are gone nobody can check later what was deleted, why, and whether
  the deletion was right. A memory is an approved decision that steered runs, so a wrongful deletion is a loss
  in its own right.
- **It is incomplete.** The text also sits in the `memory_change` requests that proposed and changed the memory
  (ADR 0078: their subjects are immutable, and they hold the entry "old and new" and the reason), in their
  scope and tag rows, and (from stage 2 on) in the full-text index and the embedding table. The unsalted
  `content_hash` (sha256 over project and content) lets anyone who holds a hash confirm a guess of the text,
  e.g. "the memory said that X's address is Y".

This amendment keeps the audit skeleton and makes only the text unreadable, in one of two ways:

- **`seal`** (built next, the default): the text is encrypted to a key pair of the deployment. Only holders of
  the private key (admins) can read it again, as an audited action.
- **`erase`** (planned, **later, not part of the first implementation**): the text is encrypted with a key that
  is destroyed at once, so nobody can read it again.

**Why `erase` waits.** Memory text reaches external LLM providers inside prompts (decision 5), and fabrikant
cannot erase it there. That part is covered by the provider's data processing agreement and retention (e.g.
Amazon Bedrock does not store prompts; the Anthropic API offers zero-data-retention agreements), not by
fabrikant. Erasure obligations still cover fabrikant's own stores (database, logs, backups), so `erase` stays a
planned option, at low priority. `seal` must respect the requirements listed under "Erase (later)" so that
`erase` can be added without migrating sealed data.

### Decision

**A. What deletion keeps and what it makes unreadable.** Deletion acts on a memory (`memory_id`), never on one
version: every version is deleted together.

| Kept in plaintext (the audit skeleton) | Made unreadable (the text) |
|---|---|
| `id`, `memory_id`, `version`, `supersedes_id`, `project`, `kind`, `status`, timestamps | `title`, `body` |
| `created_by`, `approved_by`, `request_id`, `source_run_id`, `expired_*` | scope **values** (the scope names stay) |
| the deletion record: mode, who, when, the mandatory reason, the `memory_delete` request | `tags`, `valid_until` |
| every `memory_change` request: id, op, status, requester, decider, times, `base_version`, the structure of the subject | the same fields inside those subjects (`base`, `new`, `memory`), the request's `reason` and the human decision notes on those requests |
| `content_hash` values (keyed, see D) | — (`run_memory_refs` keep id, version and hash unchanged) |

The full-text index rows and the embedding rows of the memory are **deleted**, not sealed: they are derived data
and can be rebuilt from an unsealed text. The memory gets `deletion` (`sealed`, later also `erased`),
`deleted_at`, `deleted_by` and `delete_request_id`; its `status` stays as it was, and every read path (recall,
injection, the API's text fields, MCP, chat) treats a memory with `deletion` set as having no text. The list and
the memory page show the skeleton with "sealed on … by …, reason: …". The text columns hold the empty string
(the schema's non-empty checks admit it only when `deletion` is set). Plaintext padding: each sealed field set is
padded to a multiple of 256 bytes before encryption, so the ciphertext does not reveal the exact length.

**B. Who deletes: a `memory_delete` decision request, applied directly by a human admin.**
- Deleting is a new ADR 0078 kind, `memory_delete`, internal effect (decision 13: the effect commits with the
  status change, in one transaction). Subject: `{memory_id, mode: seal, reason}`; later also `mode: erase` (I).
  The target may also be a `request_id` (E).
- Only a **human principal with the `admin` role** creates one (UI, CLI). Agents, MCP sessions, the chat copilot
  and `FABRIKANT_TOKEN` (a machine principal, ADR 0078 decision 5) can neither propose nor decide a deletion. With
  auth `none` the CLI acts as the local admin (the convention of #341).
- **Applied directly by default** (`direct`, ADR 0078 decision 7): the admin who creates it applies it in the
  same action; the request is stored as `applied` and is the audit record. A deletion reduces exposure, and in
  `seal` mode a wrong one can be reviewed through an unseal, so it does not wait for a second person. The server
  policy can require a second admin (`memory_delete: {direct: false}`); then it is an ordinary pending request.
- **The reason is mandatory and stays plaintext**, so it must not repeat the personal data: the UI says so, the
  secret check refuses secret-shaped values, and a personal-data check, if adopted (see L), warns.
- Why a request and not a bare admin endpoint: one audit trail and one inbox history for everything a human
  decides (ADR 0078 decision 1), and the second-admin option comes for free.

**C. Crypto: HPKE to the deployment key, around a per-memory data key.**
- **Two layers (envelope).** Every memory gets a random 256-bit **data key** (DEK) when its first version is
  written. Sealing encrypts every text field set of the memory with AES-256-GCM under the DEK (a fresh 96-bit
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
- **Database remnants.** SQLite keeps deleted content in free pages; the run store opens its connections with
  `PRAGMA secure_delete = ON` (or at least the deletion transaction's connection), and the WAL is checkpointed
  after a deletion. PostgreSQL keeps old row versions until `VACUUM` and in WAL archives and replicas; the
  deletion runs `VACUUM` on the touched tables, which releases the dead rows (their bytes may stay on disk until
  overwritten), and the operator documentation treats WAL archives and replicas as backups (J).

**D. Hashes: keyed per memory, unconfirmable once sealed.**
- `content_hash` becomes `h1:` + HMAC-SHA256 with a **hash key derived from the DEK** (`HKDF-SHA256(DEK, info =
  "fabrikant/memory-hash/v1")`) over the same canonical form as today (project, NFC text, sorted tags). Every
  place that stores a hash keeps its value: the version rows, the subjects (`base_hash`, `new.content_hash`) and
  `run_memory_refs`.
- While a memory is live the server can compute and check the hash as before. Once it is **sealed**, the hash
  key is reachable only through the private key: a stored hash no longer confirms a guess. Once it is
  **erased** (later), the hash key is gone for good and the hash is meaningless; nothing has to be rewritten.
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
  unseal does not make the memory available to runs again (E).

**E. The exception to ADR 0078's immutable subject, and pending requests.**
- **The one exception:** an applied `memory_delete` may replace, in the subjects of `memory_change` requests of
  that memory, exactly the text fields listed in A (and a legacy unkeyed hash, D) with a reference
  `{"sealed": "<location>"}` into `memory_sealed_texts`. Keys, structure, op, ids, versions, keyed hashes, status
  and every other field stay byte for byte. The request records `redacted_at`, `redacted_by` and
  `redaction_request_id`. A kind declares the fields it allows to be sealed (`sealable_fields`); only
  `memory_change` declares any. Every other subject of every kind stays immutable without exception.
- **Pending requests become `stale` first.** In the deletion's transaction, every `pending` `memory_change`
  request of the memory is set `stale` with the reason "memory deleted" (the compare-and-set of the ADR 0078
  amendment of 2026-12-08, so an approval racing the deletion either wins before the lock or is refused), and is
  then sealed like the decided ones. `memory_change` is non-blocking, so no run waits on them. Stage 1 already
  makes pending requests of a vanished memory stale (#382); the reason changes, the rule does not.
- **A request that never became a memory** (a rejected or pending `create`) has no `memory_id`. An admin seals
  it with a `memory_delete` whose target is the request (`request_id`): a pending one is rejected with the
  deletion's reason first.

**F. Unseal: a `memory_unseal` request with four eyes.**
- An admin asks to read a sealed memory with a `memory_unseal` request (subject `{memory_id | request_id,
  reason}`); **a second human admin approves** (self-approval refused for this kind regardless of the server's
  `self_approval`). A deployment with a single admin may allow `memory_unseal: {four_eyes: false}`; the server
  warns about it at start, like `self_approval: false` with one operator.
- **The effect reveals, it does not restore.** The plaintext is shown once to the requesting admin (UI or CLI),
  is not stored again, cached, logged, or handed to any agent, MCP session or the chat. The approval is valid for
  24 hours and one reveal; each reveal is recorded on the request (who, when, which locations). Bringing the
  content back means a new `memory_change` `create`, reviewed like any other.
- **Where the private key is.** With the key **offline** (recommended), the server cannot decrypt: after
  approval the requester's CLI fetches the wrapped DEK and the sealed field sets of that request
  (`GET /api/decision-requests/<id>/sealed`, only for the approved requester, within the validity) and decrypts
  locally (`fabrikant memory unseal <request id> --key <file>`). With the key **on the server**
  (`FABRIKANT_MEMORY_SEAL_PRIVATE_KEY_FILE` set), the server decrypts after approval and shows the result.
- **Limit, stated plainly:** anyone who holds both a copy of the database and the private key can decrypt without
  any request. The audit covers the product's path; key custody (G) covers the rest.

**G. Key lifecycle.**
- **Generation.** `fabrikant init` generates the X25519 key pair; a server that starts with a SQL run store and
  no registered seal key does the same on first start. The key id is registered in the database (table
  `memory_seal_keys`: `key_id`, `public_key`, `created_at`, `retired_at`). A server that has registered keys but
  finds no public key file does **not** generate a new one silently: deletions fail with an error that names the
  missing file, and the start logs a warning.
- **Storage.** Public key: `state/memory-seal.pub` (or the configured path; on Kubernetes a mounted Secret or
  ConfigMap). The server encrypts only to a public key whose id matches a registered, non-retired key, so a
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
| `FABRIKANT_MEMORY_DELETION` | `seal` | The default mode of a `memory_delete`. Only `seal` in the first implementation; `erase` is reserved and fails the start with "not implemented" until the follow-up |
| `FABRIKANT_MEMORY_SEAL_PUBLIC_KEY_FILE` | `state/memory-seal.pub` | The deployment public key (PEM) |
| `FABRIKANT_MEMORY_SEAL_PRIVATE_KEY_FILE` | unset | Set only to let the server unseal itself; unset = offline key, unseal by CLI with `--key` |
| server policy `memory_delete: {direct: true}` | `true` | `false`: a second admin approves a deletion |
| server policy `memory_unseal: {four_eyes: true}` | `true` | `false` (single-admin deployments only): the requester may approve; warned at start |

The policy keys live in the server configuration with the other ADR 0078 decision 7 limits, never in a spec.

**I. Erase (later, not part of the first implementation).**
- **Concept.** At deletion a fresh DEK is generated, the text is sealed with it as in C, and the DEK is never
  wrapped or stored: the text is irreversibly unreadable. An explicit erase is available **in `seal` mode too**
  (a GDPR request can arrive anyway: `memory_delete` with `mode: erase`), and erase turns a **sealed** memory
  into an erased one by deleting its `wrapped_dek` (no private key needed). With
  `FABRIKANT_MEMORY_DELETION=erase` it is the default mode. Erase is irreversible, so its default is a second
  admin (`memory_delete: {direct: false}` for `mode: erase`), configurable.
- **What `seal` must already respect, so erase needs no migration:**
  1. The envelope of C: the text is never encrypted directly to the deployment key, only under a per-memory DEK,
     and the wrapped DEK lives only in `memory_keys` (never copied into another table, a log or an export).
  2. The hash key is derived from the DEK (D), so destroying the DEK also destroys hash verifiability.
  3. The sealed formats are versioned and identical for both modes; `deletion` admits `erased`; the
     `memory_delete` subject has `mode` from the start (`seal` the only accepted value in v1).
  4. Every read path already handles "no text" (A); an erased memory differs from a sealed one only by the
     missing wrap.
  5. Unseal checks for a wrap and reports "erased, cannot be unsealed" when there is none.
- Erase does not reach copies outside the live database (G, J): a backup taken while the memory was sealed still
  holds the wrapped DEK, and one taken before still holds the plaintext. Backup retention bounds that.

**J. Out of scope, and what operators must do.** Deletion acts on the run-store database only. It does not reach:
- **Run logs and agent transcripts.** From stage 3 on they contain the injected memory block. The deletion's
  result lists the runs that received the memory (from `run_memory_refs`), so the operator can delete or prune
  those runs' logs; run-log retention should be set accordingly.
- **MCP session logs and chat transcripts**, where a memory was read through `get_memory`, `list_memories` or
  `recall`: retention and manual deletion by the operator.
- **External backups** of the database, WAL archives and replicas (PostgreSQL), and file-system snapshots: the
  operator sets a retention period that fits the erasure obligations and documents it.
- **LLM providers**, who received the text in prompts: their data processing agreement and retention settings.

**K. Threat model (summary for `docs/threat-model.md`, updated with the implementation).**
- New assets: sealed memory texts and the seal private key.
- New controls: deletion only by a human admin (never an agent or `FABRIKANT_TOKEN`); text sealed with HPKE to a
  deployment key whose private half is recommended offline; unseal only through a four-eyes request, revealed
  once, never to agents; keyed per-memory hashes close the confirmation attack on stored hashes, references and
  subjects; derived index and embedding rows are deleted.
- Residual risks: a holder of the database and the private key decrypts without audit; text in run logs,
  transcripts, backups, WAL archives and at LLM providers stays until their own retention; ciphertext length is
  padded but not hidden; a compromised server key reveals every text sealed to it, including in older backups;
  with auth `none` the local admin is a convention (#341).

**L. Prevention before deletion (proposed).** The cheapest deletion is the one never needed. Beside the secret
check, `memory_change` proposals are checked for obvious personal data (e-mail addresses, phone numbers, IBANs,
and similar patterns). Default `warn`: the review shows a marked warning next to the field and the reviewer
decides. The server policy can switch to `refuse` (the request is refused like a secret) or `off`
(`memory: {personal_data: warn | refuse | off}`). The same check warns on a `memory_delete` reason (B). Pattern
checks miss names and free-text details, so this lowers the rate of deletions; it does not replace them.

### Consequences (of this amendment)

- A deleted memory keeps its audit trail; only its text goes, and in `seal` mode a wrongful deletion can still
  be reviewed by two admins.
- One narrow, declared exception to ADR 0078's immutable subjects.
- Every memory carries a DEK and a keyed hash from now on; stage 1's plain hashes are migrated once, before
  stage 3 pins any.
- Operators get a key to look after; losing it turns every sealed text into an erased one.
- No new dependency.

### Alternatives considered (for this amendment)

- **Hard delete (decision 1 as written):** loses the audit, misses the copies in request subjects, and leaves
  confirmable hashes.
- **Plain tombstone redaction** (overwrite the text with nothing): simple and irreversible, i.e. what `erase`
  does without the crypto; but no review of a wrongful deletion is possible; the reversible `seal` is
  the chosen default.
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
