# ADR 0058: Webhook replay protection (opt-in `replay_protection`)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-18); references fixed 2026-11-26
**Affects:** ADR 0027 (`on_webhook` trigger) — extends its "No replay protection" with an opt-in mode

## Context

ADR 0027 defines webhook authentication as HMAC-SHA256 over the raw
body (`X-Fabrikant-Signature`). A request with a valid signature can therefore be repeated any
number of times (replay): an intercepted request starts the same run again and
again as long as the secret is valid. ADR 0027 had deliberately left out replay protection
because it would have meant mandatory headers and a new
signature form for all triggers, and would thus have been incompatible with existing
callers.

## Overview

The check runs in a fixed order — signature first, so that
error messages about timestamp/nonce only arise for authentic requests
(no oracle) and a wrong signature does not "burn" a nonce.

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller
    participant W as Webhook trigger (replay_protection: true)
    participant N as NonceCache (in-process, TTL 600 s)

    C->>W: request with X-Fabrikant-Signature, X-Fabrikant-Timestamp, X-Fabrikant-Nonce
    W->>W: 1. signature: HMAC over <timestamp>.<nonce>.<body>
    alt signature invalid
        W-->>C: 401 (no nonce is "burned")
    end
    W->>W: 2. freshness window: |now − timestamp| ≤ ±300 s
    alt timestamp expired or not finite (nan, inf)
        W-->>C: 401 "Timestamp expired"
    end
    W->>N: 3. nonce already seen?
    alt nonce already used
        N-->>W: yes
        W-->>C: 401 "Nonce already used"
    else new nonce
        N->>N: remember nonce (TTL = 2 × window = 600 s)
        W-->>C: 200 — run is started
    end
```

## Decision

Replay protection is **opt-in per trigger** and changes nothing about the existing
behavior:

1. **Trigger flag.** `replay_protection: true` in the `on_webhook` trigger enables
   the mode. Without the flag the ADR 0027 signature (HMAC over the body) remains
   valid — backward compatible.
2. **Required headers.** In this mode `X-Fabrikant-Timestamp` (Unix epoch, seconds)
   and `X-Fabrikant-Nonce` (freely chosen, max. 128 characters) are required.
3. **Signature.** The signature covers `<timestamp>.<nonce>.<body>`
   (`sign_replay`), not just the body. Timestamp and nonce are thus
   signed and cannot be swapped afterwards.
4. **Freshness window.** `|now − timestamp|` must not exceed ±300 s
   (`REPLAY_WINDOW_S`); otherwise 401 "Timestamp expired".
   Non-finite timestamps (`nan`, `inf`) are invalid (401), because they would
   otherwise bypass the window.
5. **Nonce uniqueness.** Seen nonces are remembered in a thread-safe
   in-process TTL cache (`NonceCache`, TTL = 2 × window = 600 s);
   reuse → 401 "Nonce already used".
6. **Check order.** Signature → window → nonce. Signature first, so that
   error messages about timestamp/nonce only arise for authentic requests
   (no oracle) and a wrong signature does not "burn" a nonce.

## Consequences

- (+) Replay attacks on triggers with `replay_protection: true` are ineffective within
  the window and beyond its tail (TTL).
- (+) Existing triggers and callers are unchanged (opt-in).
- (−) **Known limitation:** the nonce cache is in-process only. A
  server restart within the window allows exactly one replay of the
  intercepted request (the nonce is forgotten). A persistent nonce store
  (e.g. SQLite/Postgres) would be the next expansion stage.
- (−) Callers have to supply the time (±300 s) and nonce generation;
  triggers with the flag no longer accept a legacy signature.
