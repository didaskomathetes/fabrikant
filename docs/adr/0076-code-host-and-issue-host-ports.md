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

### 6. Plugin providers (ADR 0063, ADR 0069) keep working

The registry registers a provider per port. The `fabrikant.hosting_provider` entry-point group, `register_provider`
and the factory signature `(repo, spec, role)` keep working for a provider written against today's single
`Provider`. A shim serves both ports from it:

- Every spec that works with such a provider today keeps working, within the rule on unknown fields below. No caller starts to require an operation that
  only the new ports have where it did not need one before.
- A feature that needs an operation new to the ports is a missing capability and fails when the spec is loaded
  (decision 3). An operation of today's `Provider` that the adapter does not implement still raises
  `HostingNotSupported` when it is called, because the adapter declares nothing about it.
- Comments and labels of a change request go to the same number through the issue operations, as today. An
  adapter for a host with separate number spaces declares that; the shim then reports them as missing instead of
  writing to the issue with that number.
- The shim serves one repository. It never serves an issue host configured separately under `issues:`.
- The shim does not offer relay.

Fields added to normalized types have defaults, so adapters that construct them keep working. A new field that the
core cannot derive defaults to *unknown*, never to a value that grants trust. Where a feature depends on it,
fabrikant says which provider does not report which field and what to do. It never silently does less. This also
applies to security fixes: `PullRequest.from_fork` left unknown is not processed unless the trigger accepts forks,
and the log says so.

The ports, base classes and normalized types are exported from `fabrikant.sdk`, and thereby follow semantic
versioning, once stage 2 has settled their shape.

A test with a minimal third-party provider, written against today's `Provider` API only, covers these promises.
It registers through both `register_provider` and the entry point, and it is not adapted when the ports change.

## Stages

1. **Verify the unknowns** against a real GitLab, before designing around them:
   - authorship and time of description edits (label events have an API; description edits, as far as known,
     appear only as system notes);
   - whether refs outside `refs/heads` and `refs/tags` can be pushed (relay's `git-ref` archive).
2. First the third-party provider test (decision 6), passing against today's code. Then ports and normalized
   types; move the existing callers; fix the shared-number-space calls; export the plugin API.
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
- (−) The shim is code to maintain, and the exported ports become a compatibility promise.
- (−) CI starts a GitLab (about 4 GB, several minutes).
- (−) If GitLab cannot prove who edited a description, relay stays unavailable there until another gate is decided.

## Follow-up amendments (need maintainer approval)

ADR 0062 (split port, GitLab gaps), ADR 0063 (registry per port), ADR 0037 (host-neutral authorization, links and
archive), ADR 0069 (hosting ports in `fabrikant.sdk`).

## Open questions

1. How GitHub contract tests get a token and a throwaway repository before a release.
2. Whether self-hosted GitLab over plain http or with a private CA must be supported (today: `https://<host>`).
3. Which GitLab versions are tested and therefore guaranteed.
