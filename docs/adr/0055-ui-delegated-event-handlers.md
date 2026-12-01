# ADR 0055: UI without inline event handlers (data-* + delegation)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13)
**Builds on:** ADR 0030 (auth/roles), ADR 0038 (run modal).

## Context

The web UI (`web/app.js`) built ~34 inline event handlers (`onclick="…"`,
`onchange="…"`) into dynamically rendered markup strings. Inline handlers are
a well-known XSS vector: every value interpolated into the handler string
has to be escaped manually — a forgotten `esc()` is immediately
executable code. In addition, inline handlers force `unsafe-inline` in the
CSP and are harder to audit. Project/loop/run names with
quotes or `<` (e.g. from file names) are a realistic
trigger.

## Decision

1. **No more inline JS in `web/`.** All handlers are bound via
   `addEventListener`/delegation; the values are in `data-*` attributes
   (entity-escaped via `esc()`). `data-*` attributes are data, not code.
2. **Delegation on static containers.** The containers (`#projects`,
   `#detail`, `#graphctx`, `#runactions`, `#schedpanel`) are static in
   `index.html`; one `click`/`keydown` listener each is enough for all dynamically
   rendered `[data-act]` elements. The respective **innermost** `[data-act]` parent
   of the click target wins — this replaces the earlier
   `event.stopPropagation()` calls (button in a clickable row).
3. **`[data-stop]`** swallows clicks without an action (e.g. the locked ▶ run in
   the clickable loop card).
4. **`data-act` vocabulary** (stable strings, not code): `select-project`,
   `toggle-approvals`, `open-run`, `toggle-shelved`, `shelved-retry`,
   `shelved-dismiss`, `set-state`, `toggle-spec`, `toggle-graph`,
   `toggle-loop-spec`, `start-run`, `graph-save`, `graph-discard`, `close-card`,
   `card-add-step`, `card-add-trigger`, `card-remove-loop`, `card-move-step`,
   `card-remove-step`, `step-move`, `step-remove`, `trigger-remove`, `ctx-run`,
   `ctx-edit`, `run-approve`, `run-reject`, `sched-run-now`, `sched-ot-open`,
   `sched-ot-cancel`, `sched-ot-submit`, `sched-ot-close`.
5. **Regression protection:** `tests/test_web_no_inline_handlers.py` scans `web/`
   (without `vendor/`) and fails on any `on*` attribute with a string value;
   `tests/test_ui_browser.py` checks that names with `'`, `"`, `<` are rendered,
   clickable and free of code.

## Consequences

- Behavior stays identical (incl. the `stopPropagation` semantics for buttons in
  clickable rows); the UI is more CSP-friendly (`unsafe-inline` is no longer needed).
- New interactive elements follow the pattern: `data-act` + `data-*` values,
  handler in the delegation — no inline JS.
- `stateButtons()` loses the `{ before }` parameter; the context menu closes
  itself via `onGraphCtxClick` (before `set-state`), `ctx-run`/`ctx-edit` close
  themselves.
