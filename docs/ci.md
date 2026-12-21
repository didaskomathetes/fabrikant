<sub>📚 [Docs](README.md) › [Contribute](README.md#-contribute)</sub>

# CI

Workflow: `.github/workflows/fabrikant-ci.yml` (GitHub only reads workflows from there). Jobs: `test`, `postgres`,
`sandbox`, `kubernetes`, `gitlab`, `browser`, `package`, `classifier`; tag releases use `release.yml` ([releasing.md](releasing.md)), which runs all of these jobs on the tagged commit before
publishing. The workflow runs on pull requests and pushes to `main`
with Python 3.12, a uv cache keyed on `uv.lock`, actions pinned by commit SHA and `contents: read` permissions.
Jobs run in the repository root (no `working-directory`).

The separate [agent sandbox image workflow](../.github/workflows/agent-sandbox-images.yml) runs on PRs that change
either agent sandbox build context or the workflow itself. It builds the production base image, runs its default
command to check Git and the bundled agent CLIs, then builds the Godot image from that same local base and runs
its default command. Both smoke tests run without network access or provider credentials. Run the workflow manually
to recheck the pinned inputs without publishing an image.

## Jobs

- `test`: `uv sync --frozen`, then workflow lint (`actionlint` with `shellcheck`, all workflows), `scripts/lint.sh`
  (ruff check + format, pyright, bandit from severity medium), JS lint (Biome, `biome.json`:
  `src/fabrikant/web/**/*.js` except `vendor/`; errors block, warnings don't), a dependency audit
  (`pip-audit` against the locked environment), `fabrikant validate --offline projects/*.fabrikant.yaml`
  (specs incl. vars/templates, without the host-dependent `root` check) and
  `pytest -m "not browser and not perf" -n auto --dist worksteal` (parallel via pytest-xdist, with `--cov=fabrikant`;
  coverage gate `fail_under = 90` in `pyproject.toml`; `worksteal` lets an idle worker take queued tests from a busy
  one, so a few slow tests at the end do not stretch the run). Finally `pytest -m perf` runs serially, because
  wall-clock budgets don't tolerate CPU contention from parallel workers.
- `postgres`: `pytest -m "not browser and not perf" -n auto --dist worksteal` against a PostgreSQL service container
  (`FABRIKANT_TEST_DB_URL`, see [development.md](development.md#run-store-in-tests)).
- `browser`: `playwright install --with-deps chromium` (browser **and** system libraries), then
  `pytest -m "browser and not perf" -n 4 --dist worksteal` (collection fails for a test that is
  both `browser` and `perf`). Writes `coverage-js.lcov` (JavaScript coverage of the UI, merged from the
  workers; `scripts/sonar-scan.sh` reads it). Blocking (no `continue-on-error`).
- `classifier`: the `llm-guard` detector with the extra `injection-llm-guard` and the real model
  (`pytest -m classifier`). torch comes from PyTorch's CPU index, the rest at the locked versions; the model (about
  0.7 GB) is cached. Elsewhere the tests are skipped unless `FABRIKANT_TEST_CLASSIFIER` is set.
- `sandbox`: integration tests with a real agent container (`pytest -m docker`). It builds the tiny image from
  `tests/sandbox_stub/` (git plus stand-in agent CLIs), so it needs no tokens, model or network at test time.
  Elsewhere these tests are skipped unless `FABRIKANT_TEST_SANDBOX_IMAGE` names that image. Among them: the
  sandbox runtime contract suite (`tests/test_sandbox_runtime_contract.py`) and the bundled `develop` loop end to end
  with a stand-in agent (`tests/test_develop_runtimes_e2e.py`); the `test` job runs both on the host (ADR 0075).
- `kubernetes`: the same contract suite, the `develop` loop and the credential checks (`pytest -m k8s`) with the
  Kubernetes sandbox runtime on a throwaway kind cluster (`scripts/kind-cluster.sh`): Calico enforces
  NetworkPolicies, and the test namespaces enforce the `restricted` Pod Security Standard. The step namespace chart
  (`deploy/helm/fabrikant-steps`) isolates the execution pods; `helm test` and `tests/test_k8s_isolation_cluster.py`
  prove it from inside a pod, and a second namespace without the policies proves that the isolation gate refuses to
  start a pod there. The job builds the fabrikant image for the proxy configuration and the gate. The job sets
  `FABRIKANT_TEST_K8S_REQUIRED`, so a missing cluster fails the tests instead of skipping them (ADR 0075 decision
  12.1). Making it a required check is a repository setting.

  The job also installs the fabrikant chart (`scripts/kind-cluster.sh app`) next to the step namespace: the
  server and dispatcher run in the release namespace (`fabrikant`) with `dispatcher.enabled` and the Kubernetes
  sandbox runtime on, so the server only enqueues and the dispatcher starts the run as a run Job there. The run
  Job's ServiceAccount is bound in the step namespace. `tests/test_k8s_run_job_cluster.py` creates gate-free
  and gated projects in the server's data volume, starts them through `POST /api/runs`, and observes their run
  Jobs in the cluster (the agent CLI comes from the stub sandbox image): a normal run ends as a terminal `pass`
  run record while its run Job exists, deleting a running run Job books it `interrupted`, canceling a running
  run books it `canceled` and removes its run Job and pods, and the same harness deletes the server Pod mid-run
  (the run Job keeps running and the run ends `pass`; #858). The tests reach the server on a node port that the kind
  cluster maps to `127.0.0.1:30821` on the host (`FABRIKANT_TEST_K8S_APP_URL`, printed by `app`), not through
  `kubectl port-forward`: a tunnel dies whenever the server Pod is replaced. All tests share that one server, so the
  ones that disrupt it (marker `k8s_disruptive`: deleting its Pod) run serially in a second step after the
  parallel ones. The static approval (`approval: true`)
  and `human_gate` gate scenarios pause at the gate and resume in a new run Job after a local operator
  approves through the API; the `human_gate` scenario serves the GitLab API stand-in in-cluster and writes a
  test token into the server's `/data/.config/gitlab/token`.
  Locally, against kind:

  ```bash
  docker build -t fabrikant-sandbox-stub:dev tests/sandbox_stub
  docker build -t fabrikant:dev .
  scripts/kind-cluster.sh up fabrikant-dev fabrikant-test fabrikant-sandbox-stub:dev fabrikant:dev
  scripts/kind-cluster.sh isolate fabrikant-dev fabrikant-test fabrikant-test-open fabrikant:dev test
  scripts/kind-cluster.sh app fabrikant-dev fabrikant fabrikant fabrikant-test fabrikant:dev \
    fabrikant-sandbox-stub:dev test e2e-token
  # isolate and app print FABRIKANT_TEST_K8S_* values; without the proxy URL and gate image the tests run with
  # isolation off
  FABRIKANT_TEST_K8S_NAMESPACE=fabrikant-test FABRIKANT_TEST_K8S_OPEN_NAMESPACE=fabrikant-test-open \
    FABRIKANT_TEST_K8S_IMAGE=fabrikant-sandbox-stub:dev FABRIKANT_TEST_K8S_GATE_IMAGE=fabrikant:dev \
    FABRIKANT_TEST_K8S_PROXY_URL=<printed by isolate> FABRIKANT_TEST_K8S_CONTEXT=kind-fabrikant-dev \
    FABRIKANT_TEST_K8S_APP_NAMESPACE=fabrikant FABRIKANT_TEST_K8S_APP_RELEASE=fabrikant \
    FABRIKANT_TEST_K8S_APP_URL=http://127.0.0.1:30821 \
    FABRIKANT_TEST_K8S_APP_TOKEN=e2e-token uv run pytest -m k8s
  scripts/kind-cluster.sh down fabrikant-dev
  ```

  On a k3d cluster from the chart README's `Local k3d cluster` section, build and push both images to the local
  registry (`localhost:5111` on the host; inside the cluster the same registry is
  `k3d-fabrikant-registry.localhost:5111`), create the restricted namespaces and wire the charts by hand (the
  script's `isolate` and `app` actions hardcode the kind context):

  ```bash
  registry=k3d-fabrikant-registry.localhost:5111
  docker build -t localhost:5111/fabrikant:dev .
  docker build -t localhost:5111/fabrikant-sandbox-stub:dev tests/sandbox_stub
  docker push localhost:5111/fabrikant:dev && docker push localhost:5111/fabrikant-sandbox-stub:dev
  for ns in fabrikant-test fabrikant-test-open fabrikant; do
    kubectl --context k3d-fabrikant create namespace "$ns"
    kubectl --context k3d-fabrikant label namespace "$ns" pod-security.kubernetes.io/enforce=restricted
  done
  helm --kube-context k3d-fabrikant install steps deploy/helm/fabrikant-steps -n fabrikant-test --wait \
    --set installation=test --set "image.repository=$registry/fabrikant" --set image.tag=dev \
    --set 'executor.serviceAccounts[0].name=fabrikant-run-job' \
    --set 'executor.serviceAccounts[0].namespace=fabrikant'
  helm --kube-context k3d-fabrikant test steps -n fabrikant-test --logs
  kubectl --context k3d-fabrikant -n fabrikant create secret generic fabrikant-e2e-env \
    --from-literal=FABRIKANT_TOKEN=e2e-token
  helm --kube-context k3d-fabrikant upgrade --install fabrikant deploy/helm/fabrikant -n fabrikant --wait \
    --set "image.repository=$registry/fabrikant" --set image.tag=dev \
    --set existingSecret=fabrikant-e2e-env --set dispatcher.enabled=true \
    --set sandbox.kubernetes.enabled=true --set sandbox.kubernetes.namespace=fabrikant-test \
    --set sandbox.kubernetes.installation=test \
    --set sandbox.kubernetes.image="$registry/fabrikant-sandbox-stub:dev" \
    --set sandbox.kubernetes.gateImage="$registry/fabrikant:dev" \
    --set service.type=NodePort --set service.nodePort=30821
  # The tests reach the server on a node port mapped to the host (not through kubectl port-forward, which a
  # server Pod restart cuts). Map it when creating the cluster (k3d cluster create ... -p
  # "127.0.0.1:30821:30821@loadbalancer"), or add it to an existing one. `cluster edit` is experimental in k3d and
  # untested here; check with curl http://127.0.0.1:30821/api/health before running the tests:
  k3d cluster edit fabrikant --port-add "127.0.0.1:30821:30821@loadbalancer"
  FABRIKANT_TEST_K8S_NAMESPACE=fabrikant-test FABRIKANT_TEST_K8S_OPEN_NAMESPACE=fabrikant-test-open \
    FABRIKANT_TEST_K8S_IMAGE="$registry/fabrikant-sandbox-stub:dev" \
    FABRIKANT_TEST_K8S_GATE_IMAGE="$registry/fabrikant:dev" \
    FABRIKANT_TEST_K8S_PROXY_URL=http://steps-fabrikant-steps-egress-proxy.fabrikant-test.svc:8888 \
    FABRIKANT_TEST_K8S_CONTEXT=k3d-fabrikant \
    FABRIKANT_TEST_K8S_APP_NAMESPACE=fabrikant FABRIKANT_TEST_K8S_APP_RELEASE=fabrikant \
    FABRIKANT_TEST_K8S_APP_URL=http://127.0.0.1:30821 \
    FABRIKANT_TEST_K8S_APP_TOKEN=e2e-token uv run pytest -m k8s
  ```

  The scenario itself is `tests/test_k8s_run_job_cluster.py`; the full `-m k8s` selection also runs the runtime
  contract, credential and isolation checks. To run only the run Job scenario locally, pass
  `tests/test_k8s_run_job_cluster.py` instead of `-m k8s`.
- `gitlab`: GitLab integration tests (`pytest -m gitlab`, `tests/test_gitlab_integration.py`: triggers, steps,
  `pr-status.py`, git push and the `develop` loop end to end with a stand-in agent) against a throwaway
  GitLab CE started by `scripts/gitlab-test-server.sh` (reusable workflow `.github/workflows/gitlab.yml`). It needs no external tokens: the script creates a short-lived token on the container. The job
  sets `FABRIKANT_TEST_GITLAB_REQUIRED`, so a missing server fails the tests instead of skipping them; elsewhere they
  are skipped without `FABRIKANT_TEST_GITLAB_URL`. Locally (Docker, about 4 GB of free memory, several minutes):

  ```bash
  eval "$(scripts/gitlab-test-server.sh up | sed 's/^/export /')"
  uv run pytest -m gitlab
  scripts/gitlab-test-server.sh down
  ```
- `package`: builds the wheel and runs the clean-venv smoke test (`scripts/smoke-wheel.sh`), then builds the Docker
  image.
- `pr-title` (`pr-title.yml`, pull requests only): compares `docs/public-contract.json` with the base branch
  (`scripts/contract.py --breaking`, run with the plain interpreter, so it needs only the standard library) and
  the `fabrikant.sdk` signatures with `HEAD^1` (Griffe via `uvx`). Covered names: CLI commands and arguments, MCP
  tools, template parameters, `FABRIKANT_*` environment variables, runtime variables, step and trigger types, the
  spec schema, the plugin API and the values of the Helm charts `deploy/helm/fabrikant` and
  `deploy/helm/fabrikant-steps` (`helm/<chart>/...` entries: the properties of `values.schema.json`, else the keys
  of `values.yaml`; template behaviour and changed defaults are not covered). It fails unless the PR title marks the change
  with `!` (Conventional Commits).

## No leaks through artifacts

`state/` (tokens, SQLite logs) must never be uploaded. The workflow uploads no artifacts; if
`actions/upload-artifact` is added later, list explicit paths only (e.g. `coverage.xml`), never `.` or `state/`.
`tests/test_ci_workflow.py` enforces this.
