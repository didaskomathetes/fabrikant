# ADR 0089: Memory sealing — seal first, erasure later

**Status:** Accepted (2026-12-15; merge of #394)
**Relates to:** ADR 0079 (project memory; this replaces the hard delete of its decision 1), ADR 0078 (decision
requests; one exception to its immutable subject), ADR 0034 (run store), ADR 0061/0065 (replay, golden evals),
ADR 0064 (MCP server); issues #380, #428, #477 (credentials), #483 (roles and operations), #486 (erasure and
tombstones), #491 (personal-data check)

*Replaces the hard delete of ADR 0079 decision 1. Not yet implemented.*

## Context

ADR 0079 decision 1 lets an admin hard-delete a memory that holds personal data. That hard delete was **never built**:
stage 1 (#382) ships `expire` as the only way out of use and leaves deleting to a later design, so this ADR
replaces a design, not code. The design had two problems:

- **The audit goes with it.** Once the rows are gone nobody can check later what was deleted, why, and whether
  the deletion was right. A memory is an approved decision that steered runs, so a wrongful deletion is a loss
  in its own right.
- **It is incomplete.** The text also sits in the `memory_change` requests that proposed and changed the memory
  (ADR 0078: their subjects are immutable, and they hold the entry "old and new" and the reason), in their
  scope and tag rows, and (from stage 2 on) in the full-text index and the embedding table. The unsalted
  `content_hash` (sha256 over project and content) lets anyone who holds a hash confirm a guess of the text,
  e.g. "the memory said that X's address is Y".

This ADR keeps the audit skeleton and makes only the text unreadable. Deletion has **two modes**:

- **Mode 1, `seal`** (built first, the default): the text is encrypted under a per-memory key that is wrapped to
  a key pair of the deployment. Holders of the private key (admins) can reveal it again, as an audited action.
- **Mode 2, `erase`** (**later and opt-in**, #428, designed with the other deletion paths in #486): complete erasure. The keys are thrown away (the wrapped DEK is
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

## Decision

**A. What deletion keeps and what it makes unreadable.** Deletion acts on a memory (`memory_id`), never on one
version: every version is deleted together.

| Kept in plaintext (the audit skeleton) | Made unreadable (the text) |
|---|---|
| `id`, `memory_id`, `version`, `supersedes_id`, `project`, `kind`, `status`, timestamps | `title`, `body` |
| `created_by`, `approved_by`, `request_id`, `source_run_id`, `expired_*` | scope **values** (the scope names stay) |
| the deletion record (`memory_deletions`): mode, who, when, the `seal` request — its mandatory `reason` is sealed with the text (E) | the tags (`memory_tags` rows, see below), `valid_until` |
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
`deleted_by`, `seal_request_id`): `memories` is one row per version, so columns on the version rows would
let a later version inserted without them resurrect the memory under the same `memory_id`. Every write path
checks that record: inserting a version of, or updating/expiring, a memory with a deletion record is refused.
The versions' `status` stays as it was, and every read path (recall, injection, the API's text fields, MCP,
chat) treats a memory with a deletion record as having no text. The list and
the memory page show the skeleton with "sealed on … by …, reason: …". The text columns hold the empty string
(the schema's non-empty checks admit it only when a deletion record exists). Plaintext padding: each sealed
field set is encrypted as an 8-byte big-endian length prefix followed by the field-set bytes, the payload then
padded with random bytes to a multiple of 256 bytes, so the ciphertext does not reveal the exact length and
unsealing removes the padding by the stored length (C).

**B. Who seals: the `seal` operation of `memory_change`.**
- There is **no new request kind**. Sealing and unsealing are operations of `memory_change` (#483, one kind per
  subject): `create | update | expire | seal | unseal`, later `erase` from the erasure ADR (#486). Subject of a
  `seal`: `{op: seal, memory_id, reason}`. The effect is internal (ADR 0078 decision 13: it commits with the status
  change, in one transaction). The `memory_id` may also name a memory that was never created (a rejected, withdrawn
  or stale `create`, E). "Forget" is at most a UI label, and its dialog says that the entry stays stored; it is never
  an operation name, because the GDPR "right to be forgotten" means erasure.
- A sealed memory is hidden, no longer given to agents, kept and auditable.
- **Role: `admin`.** Only a human admin decides. With auth `none` the CLI acts as the local admin (the convention of
  #341). `FABRIKANT_TOKEN` stays a machine principal and never decides (ADR 0078 decision 5). A human admin
  creates `seal` and `unseal` requests in the UI or CLI.
- **Agents may request `seal`, never `unseal`, and only if the installation enables it**
  (`memory: {agent_seal: true}`, off by default, never set by a spec). Such a request is always `pending` until a
  human admin decides it; `direct` never applies to it. Its reason is a **fixed category** (`personal_data`,
  `secret`, `other`) and it carries no free text in any field, so a request that is rejected cannot leave the data
  behind in the request. Turning the setting off stops new requests (the remedy for a flooded inbox); pending ones
  stay until decided.
- **Applied directly by default** (`direct`, ADR 0078 decision 7): the admin who creates it applies it in the same
  action; the request is stored as `applied` and is the audit record. A seal reduces exposure and a wrong one can
  be reviewed through an unseal, so it does not wait for a second person. The server policy is per operation (H:
  `seal` direct by default, `erase` never direct by default); an operation set to not-direct is an ordinary pending
  request that a second admin approves.
- **The reason is mandatory** (free text from a human, the category from an agent). It is readable while the request is pending (the approver must read it), and applying
  the seal seals the `reason` of the `seal` and `unseal` requests with the text (E), because a human-typed reason may
  name the very personal data the sealing is about. Until application, the UI says the reason must not repeat the
  personal data, the secret check refuses secret-shaped values, and the personal-data check warns (L).
- Why a request and not a bare admin endpoint: one audit trail and one inbox history for everything a human decides
  (ADR 0078 decision 1), and the second-admin option comes for free.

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
  `run_memory_refs` yet. The seal implementation (the same change that introduces the keyed hash) adds the DEKs and recomputes every stored version hash in one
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
- **The one exception:** an applied `seal` (later `erase`) may replace, in the subjects of `memory_change` requests of
  that memory, exactly the text fields listed in A (and a legacy unkeyed hash, D) with a reference
  `{"sealed": "<location>"}` into `memory_sealed_texts`, and replace the request's `context`, `note` and
  `result` the same way (A). Keys, structure, op, ids, versions, keyed hashes, status, `response` and every other
  field stay byte for byte. The request records `redacted_at`, `redacted_by` and `redaction_request_id`. A kind
  declares the fields it allows to be sealed (`sealable_fields`); only `memory_change` declares any. The same
  sealing covers the `reason` fields of the memory's `seal` and `unseal` requests, which are `memory_change`
  requests themselves (B, F): a reason may name the personal data the sealing is about, so it does not stay plaintext through an erase.
  Every other
  subject of every kind stays immutable without exception. This changes ADR 0078 decision 1 ("a request never
  changes after creation"), so ADR 0078 points to it from there.
- **Pending requests become `stale` first.** In the sealing transaction, every `pending` `memory_change`
  request of the memory is set `stale` with the reason "memory sealed" (the compare-and-set of the ADR 0078
  amendment of 2026-12-08, so an approval racing the deletion either wins before the lock or is refused), and is
  then sealed like the decided ones. `memory_change` is non-blocking, so no run waits on them. Stage 1 already
  makes pending requests of a vanished memory stale (#382); the reason changes, the rule does not.
- **A request that never became a memory** (a pending, rejected, withdrawn or stale `create`) still has a
  `memory_id`: `build_subject` assigns it when the request is created and stores it in the subject, and the DEK
  exists from then on (C). An admin seals it with an ordinary `seal` on that `memory_id`; no separate
  `request_id` target is needed. A pending one becomes `stale` first, as above. (A proposal that fails
  validation is refused before anything is stored, so it leaves no request to seal.)

**F. Unseal: the `unseal` operation, four eyes.**
- An admin asks to read a sealed memory with a `memory_change` request `{op: unseal, memory_id, reason}`; **a second
  human admin approves** (four eyes is a property of the operation, #483; the server's `self_approval` does not
  replace it). An installation with a single admin may opt out (H). The opt-out warning is shown once and stays
  visible in `doctor`; it is not repeated on every start.
- **The effect reveals, it does not restore.** The plaintext is shown once to the requesting admin and never handed to
  any agent, MCP session or the chat. The approval is valid for one reveal within the configured validity
  (`FABRIKANT_MEMORY_UNSEAL_VALIDITY`, H; default 24 hours). Each reveal is recorded in a `memory_reveals` table
  (`request_id`, `revealed_at`, `revealed_by`) — `decision_requests` has no reveal columns, and one reveal per
  approval is enforced against that table. Bringing the content back means a new `memory_change` `create`, reviewed
  like any other.
- **Scope of a reveal: the whole memory.** One DEK covers every location of a memory (every version and every
  request subject, C), so an unseal reveals all of them and lets the holder derive the hash key (D); a request
  cannot be narrowed to single locations. The approver approves exactly that, and the UI says so.
- **Main path: the CLI decrypts with the offline private key.** Outside local mode (below) the private key is never
  given to the server. After
  approval the requester's CLI fetches the wrapped DEK and the sealed field sets
  (`GET /api/decision-requests/<id>/sealed`, `Cache-Control: no-store`, only for the approved requester, within the
  validity) and decrypts locally (`fabrikant memory unseal <request id> --key <file>`).
- **Local mode: the server may hold the key and reveal.** In local mode (the run store is a local SQLite file, not
  a Kubernetes deployment) the server reads the private key like its other secrets and can show the text in the UI.
  The same rules apply: an approved `unseal` (second admin, or the single-admin opt-out), shown once to the
  requester, recorded in `memory_reveals`. The key stays in its own owner-only file, never in the database and
  never readable by agents or sandboxes. With PostgreSQL or on Kubernetes the server never holds it. An admin who
  moves the key off the server uses the CLI path.
- **Alternative on Kubernetes:** the private key in a Secret that only cluster admins can read. The server's service
  account **must not** be able to read it, otherwise whoever controls the server pod can unseal. Decryption then runs
  in a separate job that only cluster admins can start (or by the admin through `kubectl`), never in the server.
- **What "not stored, cached or logged" means.** On the server path fabrikant enforces it: the endpoint answers with
  `Cache-Control: no-store`, its request and response bodies are never logged, and no plaintext is written to the
  database, a file or a run. What happens on the machine that decrypts (terminal scrollback, a copy) is outside the
  product's control, which the CLI states when it prints.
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
  sealing fails with an error that names the missing key.
- **Registration.** The key id is registered in the database (table `memory_seal_keys`: `key_id` primary key,
  `public_key`, `created_at`, `retired_at`), with a partial unique index that admits **one active key**
  (`retired_at` null). Replicas that start with the same provisioned key insert the same `key_id` and the
  duplicates are ignored; a different key while one is active is refused, and only `memory-key rotate` retires
  the old one. A server that has registered keys but finds no public key file does **not** generate a new one
  silently: sealing fails with an error that names the missing file, and the start logs a warning.
- **Storage.** Public key: `state/memory-seal.pub` locally, or the configured path (on Kubernetes the mounted
  Secret or ConfigMap). The server encrypts only to a public key whose id matches a registered, non-retired key, so a
  swapped file is refused rather than used. Private key: written once to `state/memory-seal.key`, mode 0600,
  outside the database. In local mode it may stay there, so the server can reveal (F). **To require the CLI path, export it to the admins
  and remove it from the server**
  (`fabrikant memory-key export --out <file>` writes it passphrase-encrypted and offers to delete the server
  copy). It never goes into the database, an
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
- **Where keys are held** (files, Kubernetes Secrets, external secret managers) is settled with the other
  credentials in #477; this ADR fixes only the constraints above.
- **KMS later.** Wrapping and unwrapping sit behind a `KeyWrapper` interface (local HPKE now); AWS KMS, Vault
  Transit or a cloud HSM can be added as another implementation without changing the sealed formats, because
  only the DEK wrap changes.

**H. Configuration.**

| Key | Default | Meaning |
|---|---|---|
| `FABRIKANT_MEMORY_SEAL_PUBLIC_KEY_FILE` | `state/memory-seal.pub` | The deployment public key (PEM) |
| `FABRIKANT_MEMORY_UNSEAL_VALIDITY` | `24h` | how long an approved `unseal` stays valid for its one reveal (F) |
| installation setting `memory: {agent_seal: false}` | `false` | `true`: agents may request `seal` (B) |
| server policy `memory_change: {direct: {seal: true}}` | see key | `false` makes `seal` an ordinary pending request a second admin approves (B) |
| server policy `memory_change: {four_eyes: {unseal: true}}` | `true` | `false` (single-admin installations only): the requester may approve (F) |
| installation setting `memory: {personal_data: warn}` | `warn` | personal-data check: `warn` \| `refuse` \| `off` (L) |

The policy keys live in the server configuration with the other ADR 0078 decision 7 limits, never in a spec.

**I. Mode 2: complete erasure (later, opt-in, #428; not part of the first implementation).** The `erase` operation
and everything that goes with it (configuration, quorum, sources, pruning of run copies) are designed in the erasure
ADR (#486), together with the other deletion paths. This ADR fixes only what `seal` must already respect so that
erase needs no migration:
1. The text is never encrypted directly to the deployment key, only under a per-memory DEK, and the wrapped DEK lives
   only in `memory_keys` (never copied into another table, a log or an export). Erasing is then: delete
   `wrapped_dek` (after a seal, no private key needed), or seal and delete `dek` in one transaction (a live memory),
   and remove the remaining copies.
2. The hash key is derived from the DEK (D), so destroying the DEK also destroys hash verifiability.
3. The sealed formats are versioned and identical for both modes; `memory_deletions.mode` admits `erased`.
4. Every read path already handles "no text" (A); an erased memory differs from a sealed one only by the missing key
   and copies.
5. Unseal checks for a wrap and reports "erased, cannot be unsealed" when there is none.

Erase does not reach copies outside the live database (G, J): a backup taken while the memory was sealed still holds
the wrapped DEK, and one taken before still holds the plaintext DEK and text. Backup retention bounds that.

**J. Out of scope, and what operators must do.** Sealing (and later erasure) acts on the run-store database only. It does not reach:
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
- New controls: sealing only on a human admin's decision (never an agent's or `FABRIKANT_TOKEN`'s; agents may only
  request it, if enabled, with a category as the reason); text sealed with HPKE to a
  deployment key whose private half is recommended offline; unseal only through a four-eyes request, revealed
  once, never to agents; keyed per-memory hashes close the confirmation attack on stored hashes, references and
  subjects; derived index and embedding rows are deleted.
- Residual risks: in local mode with the key on the server, a compromised server or a flaw in its API can reveal
  sealed texts without an approval (the key lies beside the database on that host either way); with agent requests
  enabled, careless approval of them removes memories from runs; `seal` is pseudonymisation, not erasure (until mode 2, erasure is the manual procedure of M);
  a seal/unseal reason is plaintext while its request is pending (the approver must read it) and is sealed
  at application (B, E) — pending requests are an operator-visible remainder until then; plain stage-1 hashes
  already copied outside the database tables (transcripts, logs, providers) still confirm a guessed text; backups
  taken before sealing hold the plaintext DEK;
  a holder of the database and the private key decrypts without audit; text in run logs, transcripts, backups,
  WAL archives and at LLM providers stays until their own retention; `wal_checkpoint(TRUNCATE)` and `VACUUM` free
  the space but do not zero the disk blocks; ciphertext length is padded but not hidden; a compromised server key
  reveals every text sealed to it, including in older backups; with auth `none` the local admin is a convention
  (#341).

**L. Prevention: the personal-data check (#491).** The cheapest sealing is the one never needed. Beside the secret
check, `memory_change` proposals are checked for personal data.
- Deterministic and local: patterns plus checksums (e-mail, phone, IBAN and card numbers, IP addresses, ID formats),
  optionally a local NER model later. **Never an external LLM call**, which would send the very data being checked
  out of the installation.
- Default `warn`: shown prominently in the decision request (kind and line) and to the proposing agent; the approver
  decides. `refuse` acts only on the reliable patterns, so false-positive names do not block work. `off` is allowed
  but shown by `doctor`. It is an installation setting, never set per spec. The same check runs on a `seal` reason
  (B) and, per #491, on new spec versions.
- Pattern checks miss names and free-text details, so this lowers the rate of sealing; it does not replace it.

**M. Complete erasure until mode 2 ships: by hand in the database.** An operator who must erase a memory
before #428 ships does it directly in the run-store database, for its `memory_id` (stop the server or hold the
write lock; take no backup in between):
1. Delete every `memories` row with that `memory_id` (the `memory_scopes` and `memory_tags` rows go with them,
   `ON DELETE CASCADE`; in a plain `sqlite3` shell only after `PRAGMA foreign_keys = ON`, so delete them
   explicitly there), and, once they exist, its `memory_keys`, `memory_deletions`, `memory_reveals`,
   `memory_sealed_texts`, full-text and embedding rows.
2. For every `decision_requests` row whose `subject` names the `memory_id` (kind `memory_change`, every
   operation): delete the row, or overwrite `subject`, `context`, `note` and `result` with values that hold no text. `run_memory_refs` hold only id, version and hash; with keyed hashes
   (D) they may stay, with stage 1's plain sha256 hashes they are deleted too.
3. Prune the copies of J: the source run's and the request's run's transcript, `run_events`, `run_artifacts`,
   and chat transcripts.
4. SQLite: `PRAGMA secure_delete = ON` before the deletes, `PRAGMA wal_checkpoint(TRUNCATE)` after (or
   `VACUUM`). PostgreSQL: `VACUUM` the touched tables after the commit.
The step-by-step procedure goes into the operator documentation (`docs/memory.md`) with the seal implementation.
This is the manual form of what #428 automates.

## Consequences

- A sealed memory keeps its audit trail; only its text goes, and a wrongful sealing can still be reviewed by two
  admins.
- `seal` alone does not meet an erasure request; until mode 2 (#428) an operator erases by hand (M).
- One narrow, declared exception to ADR 0078's immutable subjects (decision 1 there points here).
- Every memory carries a DEK and a keyed hash from now on; stage 1's plain hashes are migrated once, before stage 3
  pins any.
- Operators get a key to look after; losing it turns every sealed text into an erased one.
- No new dependency.
- The `seal` and `unseal` roles and quorum are rows of the per-operation table of #483.

## Alternatives considered

- **Hard delete (ADR 0079 decision 1 as written):** loses the audit, misses the copies in request subjects, and leaves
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
- **An amendment inside ADR 0079:** this is a cryptographic design with its own threat model, so it is its own ADR and
  ADR 0079 only points to it.
- **Separate `memory_delete` / `memory_unseal` request kinds:** replaced by operations of `memory_change` (#483).
- **The server decrypting with a mounted private key, in every deployment:** then whoever controls the server can
  unseal without a second person. Accepted for local mode only (F).

## Open questions

None. The three questions of the draft were decided on 2026-12-14 (B, F).
