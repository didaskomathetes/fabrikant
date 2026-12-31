# ADR 0054: Per-run agent sandbox — one-shot CLI agents in a Docker container

> Originally written partly in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Under revision (2026-11-06) — the design of the mechanics is settled and implemented (opt-in);
still open are the sandbox image and the host execution of repo code (see "Open points").
Originally proposed under number 0052; renumbered because the number went to "Named connections" (ADR 0052).
Revised 2026-11-06: exchange via git bundles instead of a worktree mount.
Amendment 2026-11-25: shell steps that run repo code can run in the sandbox (`sandboxed: true`),
which resolves the open point "Repo code still runs on the host" (see the amendment below).
Amendment 2026-11-28: with `github_identity` the spec's helper wins over the worktree's copy; token exposure
stated as a consequence.
Amendment 2026-11-28: the packaged helper scripts are mounted read-only into the container.
Amendment 2026-11-28: repo-code checks of the bundled templates and of `pr_review` run sandboxed; references fixed 2026-12-02.
Amendment 2026-12-02: `github_identity` on an agent or sandboxed step needs the opt-in `allow_agent_token: true`
(breaking from 0.3.0); the 2026-11-28 warning becomes a validation error.
Amendment 2026-12-09: per-project `sandbox:` overrides — the image is chosen by operator-configured name (#163),
resource caps per project within deployment bounds.
Addition 2026-12-11 to that amendment: a per-step `image:` on shell and agent steps (agent images are
backend-specific); precedence step `image:` > `sandbox.image` > `FABRIKANT_SANDBOX_IMAGE`.
Amendment 2026-12-16: the result check accepts descent from caller-named anchors as well as from the base commit (#581); see the amendment below.
Amendment 2026-12-20: merges in the result are preserved as `MERGE_HEAD` for the next host commit (#832); see the amendment below.
Clarified 2026-12-24: after an agent timeout the sandbox still hands over its result, and the container is stopped before
the host reads it, as after a normal end (ADR 0082, #1077).
Addition 2026-12-28 to the same amendment: `sandbox.cpu_request` and `sandbox.memory_request` set the Kubernetes requests
of the project's sandbox pods; the limits are unchanged.
Amendment 2026-12-30: agent sessions get the remote default branch, as shell steps do; a ref without a visible merge-base
travels as one parentless commit; see the amendment below.
**Affects:** security (code execution, OWASP ASI05), one-shot CLI backends, deployment.
**Issue:** the per-run agent sandbox issue (replaces/refines the earlier "Worker Service + Per-Run Sandbox" issue).

## Context

An injected instruction gets the agent command **executed** — on the host.
The one-shot subprocess (claude-code/codex/copilot/opencode) runs with the rights of the
fabrikant operator, sees the whole file system and (without ADR 0051) the internet.
Prompt defense limits the probability, not the damage. The control
belongs in the execution layer: every agent run is an isolated container.

The first draft mounted the per-run worktree writable into the container. That has two
flaws: a worktree's `.git` file points to `<repo>/.git/worktrees/<id>` on the
host — the path does not exist in the container, so git does not work there. And the agent can
replace `/work/.git` with its own `.git` directory (e.g. `core.fsmonitor=<command>`);
the next `git status` by fabrikant on the host then runs the command with fabrikant's
rights. Mounting the main `.git` as well would give the agent the hooks and config of the real repo.

## Overview

The worktree is copied into the container as `base.bundle`, the agent works in its
own clone and returns a `result.bundle`, which Fabrikant checks before the
diff computed on the host is applied to the worktree via `git apply`.

```mermaid
sequenceDiagram
    autonumber
    participant W as Worktree (host)
    participant F as Fabrikant (host)
    participant C as Sandbox container (per run)

    F->>W: read worktree state (HEAD + uncommitted + untracked)
    F->>C: mount base.bundle as /in (read-only)
    C->>C: clone bundle to /work/repo
    C->>C: agent works (own git)
    C->>C: git add -A, commit, result.bundle to /out
    C-->>F: result.bundle
    F->>F: check: regular file, fsck, ancestry, no .git/symlinks/gitlinks, size limits
    F->>C: stop container (docker rm -f)
    F->>W: apply diff (computed on the host) via git apply
```

## Decision

With `FABRIKANT_SANDBOX=1`, `OneShotCliBackend.send_prompt` wraps the agent command in
`docker run` (`sandbox.py`):

- **Isolation:** own container per run (`fabrikant-agent-<sid>`, `--rm`, `--init`),
  `--network fabrikant-sandbox` (ADR 0051: `internal` — no direct internet access).
- **Hardening:** `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pull never`.
  Execution user = host uid:gid; **if fabrikant runs as root, an unprivileged user
  (10001:10001)** — without userns-remap, root in the container is root uid on the host. A different user
  via `FABRIKANT_SANDBOX_USER`.
- **Resource caps:** `--memory 4g` (= `--memory-swap`, no swap), `--cpus 2`, `--pids-limit 512`, tmpfs `/tmp` and `/home/agent` 256m each
  (this limits fork bombs / DoS against the host).
- **File system:** read-only root fs; tmpfs for `/tmp`, `/home/agent` (HOME) and the
  working clone `/work` (`exec`, `FABRIKANT_SANDBOX_WORK_SIZE`, default 2g — counts against `--memory`).
  **No mount of the worktree.**
- **Exchange via git:**
  0. *Precondition:* `directory` must be the root of a git worktree (otherwise the
     bundle would contain a parent repo and the patch would hit wrong paths) — otherwise the step fails.
  1. *In:* fabrikant writes the state of the worktree (HEAD + uncommitted + untracked
     changes, without ignored files) as a commit via a temporary index — index,
     HEAD and files of the worktree stay unchanged — and as a `git bundle` into a
     private temp directory. The bundle is mounted read-only as `/in/base.bundle`.
  2. *In the container:* the entrypoint (POSIX sh, needs git in the image) clones the bundle to
     `/work/repo`; the agent works there with its own full git. Then `git add -A`,
     commit, bundle to `/out/result.bundle` — `/out` is an empty exchange directory
     and the only writable mount. git output goes to stderr, stdout belongs to the
     agent (prompt via stdin, answer via stdout as without the sandbox).
  3. *Back:* fabrikant accepts the result only after a check: `result.bundle` must be a
     regular file (no symlink), `git fetch` with `fsckObjects`, the result must
     descend from the base commit or from an anchor the caller named (a host ref pinned at exchange
     start, #581), no path may have a `.git` component, no symlinks
     (mode 120000) and no gitlinks/submodules, bundle ≤ 512 MiB, patch ≤ 128 MiB. Before
     reading it, the container is stopped (`docker rm -f`). Then
     fabrikant applies the diff **computed on the host** via `git apply` (without external
     diff drivers/textconv). The worktree then looks as it would after an agent on the
     host that does not commit; the pipeline afterwards (scope guard, lint, tests, commit/push
     by fabrikant) stays unchanged. The result is also taken over on exit ≠ 0 (as before,
     changes of a failed agent are left in place); a rejected result makes the
     step fail.
- **Pushing from the container is not intended, but not prevented:** the exchange needs
  neither network nor token, and fabrikant pushes after the check steps. However, if the step has a
  `github_identity:` token and `github.com` is allowed (ADR 0051), the agent can push itself
  within the scope of that token. The boundary is the token scope, not the sandbox.
- **Env:** only the already scrubbed allowlist env (ADR 0050) as explicit
  `-e KEY` flags — without the value in argv (otherwise visible in `ps`/`docker inspect`); the value comes
  from the env of the docker CLI process, which additionally receives `DOCKER_*`/`XDG_RUNTIME_DIR` to find
  the daemon (they do not reach the container) — host path variables (HOME, PATH, XDG_*, TMPDIR, …) are
  stripped, container defaults (`HOME=/home/agent`, XDG_* below it) win
  (Docker: the last `-e` applies). Optional `HTTP(S)_PROXY` (ADR 0051) requires
  `fabrikant egress start`; without a running proxy, agent HTTP calls fail
  (fail-closed, no data exfiltration). Together with the proxy, the container receives
  `NO_PROXY` (`localhost,127.0.0.1,::1`) and the lowercase variants
  `http_proxy`/`https_proxy`/`no_proxy` (curl/wget only read the lowercase ones):
  loopback traffic deliberately bypasses the proxy — it stays container-local and
  has no egress effect.
- **Cancel:** `cancel()` additionally calls `docker rm -f` — a `killpg` on the
  docker CLI process group does not end the running image — and discards the result.

## Consequences

- A compromised agent can write neither host files nor the `.git` of the host repo;
  what it delivers is a checked diff in the worktree. Egress is limited to the
  allowlist.
- The agent's own commits are collapsed into worktree changes (commit messages
  are lost); committing is done by fabrikant as before.
- Every agent step clones the state anew: dependency caches in the container are cold
  (slower `uv sync` or similar); with large repos the bundle costs time and space.
- Steps with `github_identity:` still give the container the token of their role (a deliberate
  hand-over, ADR 0050) — the agent reaches `github.com` through the proxy.
- Docker becomes required for agent operation (previously only optional). The
  sandbox image (`FABRIKANT_SANDBOX_IMAGE`, default `fabrikant/agent-sandbox:latest`)
  must contain the agent CLI and git — building the image is a mandatory part of deployment.
- `FABRIKANT_SANDBOX` stays opt-in (default off).

## Residual risk

- **Shared kernel:** container isolation without userns-remap/gVisor; a kernel escape
  remains possible.
- **The result is the entry point into host execution:** Makefile, `conftest.py`, hooks,
  `.github/workflows/*` from the accepted diff later run with host rights or in CI
  (see "Open points"). Changes to such files belong in human review.
- **Lateral reachability (L2):** parallel runs share the network `fabrikant-sandbox` and can
  reach each other sideways; no isolation between runs of the same user.
- **Disk usage on the host:** `/out` is a bind mount without a quota; the size check only applies
  after the run. Operate it on its own file system/quota.
- **The bundle contains the whole history** (including long deleted files/secrets in old
  commits). For sensitive repos a shallow bundle as a follow-up.

## Open points (reason for "Under revision")

- **Sandbox image:** `Dockerfile` + `fabrikant sandbox build-image` are still missing; without an image
  the sandbox cannot be used.
- ~~**Repo code still runs on the host:** lint and test steps after the agent execute code
  from the repo on the host (`make lint`, `conftest.py`, build scripts) — including what
  the agent wrote. A tight boundary needs these steps in the sandbox as well.~~
  Resolved by the amendment of 2026-11-25 (`sandboxed: true` on shell steps).
- **Caches:** one cache volume per project (not the host home) against cold caches.
- **Several agent steps per run** (e.g. `pr-reply`): they work (every step clones the
  current worktree state), but cost one exchange per step.

## Amendment 2026-11-25: shell steps in the sandbox

**Decision:** a shell step can opt into the sandbox with `sandboxed: true`. With `FABRIKANT_SANDBOX` on,
`sandbox.run_shell` runs the command in the same per-run container and over the same exchange as an agent
(bundle in, checked result bundle back); without it the step runs on the host as before. Specs mark every
step that executes repo code (lint, tests, coverage) this way, so code the agent wrote never runs on the
host.

What the container gets, beyond the agent case:

- **The remote default branch** (`origin/HEAD`, else `origin/main|master`) in the bundle, under the same
  ref name, so diff-based scripts (`--base origin/main`) work in the clone. Since 2026-12-30 agent sessions get it
  too (see the amendment below).
- **fabrikant's `scripts/`** (`FABRIKANT_HOME/scripts`) mounted read-only at its host path: specs call
  helpers as `{fabrikant_home}/scripts/…`, and the path must exist in the container too. Spec helpers
  named literally in `cmd` are mounted the same way; substituted context values never add mounts, and
  paths containing `..` are not resolved. In a sandboxed step **without** `github_identity`, a
  `scripts/…` path the worktree has itself stays relative (the worktree's copy runs). On the host, and
  whenever the step has a token, the spec directory's helper wins over a same-named script of the
  PR under test.
- **Env:** the scrubbed agent env (ADR 0050) plus the step's `env:`; with `github_identity` only that
  role's token (`GH_TOKEN`/`GITHUB_TOKEN`), never the rest of the identity env.
- **`/tmp` executable** (tmpfs `rw,exec`): test runners and build tools put executables there.

The command runs in the step's subdirectory of the clone (`workdir` may be below the worktree root).
A timeout of such a shell step stops the container and discards the exchange (agent steps: ADR 0082). A rejected
or missing result bundle fails the step as `environment`, whatever the command's exit code: the entrypoint keeps a failing command's code
even when the export fails, so only the bundle tells a red test from a broken exchange.

**Consequences:** steps that need the network (package installs) go through the egress allowlist like
agents. Steps that must post to GitHub or reach host services (e.g. a SonarQube upload) stay on the host
and only read the sandboxed step's output as data. Validation rejects `sandboxed` on other step types, so
the key can no longer be accepted and silently ignored.

- **Token exposure:** with `github_identity`, repo code run by the step (build files, tests, scripts that
  exist only in the worktree) can read that role's token inside the container. The egress allowlist
  (ADR 0051) does not protect the token, because GitHub is always reachable. Steps that run untrusted
  code should have no identity, or a least-privilege token.

## Amendment 2026-11-28: warning for `github_identity` on agent and sandboxed steps

`fabrikant validate` and spec loading warn when an agent step, or a shell step with `sandboxed: true`, sets
`github_identity`: the agent or step can read that token and send it anywhere on GitHub. It is a warning, not an
error, so existing specs keep working. Spec authors should limit the token's permissions, or make the GitHub
calls in a separate shell step.

## Amendment 2026-11-28: packaged helper scripts

fabrikant's helper scripts ship inside the package (`fabrikant/scripts/`, variable
`{fabrikant_scripts}`). That directory is mounted read-only at the same path into the agent container,
so prompts and commands that call a helper work there with an installed wheel as well as in a checkout.
This is a second exception, besides the git exchange, to "the container does not see the host". It
holds only code that ships with fabrikant: no configuration, state or secrets.

## Amendment 2026-11-28: repo-code checks run sandboxed

**Decision:** the bundled templates mark every step that runs repo code as sandboxed (`develop`, `hotfix`,
`dogfood`, `docs`: lint, test, docs check). `pr_review` gets `fix_checks_sandboxed: true`, which runs the
`fix_checks` through the shell step's sandbox path (`sandbox.run_shell`); `develop` and `hotfix` set it.

These containers get no GitHub identity: `pr_review` hands none to the checks, and a shell step's container
never takes GitHub token variables from the agent env allowlist (including `FABRIKANT_AGENT_ENV_EXTRA`).

**Consequences:** with `FABRIKANT_SANDBOX` on, the sandbox image must provide the project's tools, and
installs go through the egress allowlist. With the sandbox off, the commands run on the host as before and a
warning is logged; there is no fail-closed mode.

## Amendment 2026-12-02: `allow_agent_token` opt-in for `github_identity` on agent and sandboxed steps

**Decision:** from 0.3.0, an agent step, or a shell step with `sandboxed: true`, that sets `github_identity` is a
validation error unless it also sets `allow_agent_token: true`. The opt-in makes the deliberate hand-over of the
role token to code that runs in the sandbox explicit. Without it, `fabrikant validate` and spec loading fail with a
message naming the step and the alternatives: drop the identity, or move the GitHub calls into a separate,
non-sandboxed shell step.

This replaces the 2026-11-28 warning for the affected step types. Bundled templates and relay-generated loops that
genuinely need the token in the sandbox set the opt-in; the rest move their GitHub calls into non-sandboxed steps
(the prerequisite in #49).

**Consequences:** breaking for specs that set `github_identity` on an agent or sandboxed step without the opt-in.
The token exposure stated in the 2026-11-25 amendment becomes a hard gate instead of a warning.

## Amendment 2026-12-09: Per-project sandbox overrides — image names and resource caps

**Decision:** a project spec may override the sandbox execution settings for its sandboxed steps
through a `sandbox:` block: `image` — the **name** of an operator-configured image, never an image
reference — and the resource caps `memory` and `cpus`. The deployment maps names to references
(ideally pinned by digest) with one environment variable per name
(`FABRIKANT_SANDBOX_IMAGE_<NAME>`); an unknown name is a spec validation error where the sandbox is
enabled (a warning elsewhere, since the image is never used there); a run fails closed either way, and
nothing from the spec reaches the Docker or Kubernetes runtime unresolved. The deployment keeps the defaults
(`FABRIKANT_SANDBOX_IMAGE`, `FABRIKANT_SANDBOX_MEMORY`, `FABRIKANT_SANDBOX_CPUS`) for every project
and step without overrides, and may bound the overrides (ceiling, follow-up #414).

**Why names, not references:** a spec can live in a target repository (ADR 0047); a raw reference
from there would let that repository choose the code that runs with the installation's pull
credentials. This is the image design decided in #163 (2026-11-30): the choice of image stays with
the operator. Resource caps are limits, not code selection — a project may raise them within the
deployment's bounds; everything else stays as the deployment configured it.

**Consequences:** per-project images are an operator concern: the image must be built and its
reference configured in the deployment (`FABRIKANT_SANDBOX_IMAGE_<NAME>`). The Docker runtime starts
containers with `--pull never`, so a configured reference must already be present on the host — an
operator pull step is open (#163). Caps without a deployment-set ceiling can exceed machine
capacity; the sanity check and optional LimitRange are follow-ups (#414). For measurements,
history and golden-run evaluation the resolved image must be recorded per run — follow-up issue.

### Addition 2026-12-11: per-step `image:` (#163)

**Decision:** a shell or agent step may name its own image with `image: <name>`, from the same
operator-configured names (`FABRIKANT_SANDBOX_IMAGE_<NAME>`) as `sandbox.image`.

- **Agent steps too, not only shell steps.** An agent step needs an image specific to its agent
  backend; installing several agent backends into one image makes no sense. An image for an agent step
  must contain that agent's CLI. Images carry tools, never credentials: credentials reach the step at
  run time through the agent env allowlist (ADR 0050).
- **Precedence:** the most specific level wins. Every level only names an operator-configured image,
  so the trust model above is unchanged; existing specs without `image:` are unaffected.

  | Level | Set by | Applies to |
  |---|---|---|
  | step `image:` | spec (name only) | that step's executions |
  | project `sandbox.image` | spec (name only) | every isolated step of the project without its own `image:` |
  | `FABRIKANT_SANDBOX_IMAGE` | operator | everything else |

- **Interim mapping (decided 2026-12-13).** The name-to-reference mapping through one
  `FABRIKANT_SANDBOX_IMAGE_<NAME>` per name is interim. An explicit stack table in the installation config,
  mapping names directly to digest-pinned references with exact lookups, replaces it (#479). The
  environment variables are removed with 1.0.0. The spec syntax (`image: <name>`, `sandbox.image`) stays
  compatible. How the installation default fits into the table is decided there.

- **Only where the step runs isolated.** A shell step needs `sandboxed: true`; an agent step a backend
  (its legacy `cmd` runs on the host). With the sandbox on, an unconfigured name or `image:` on a shell
  step that runs on the host is a validation error; with the sandbox off, or for an agent step that may
  run its legacy `cmd`, it is a warning (the run log notes an ignored image).

### Addition 2026-12-28: Kubernetes requests (`cpu_request`, `memory_request`)

**Decision:** the `sandbox:` block of a project spec may also set the Kubernetes requests of its sandbox pods:
`cpu_request` and `memory_request`. Without them the pods keep the previous requests (`100m`, `128Mi`).

- **Why:** the scheduler places pods by their requests, not by their limits or real use. With the small fixed
  requests, a node that already runs several agents still looks almost empty, so more pods land on it than it has
  computing power for, and all of them slow down. How much a step needs depends on the project, so the project sets it.
- **Trust:** as with `memory` and `cpus`, these are amounts, not code selection. A request must not exceed its limit;
  validation rejects a request above the spec's own limit or, where the Kubernetes sandbox is enabled, above the
  deployment's.
- **Docker:** the runtime has no requests and ignores both values.

**Consequences:** a request reserves node capacity even while the step does not use it. A pod whose request fits on no
node stays pending until the startup timeout. There is no deployment-set ceiling for requests yet, as for the limits
(#414).

## Amendment 2026-12-16: anchors for the result check (#581)

**Problem.** Since the shallow exchange (#148) the base commit is parentless (or grafted onto the
merge-base with the step's refs). A step whose prompt checks out *another* branch in the container —
the PR branch of a reply loop, a fresh `origin/main` — produces a result whose history contains that
branch's commits, not the base. The result check rejected such legal results as "does not descend from
the base commit" and the step retried from scratch (#581).

**Rule.** The result must descend from the base commit **or** from an anchor the caller named. Anchors
are host refs the caller passes to `prepare_exchange(result_refs=...)`; the host resolves them to
commits at exchange start (before the container runs) and pins them in the exchange. Refs the host does
not know are skipped. Without an anchor the base alone applies, as before. Agent steps name anchors with
`result_branches:` (templated branch names → `refs/remotes/origin/<name>`).

**Security invariant.** Unchanged: the host computes the diff from the base to the result tree and
applies only that; entry requires a history containing a host-pinned commit. Amended, rebased or forged
histories and results on other branches are rejected (retryable). The `.git`-path, symlink, gitlink and
size checks are unchanged.

**Why this is not a trust relaxation.** Anchors are resolved on the host from refs it already has,
before the container runs; the agent cannot name its own anchor. The result's content is still only the
host-computed diff, so an anchor widens *which ancestry* is accepted, never *what* is applied.

## Amendment 2026-12-20: preserve result merges (#832)

**Problem.** Applying only the result diff flattened a merge the agent made in the container (for
example a `reply-pr` round merging the published default branch into its PR branch) into worktree
changes. The next `git` step then committed them as one ordinary commit, so the push policy saw the
default branch's changes (e.g. a protected workflow change) as the run's own change and included them
in a `git_push` request's patch.

**Decision.** After applying the result diff, the host records the result's merge parents in
`MERGE_HEAD`: it walks the first-parent chain through the result commits above the exchange base and
anchors and collects their non-first parents, dropping the synthetic base, duplicates and parents
already contained in the host `HEAD`. The next `git` commit creates a merge commit with those parents,
so the push policy's existing own-base model treats published merged commits as `merged` and keeps
their changes out of the run's patch. Unpublished merge parents are not published commits: their
changes stay part of the run's own net change and protected-path checks apply as before. Ordinary
agent commits are still squashed; the content checks and host-computed diff are unchanged.

## Amendment 2026-12-30: agent sessions get the default branch

**Problem.** Only sandboxed shell steps got the remote default branch in the bundle. In an agent session, the
repository's own diff-based checks and agent hooks (`git merge-base origin/main HEAD`) failed with exit 128, so the
agent spent its time on an error it had not caused.

**Decision.** Agent sessions get the same ref as shell steps, grafted above the merge-base (#148). The commits between
the merge-base and the two tips therefore travel into the container, including files added and deleted again in that
range; the history below still stays on the host. A ref without a visible merge-base (unrelated histories, or a shallow
clone that cuts it off) travels as one parentless commit of its tree, for shell steps too: before, it travelled with its
whole history, which failed in a shallow clone.

The exchange remembers which host commit the rebuilt tip stands for: when the agent merges that tip or fast-forwards to
it, `MERGE_HEAD` gets the published commit, so the rule from #832 holds. This covers the tip only: a merge of an older
commit of the ref (`origin/main~1`), or one that reaches the branch through a side branch, is still flattened. The
result checks are unchanged.

**Consequence.** The container's `origin/main` is not the published commit, and the branch the session starts on is
rebuilt too. On that branch the ref must be used as it is: a freshly fetched default branch shares no history with it, so
`git merge-base` and `git merge` fail. A prompt that checks out the real PR branch must do the opposite and fetch the
default branch before diffing against it or merging it. An unforced fetch into the ref is rejected
(`+main:refs/remotes/origin/main` works, as does the default refspec of a configured remote).
