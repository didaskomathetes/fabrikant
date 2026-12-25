# ADR 0039: Converging PR review rounds and fixes by the builder

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented in `src/fabrikant/steps/pr_review.py`; proposed 2026-10-23); references fixed 2026-12-02;
amended 2026-12-25 (model and variant of a fix round on another backend, #1107)
**Amends:** ADR 0010 (dual-identity PR pipeline, fix rounds), ADR 0003 (verdict contract).

## Context

Runs `20261023T000806Z-…` and `20261023T001958Z-…` (two `develop` PRs) failed
with "still changes_requested after 3 rounds", although every fix round had
resolved the reported findings. Causes:

- Every review round is a fresh reviewer without knowledge of the previous round. It
  searches from scratch and always finds something new on a large diff — not a
  single finding was reported twice.
- The fix rounds ran with the backend/model of the **reviewer** (`step.backend`/
  `step.model`), contrary to ADR 0010 ("the developer agent fixes"). The cold critic
  corrected its own findings, and the next cold critic of the same model
  judged the result.

## Overview

From round 2 on, the reviewer first verifies the findings of the previous round; only new `high` findings or
regressions block. Fix rounds run with the builder, not the reviewer.

```mermaid
flowchart TD
    A["review round (fresh reviewer)"] --> B{"round ≥ 2?"}
    B -- "yes" --> C["previous round's findings in the prompt: verify them first"]
    B -- "no" --> D["full review (round 1)"]
    C --> E{"all previous findings fixed and no new high finding / no regression?"}
    D --> E
    E -- "yes" --> F["verdict: approved"]
    E -- "no" --> G["findings (max. 5, most severe first, with optional suggestion)"]
    G --> H["fix round by the builder (backend/model of the last agent step)"]
    H --> A
```

## Decision

1. **Previous-round context:** from round 2 on, the review prompt contains the findings of the
   previous round. The reviewer verifies them first; it reports a new finding
   only if it is `high` or a regression of the fixes. If all are fixed and
   there is no such new finding, the verdict is `approved`.
2. **Finding limit:** `max_findings` (default 5) — at most that many findings per
   round, most severe first, no nitpicks. The engine sorts by severity and
   also truncates in case the reviewer ignores the limit.
3. **Suggestions:** a finding may carry an optional field `suggestion` (a short,
   concrete change). It ends up in the GitHub review body and in the fix prompt
   as a hint — the reviewer writes no code itself.
4. **Fixes by the builder:** the fix round uses the backend/model of the last
   agent step (`ctx.last_agent_backend`/`last_agent_model`, tracked by the
   engine), overridable via `fix_backend`/`fix_model`. Without a builder step,
   `FABRIKANT_AGENT_BACKEND`/`FABRIKANT_AGENT_MODEL` apply. If `fix_backend` names another backend than the
   builder's, the builder's model and variant do not carry over: without `fix_model`/`fix_variant`, the backend's
   default connection supplies the model, else the server's configuration, and no variant is set.

## Consequences

+ Review rounds converge: the finish line no longer moves with every round
+ Fix rounds have the builder's quality; cross-model separation stays intact
+ Shorter, prioritized reviews (fewer tokens, less noise on the PR)
- A medium finding overlooked in round 1 is no longer reported from round 2 on
  (deliberate: round 1 is the full review; `high` always blocks)
- The limit can cut off real findings on very large diffs — large
  changes belong in several issues anyway (see open points)

## Open points (not part of this decision)

- **Severity gate** (`block_on: [high]`): medium/low in the last round →
  approve + follow-up issue instead of failing the run.
- **Issue splitting in `refine`** for a large scope (backend + frontend + ADR)
  via sub-issues with blocker dependencies (ADR 0031) instead of stacked PRs.
