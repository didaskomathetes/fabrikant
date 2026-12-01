# ADR 0076: Code host and issue host are two ports; every feature, relay included, works on GitHub and GitLab

**Status:** Proposed (2026-12-01)
**Affects:** ADR 0062 (hosting provider), ADR 0063 (provider registry), ADR 0037 (relay tasks), ADR 0010 (dual
identity), ADR 0059 (escalation), ADR 0069 (plugin contract). None of them is edited here; see "Follow-up
amendments".

## Context

ADR 0062 introduced one `Provider` port and left the migration of the remaining direct GitHub calls "incremental".
GitLab is listed as supported, but until now only parts worked:

- `on_issue`, `on_pr` and the retry reload read GitHub's payload, so they did not work on GitLab (fixed in #195
  and #196);
- comments and labels for a merge request number address the *issue* with that number (GitHub shares one number
  space, GitLab does not);
- `pr-status.py` (review posting, escalation, merge checks) only drives the `gh` CLI;
- relay talks to `api.github.com`, GraphQL and `github.com` URLs directly and never supported GitLab.

Unit tests did not notice, because their fakes repeat what the author believes a host sends.

The maintainer's requirement: relay works with code hosts and issue hosts, through ports, reliably; fabrikant
supports GitHub and GitLab.

## Decision

### 1. Two ports

| Port | Owns |
|---|---|
| `CodeHost` | repository and web URLs, git credentials, files and refs at a revision, branches, pull/merge requests (including *their* comments, labels, reviews and diffs), commit identity, API commits |
| `IssueHost` | issues, their comments and labels, who authorized a brief (below), dependencies, the identity behind a token |

A change request and an issue are different things, even where a host numbers them together. No caller passes a
change request number to the issue host.

GitHub and GitLab each provide both ports. A project selects them separately and by default uses its code host as
issue host:

```yaml
hosting: gitlab                 # code host (existing field)
issues:                         # optional: only when issues live elsewhere
  hosting: github
  repo: owner/tracker
```

### 2. Only adapters know a host

The core and relay import the ports and the normalized types, never an adapter, a host API, a host URL or a host
CLI. Normalized types carry every field a caller reads; `.raw` is read only inside adapters. The import boundary
test enforces this. `gitops` helpers that call GitHub move behind the GitHub adapter. `pr-status.py` keeps its
command line (specs call it) and uses the ports.

### 3. Capabilities are declared and checked early

An adapter declares what it cannot do (for example issue dependencies or signed API commits). A spec that needs a
missing capability fails when it is loaded, with the reason, not in the middle of a run.

### 4. The relay authorization gate fails closed

ADR 0037 decision 7 stays: the opt-in label was set by an `allowed` login, and the current body comes from an
`allowed` login. The issue host answers this as one question and returns *unknown* when it cannot prove either
part. Unknown means not authorized. An adapter that cannot prove it does not offer relay.

### 5. Reliability: one contract, run against real hosts

- Each port has one contract test suite that every adapter passes.
- GitLab runs it against a throwaway GitLab CE in CI; the release workflow publishes nothing unless it passes.
- GitHub runs it against a stub in CI and against a real test repository before a release (needs a token; see
  open questions).
- A host is documented as supporting a feature only when the contract suite covers that feature.

### 6. Plugin providers (ADR 0063, ADR 0069)

The registry registers a provider per port. A provider written against today's single `Provider` keeps loading
through a shim that serves both ports from it; the shim does not offer relay.

## Stages

1. **Verify the unknowns** against a real GitLab, before designing around them:
   - authorship and time of description edits (label events have an API; description edits, as far as known,
     appear only as system notes);
   - whether refs outside `refs/heads` and `refs/tags` can be pushed (relay's `git-ref` archive).
2. Ports and normalized types; move the existing callers; fix the shared-number-space calls.
3. `pr-status.py` and escalation on the ports.
4. Relay on the ports, GitHub behaviour unchanged.
5. Relay on GitLab, only if stage 1 shows that the authorization gate can be proven.

## Alternatives (rejected)

- **Keep one `Provider` port and add the missing operations.** It cannot express issues and code on different
  hosts, and it keeps inviting issue calls with change request numbers.
- **A separate relay host interface next to `Provider`.** Two abstractions over the same hosts drift apart.
- **Trust the label alone on hosts without edit authorship.** Anyone who may edit an issue could then change the
  instructions of an agent with a shell.

## Consequences

- (+) GitHub and GitLab behave the same where the contract says so, and the differences are visible at load time.
- (+) Further issue trackers need only an `IssueHost`.
- (−) A large refactoring of steps, triggers, relay and scripts.
- (−) CI starts a GitLab (about 4 GB, several minutes).
- (−) If GitLab cannot prove who edited a description, relay stays unavailable there until another gate is decided.

## Follow-up amendments (need maintainer approval)

ADR 0062 (split port, GitLab gaps), ADR 0063 (registry per port), ADR 0037 (host-neutral authorization, links and
archive).

## Open questions

1. How GitHub contract tests get a token and a throwaway repository before a release.
2. Whether self-hosted GitLab over plain http or with a private CA must be supported (today: `https://<host>`).
3. Which GitLab versions are tested and therefore guaranteed.
