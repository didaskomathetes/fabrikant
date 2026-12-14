# ADR 0076: Code host and issue host are two ports; features work on GitHub and GitLab or declare the gap

**Status:** Accepted (2026-12-02); stage 1 results recorded 2026-12-04 (custom refs work; description edits leave an authored system note; gate open in #325)
**Affects:** ADR 0062 (hosting provider), ADR 0063 (provider registry), ADR 0037 (relay tasks), ADR 0010 (dual
identity), ADR 0059 (escalation), ADR 0069 (plugin contract). None of them is edited here; see "Follow-up
amendments".

## Context

ADR 0062 introduced one `Provider` port and left the migration of the remaining direct GitHub calls "incremental".
GitLab is listed as supported, but until now only parts worked:

- `on_issue`, `on_pr` and the retry reload read GitHub's payload, so they did not work on GitLab (fixed in #195
  and #196);
- comments and labels of a merge request addressed the *issue* with that number (GitHub shares one number space,
  GitLab does not). The `pr` step (#201) and escalation (#215) now use the change request operations; the default
  of those operations in `Provider` still calls the issue operation, which is right only with one number space;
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
change request number to the issue host. Only the compatibility adapter (decision 6) may still do so, for old
providers that cannot tell the two apart.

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
CLI. Normalized types carry every field a caller reads, and adapters raise the ports' errors (not found, conflict,
refused, not supported); the core reads neither `.raw` nor HTTP status codes. The import boundary test is extended
to the hosting adapters, which are then registered by name and loaded lazily, and a further check forbids `.raw`
reads outside the adapters, the compatibility adapter included. `gitops` helpers that call GitHub move behind the
GitHub adapter. `pr-status.py` keeps its command line (specs call it); stage 3 decides how it reaches the ports,
since today it needs only `python3` and `gh`, also inside the sandbox.

### 3. Capabilities are interfaces, checked early

`CodeHost` and `IssueHost` are abstract base classes without behaviour. Other ports in fabrikant are structural
protocols; the hosting ports are nominal because third parties implement them and fabrikant promises to keep those
implementations working. An optional group of operations is an interface of its own, per port, named after the
feature a spec opts into (for example `IssueDependencies`, `BranchUpdate`, `Reviews`). Adapters inherit only from
interfaces; code shared between hosting adapters is held, not inherited.

An adapter class names the interfaces it implements and is registered as a class. Registration fails if a method
is missing, so the loader can read what an adapter implements without building it.

A spec whose steps or triggers need an interface the selected adapter lacks fails when it is loaded, with the
reason, if the spec names the host; otherwise it fails when the step starts, before it changes anything. Limits
that depend on the server (GitLab version, restricted instances) still raise `HostingNotSupported` at run time.

Once an interface is exported from `fabrikant.sdk`, it gains no operation and no parameter that the core passes: a
new operation is a new interface. `docs/public-contract.json` lists each operation of an exported interface as
required, so `contract.py` reports an addition as breaking.

### 4. The relay authorization gate fails closed

ADR 0037 decision 7 stays: the opt-in label was set by an `allowed` login, and the current body comes from an
`allowed` login. The issue host answers this as one question and returns *unknown* when it cannot prove either
part. Unknown means not authorized. An adapter that cannot prove it does not offer relay.

### 5. Reliability: one contract, run against real hosts

- Each interface has one contract test suite that every built-in adapter passes. Plugins can run it once it is
  exported.
- GitLab runs it in the existing GitLab CE job, which already gates releases.
- GitHub runs it against a stub in CI and against a real test repository before a release (needs a token; see
  open questions).
- A host is documented as supporting a feature only when the contract suite covers that feature.

### 6. Plugin providers (ADR 0063, ADR 0069) keep working

The registry registers adapters per port. `register_provider`, the `fabrikant.hosting_provider` entry-point group
and the factory signature `(repo, spec, role)` keep working. Everything registered through them is a provider
written against `Provider` as released before the ports. A compatibility adapter holds it and implements both
ports for it. That covers subclasses of `Provider` and `BaseProvider` and, deprecated in the release after 0.2.2,
objects with the same methods. Subclasses of `GitHubProvider` and `GitLabProvider` are not covered, and the
CHANGELOG says so. New adapters register through new functions and entry-point groups. `BaseProvider` is
deprecated, with a logged warning, once the interfaces exist. It is removed together with the compatibility
adapter, no earlier than the second minor release after that, as announced in the CHANGELOG.

- This refactoring does not stop a spec that works with such a provider, apart from the rule on unknown fields
  below. No caller starts to require an operation new to the ports where it did not need one before. Where the core
  did without such an operation, the compatibility adapter answers as the core does today (for example: no git
  credentials, git uses its own configuration). A security fix may require a break; it is listed in the CHANGELOG
  and reported at run time. This is not yet semantic versioning.
- The compatibility adapter declares every interface that corresponds to an operation of `Provider`. An operation
  the old provider lacks raises `HostingNotSupported` when called, as today. A feature that needs an operation new
  to the ports is reported missing when the spec loads.
- The compatibility adapter maps what the core reads from such a provider today into the ports' types and errors:
  every `.raw` key the core reads, `urllib.error.HTTPError` status codes and the defaults of `Provider`. A test
  pins the list. A provider that sets them behaves as before. Comments are read from `Comment.body` and
  `Comment.url`.
- Change request labels and comments use the old provider's `add_pr_labels`, `remove_pr_label`,
  `create_pr_comment` and `list_pr_comments` if it has them, else its issue operation with the same number, as
  today. On a host with separate number spaces that addresses the wrong item; `docs/plugins.md` says so.
- Relay and `pr-status.py` do not use a provider served by the compatibility adapter. Where they use GitHub today
  regardless of `hosting:`, they keep doing so until stage 3, and log once that they do.
- The compatibility adapter serves code and issues from the same repository, never an issue host configured
  separately under `issues:`. It does not offer relay.

Fields added to normalized types are keyword-only and have defaults, so adapters that construct them keep working.
A new field that the core cannot derive defaults to *unknown*, never to a value that grants trust. Where a feature
depends on it, fabrikant says which provider does not report which field and what to do. It never silently does
less. This also applies to security fixes: `on_pr` and retries skip a pull request whose `from_fork` is unknown
unless the trigger accepts forks, and the log says so.

The ports, their normalized types and errors, and the registration functions are exported from `fabrikant.sdk`,
and thereby follow semantic versioning, once stage 2 has settled their shape.

`tests/test_third_party_provider.py` (#208, #220) covers these promises. Its provider classes, and the behaviour
they show through steps, triggers, retries and registration, are not adapted when the ports change. The harness
may follow internal renames, and assertions on the compatibility adapter's own type may follow its replacement. It
grows with each promise.

## Stages

1. **Verify the unknowns** against a real GitLab, before designing around them:
   - authorship and time of description edits (label events have an API; description edits, as far as known,
     appear only as system notes);
   - whether refs outside `refs/heads` and `refs/tags` can be pushed (relay's `git-ref` archive).
2. Ports and normalized types; move the existing callers; fix the shared-number-space calls; export the plugin
   API. The third-party provider test already exists and must keep passing.
3. `pr-status.py` (how it reaches the ports) and escalation on the ports.
4. Relay on the ports, GitHub behaviour unchanged.
5. Relay on GitLab, only if stage 1 shows that the authorization gate can be proven.

### Stage 1 results (2026-12-04)

Checked in the GitLab CE integration job (#227, `tests/test_gitlab_integration.py`, the pinned image of
`scripts/gitlab-test-server.sh`):

- **Custom refs:** a push to `refs/fabrikant/relay/<N>/audit-<k>` is accepted, and `git ls-remote` serves it back.
  The REST API reads only branches and tags, so tools check such refs over git. Relay's `git-ref` archive works.
- **Description edits:** an edit by a second user (Developer) creates exactly one system note
  `changed the description` that names that user and a time. The note carries no text or version of the body.
  Whether that proves the *current* body comes from an `allowed` login is open (#325); until it is decided, stage 5
  does not start.

## Alternatives (rejected)

- **Keep one `Provider` port and add the missing operations.** It cannot express issues and code on different
  hosts, and it keeps inviting issue calls with change request numbers.
- **A separate relay host interface next to `Provider`.** Two abstractions over the same hosts drift apart.
- **Trust the label alone on hosts without edit authorship.** Anyone who may edit an issue could then change the
  instructions of an agent with a shell.
- **Structural ports (`typing.Protocol`) like `RunLauncher`, `SandboxRuntime` and `AgentBackend`.** They accept any
  object with matching names, and a runtime check cannot tell which optional groups an adapter means to implement.

## Consequences

- (+) GitHub and GitLab behave the same where the contract says so, and the differences are visible at load time.
- (+) Further issue trackers need only an `IssueHost`.
- (+) A missing method fails when an adapter is registered, not in the middle of a run.
- (−) A large refactoring of steps, triggers, relay and scripts.
- (−) The compatibility adapter is code to maintain, and the exported interfaces become a compatibility promise
  that only grows by new interfaces.
- (−) If GitLab cannot prove who edited a description, relay stays unavailable there until another gate is decided.

## Follow-up amendments (need maintainer approval)

ADR 0062 (split port, GitLab gaps; "structural (duck-typed)" no longer holds), ADR 0063 (registry per port,
`BaseProvider` deprecated; its future `IssueTracker` becomes `IssueHost`), ADR 0037 (host-neutral authorization,
links and archive), ADR 0069 (hosting ports in `fabrikant.sdk`), and `docs/plugins.md`. ADR 0010 and ADR 0059 need
no change.

## Open questions

1. How GitHub contract tests get a token and a throwaway repository before a release.
2. Whether self-hosted GitLab with a private CA must be supported (today: `https://<host>`; the API URL can be
   overridden with `gitlab_base_url`, including plain http).
3. Which GitLab versions are tested and therefore guaranteed.
4. Whether description-edit notes are enough for the relay authorization gate on GitLab (#325).
