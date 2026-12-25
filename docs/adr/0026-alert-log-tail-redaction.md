# ADR 0026: Redaction of the alert `log_tail`

**Status:** Accepted (2026-10-20; proposed 2026-10-20). Follow-up
to ADR 0025
(there the current state "without redaction" remains as historical context); references fixed 2026-12-02; amended 2026-12-25: on a redaction error the original text is withheld and a short fixed text is sent instead.

## Decision

- `secrets.redact_text` masks pattern-based with `[REDACTED]`:
  bearer tokens, AWS keys (`AKIA…`/`ASIA…`), known API key prefixes
  (`sk-`, `ghp_`, `github_pat_`, `xox*-`), private key blocks and generic
  `key=`/`token=`/`password=`/`secret=` assignments.
- Single call point: `_notify` redacts the tail once; Slack, webhooks and
  alert issues/comments use the same value.
- Switch `config.ALERT_LOG_REDACTION` (default `True`).
- **Fail-safe (amended 2026-12-25):** if the redaction throws, the alert is
  still sent with a short fixed text in place of the original + a warning
  without the text is logged — an alert is never lost and no unredacted text
  is published.

## Trade-offs

Heuristic: false positives (too much masked) are accepted, false negatives
(unknown secret formats) remain possible — the ops-only visibility from
ADR 0025 still applies.
