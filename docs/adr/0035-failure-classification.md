# ADR 0035: Failure classification of failed steps and runs (`FailureKind`)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-10-23; draft 2026-10-21, revised 2026-10-22 after review);
amendment 2026-10-26 (draft): capping of `retry_after` concretely via `max_wait` (ADR 0036);
amended 2026-12-21 by ADR 0108 (#705): a credential rejection (HTTP 401/403) during a `pr_merge`
readiness wait is retried with backoff and reported as `transient` at the deadline because the
pipeline may refresh its credentials, while direct update-branch, merge and enqueue calls stay
`environment`; references fixed 2026-11-26 and 2026-12-02
**Implementation:** shipped (`src/fabrikant/failures.py`)
**Amends:** ADR 0012 (transient backend errors in the agent step), ADR 0025 (alert dedup),
ADR 0034 (typed run model).
**Basis for:** ADR 0036 (run retry).

## Context

Today a failed run is only `fail` or `error` plus free text. Nobody in the system knows what the cause
*means*; every place that wants to react to it would have to parse error texts.
Evaluation of the run records on 2026-10-21 (1,230 runs, all projects; query see below):

- **Aborted or infrastructure:** 11× server restart, 19× dead man's switch (`stale`),
  6× `git fetch` network errors, ~34× agent session without a response or backend `unhealthy`.
- **Broken environment:** 31× `pysonar: command not found`, configuration errors such as
  `invalid action 'list'`. Each of these runs looked like a normal failure; the problem was only
  noticed after dozens of runs.
- **Real result:** ~30× tests red, 12× quality gate `ERROR`, review `changes_requested`.

These groups demand completely different reactions (retry, alert a human,
do nothing). Without classification, neither the UI nor an alert nor a later mechanism
(retry, routing) can tell them apart.

*Data basis:* one `runs/*/*.json` per run with status `fail`/`error`, categories by searching the
error text (e.g. `pysonar: command not found`, `Quality Gate`, `stale`). The count ran in the course
of 2026-10-21; the same query at the end of the day yields 1,246 runs, 263 of them failed, with the
same orders of magnitude (31× `pysonar`, 12× quality gate). ADR 0034 names 2,244 records; that
corresponds to the number of *files* under `runs/` (run JSON + log, one each per run, today 2,493),
not of runs.

## Decision

1. **Failure classes as an enum in the run model** (ADR 0034):

   | Class | Meaning | Examples |
   |---|---|---|
   | `interrupted` | the run was aborted from outside | server restart (reaper), dead man's switch |
   | `transient` | external dependency briefly unavailable | network error, HTTP 429/5xx, LLM rate limit (429 with `Retry-After`), usage window with automatic reset, backend `unhealthy`, agent session without a response |
   | `environment` | environment/configuration broken; needs a human | exit 126/127, missing tool/file, invalid step configuration, HTTP 401/403, exhausted LLM quota/billing (`insufficient_quota`, usage cap without automatic reset) |
   | `outcome` | the step has a real negative result | tests red, quality gate, review `changes_requested`, merge conflict |
   | `unknown` | not classified | everything else; default |

   The set is deliberately small. New classes only via an ADR change.

   **Exception for merge readiness waits (ADR 0108):** a host credential rejection
   (HTTP 401/403) reported while `pr_merge` waits for merge readiness (the pre-merge
   wait and the update-branch wait) is retried with backoff and reported as `transient`
   at the deadline: the pipeline refreshes its credentials in the background, so the
   rejection may clear during the wait. The same rejection on the direct
   `update_branch`, merge and enqueue calls remains `environment`.

   **LLM limits differ by whether they heal on their own**, not by their name:
   rate limits (TPM/RPM, 429 with `Retry-After`) and usage windows that reset on a
   schedule (e.g. the rolling window of a Claude Code subscription) → `transient`.
   Exhausted quotas/billing limits without automatic reset (`insufficient_quota`,
   monthly caps, payment problem) → `environment`: only a human can change the limit or billing,
   a backoff retry would only delay the alert. The agent backend classifies at
   the source via the API error code or the structured limit message, not via the text.

2. **Classification happens at the source.** Steps report errors in a typed way: an exception hierarchy
   or a step result with `failure_kind`. Whoever produces the error knows what it means
   (the shell step knows the exit code, `gitops` the HTTP status, the reaper the abort).
   If, for `transient`, the source knows the earliest sensible time to retry
   (`Retry-After`, reset time of a limit), it reports it as `retry_after` (point in time, UTC)
   as well; without this information the field stays empty. The run takes over `retry_after` together with the
   class from the decisive step (see below). The engine
   takes over the class of the step that aborted the run; if none aborted it (only steps with
   `gate: false` failed), that of the first failed step. Reaper and dead man's switch
   set `interrupted`.

   **Agent step timeouts** (the most frequent `transient` source, ADR 0012) are classified by the step
   itself, without text parsing:
   - Timeout with a persistent backend/transport error (`· backend error: …`) → `transient`.
   - Timeout in which the session made no progress until the end (no new transcript entry
     in the last poll window) → `transient` (hanging session).
   - Timeout while the agent was still working → `outcome` (the task does not fit the time budget;
     repeating changes nothing about that).

3. **Text classification only as a narrowly limited fallback** for output we do not
   control (agent CLIs): exactly one module (`failures.py`), with tests per pattern. No
   regex on error texts elsewhere.

4. **The default is `unknown`, not a guess.** A step type that does not yet assign its errors
   returns `unknown`. Consumers must read `unknown` as "do not handle automatically".

5. **The class is a contract for consumers**, not just a display:
   - The UI shows the class in the run list, history and run modal; the history is filterable.
   - `run_failed` alerts carry the class; `environment` is highlighted because only a human
     can resolve it. The dedup fingerprint (ADR 0025) stays unchanged: the class largely
     follows from the step and error text, which are already in it.
   - Further consumers (retry per ADR 0036, in future e.g. spec-side routing by class)
     read only `failure_kind`, never the error text.

## Rationale

- **One place decides, many react.** Without classification every consumer
  (UI, alert, retry) would build its own heuristics on error texts.
- **At the source it is reliable.** Texts change with every message, exit codes and
  HTTP statuses do not.
- **Useful on its own and risk-free:** it changes no behavior of the flow, but makes visible
  *why* something fails. The `pysonar` error would have been noticed after the first run.

## Rejected alternatives

- **Only regex on error texts:** fragile, scattered, breaks with every changed message.
- **Boolean `retryable`** (as in ADR 0012 for agent sessions): answers only one question.
  "Alert a human" (`environment`) and "real result" (`outcome`) cannot be told apart
  with it. `retryable` is mapped onto `failure_kind`.
- **Class in the dedup fingerprint (ADR 0025):** hardly any additional selectivity, but a changed
  fingerprint would open a new issue for every open alert during the switch.
- **Fine-grained taxonomy** (own classes for git, HTTP, LLM, …): the consumers need
  the *reaction*, not the source; the source is in the error text anyway.

## Consequences

- (+) UI and alerts show the kind of failure; environment errors escalate in an immediately recognizable way.
- (+) Basis for retry (ADR 0036) and later spec-side reactions, without text parsing.
- (−) Every step type needs a deliberate assignment of its errors; until then `unknown`.
- Existing data without the field is read as `unknown`: **no backfill** needed. The run model
  and the relational schema (ADR 0034, decisions 1 and 4) nevertheless need
  a **schema migration** for `failure_kind` and `retry_after` for newly created runs.
- `retry_after` is validated when taken over: only allowed with `transient` (discarded with `environment`/
  `outcome`); a point in time in the past counts as "immediately"; if it lies further than
  `max_wait` (ADR 0036, decision 1; default `24h`, measured from the end of the run) in the future,
  it is capped to that. Contradictory
  step values are resolved by the maximum after this capping.

## Open questions

1. **Status `canceled` for runs aborted by a human.** Today `interrupted` describes only
   system-side aborts (reaper, dead man's switch). A cancel initiated by a human must
   not be classified as `interrupted` — ADR 0036 would otherwise start it again
   automatically. To be clarified, together with the cancel function (which does not exist today): a separate
   run status `canceled` in the state machine (ADR 0034) with the consequences: no
   `run_failed` alert, no auto-retry, counted as "had a run" for reconcile (ADR 0014).

   *Amendment proposed by ADR 0098 (pending the maintainer's decision):* a new terminal run
   status `canceled` (ADR 0034) answers this point — a human abort is no failure, carries no
   failure class, never alerts and is never retried.
