# ADR 0094: The review marker carries the posting run's id

**Status:** Accepted (2026-12-25, shipped in 0.4.0; proposed 2026-12-17; amends ADR 0024, ADR 0071 §2; fixes #608; amended 2026-12-17: agent steps pass the run id too — one-shot CLI backends via `FABRIKANT_RUN_ID`, shared `opencode serve` via the prompt's `--run` (#623))
**Amends:** ADR 0024 (verdict marker), ADR 0071 §2 (`pr_review` posting)

## Context

ADR 0024 binds a review to the head SHA: one marker review per SHA. With two review loops on
the same PR (e.g. `review-pr` with one model and `review-pr-b` with another), the second run
passes the `posted` check (`pr-status.py review-check`) on the first run's review even if its
own agent never posted one — the verdict is silently lost (observed on #587). The same
per-SHA idempotency in the `pr_review` step suppresses the second loop's own review.

## Decision

The verdict marker gains an optional run stamp:

```
<!-- fabrikant-review verdict=approved|changes_requested sha=<40 hex>[ run=<run_id>] -->
```

- Both writers stamp it: the `pr_review` step (run id from the run context) and
  `pr-status.py post-review` (`--run`, default `$FABRIKANT_RUN_ID`; shell steps and one-shot CLI
  agent steps carry that env var automatically on the host and in the sandbox/step pod; the shared
  `opencode serve` backend cannot set per-step env and gets the run id in the prompt to pass via
  `--run <id>`).
- Both readers that ask "did *this* run post?" scope by it when a run id is known:
  `review-check` (the `posted` step) and the posting idempotency in `pr_review` /
  `post-review`. Another run's review on the same SHA neither satisfies this run's check nor
  blocks this run's post — each loop posts its own review.
- Markers without `run=` (posted before this change) stay parseable and keep counting
  wherever no run id is known (merge decision, escalation budget, legacy CLI use without a
  run id). When a run id *is* known, only an exactly matching stamp counts.

## Consequences

- Two review loops on one PR/SHA produce two reviews, one per run; the merge decision still
  takes the latest marker for the head, so the last loop's verdict governs merging as before.
- A retry is a new run and posts again on the same SHA — bounded by the loop's own retry
  policy, and preferable to a lost verdict.
- No change for single-loop setups beyond the extra marker attribute.
- Agent steps pass the run id too: one-shot CLI agent steps carry `FABRIKANT_RUN_ID` (same as
  shell steps, host and sandbox/step pod), the shared `opencode serve` backend gets it in the
  prompt (`--run <id>`), so helpers an agent calls (`pr-status.py post-review`) stamp their markers
  with the posting run (#623); status unchanged.
