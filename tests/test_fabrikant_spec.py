"""Dogfooding spec (projects/fabrikant.fabrikant.yaml): invariants of the refine loop.

ADR 0006: triage → issue refine; ADR 0017: human gate only for needs approval
and close proposed (every close needs approval).
Pins the structure:
- loop `refine` with list-open → list-closed → classify → refine-body → link-blockers
  → propose-close → apply-label → promote → close-issue → report
- all issue operations are native `issue` steps (ADR 0001 §5), no shell/gh
- refine-body: idempotency marker
- apply-label: without a gate, label always visible; promote: approval_when needs approval;
  close-issue: approval_when close proposed (for every close_kind)
- close-issue: close with a reason (state=closed, NOT delete)
- develop triggers on the label 'ready for development'
- refine/approval run without a worktree (ADR 0020)
- approval: gate directly on the pr_merge step, reason = PR title

The functional tests run the real issue steps against a fake GitHub API (no network).
"""

import re
import urllib.parse
from pathlib import Path

import pytest
import yaml
from helpers import escalation_warnings

from fabrikant import context, gitops, spec_expand, specs
from fabrikant.engine import _approval_condition
from fabrikant.steps import issue
from fabrikant.steps.escalation import escalation_label

SPEC_PATH = Path(__file__).resolve().parent.parent / "projects" / "fabrikant.fabrikant.yaml"
REPO = "didaskomathetes/fabrikant"
MARKER = "<!-- Refine (auto) -->"
CLOSE_MARKER = "<!-- Close proposal (auto) -->"
CLOSE = "close proposed"


def _spec() -> dict:
    """Spec after vars/template expansion (ADR 0047) — as the engine sees it."""
    return spec_expand.expand_spec(yaml.safe_load(SPEC_PATH.read_text()), SPEC_PATH)


def _refine_steps() -> dict[str, dict]:
    return {st["name"]: st for st in _spec()["loops"]["refine"]["steps"]}


_BASE_VARS = {
    "label": "ready for development",
    "reasoning": "clear",
    "background": "Background text",
    "acceptance_criteria": "- Criterion 1\n- Criterion 2",
    "close_reason": "",
    "close_kind": "",
    "duplicate_of": "",
    "issue_number": "70",
}


class _FakeGitHub:
    """Stateful fake API (body, labels, calls) for gitops._gh_api."""

    def __init__(self):
        self.body = "Original body\n"
        self.labels: list[str] = []
        self.state = "open"
        self.calls: list[str] = []

    def __call__(self, method, url, token, payload=None, accept=None):
        path = url.split("/issues/", 1)[1]
        if method == "GET":
            return {"body": self.body}
        if method == "PATCH":
            self.calls.append("close" if (payload or {}).get("state") == "closed" else "edit")
            self.body = (payload or {}).get("body", self.body)
            self.state = (payload or {}).get("state", self.state)
        elif method == "POST" and path.endswith("/comments"):
            self.calls.append("comment")
        elif method == "POST":
            self.calls.append("add-label")
            self.labels += payload["labels"]
        elif method == "DELETE":
            self.calls.append("remove-label")
            self.labels.remove(urllib.parse.unquote(path.rsplit("/", 1)[1]))
        return {}


def _run_step(monkeypatch, name: str, gh: _FakeGitHub | None = None, **vars) -> tuple[dict, _FakeGitHub]:
    """Runs the refine step `name` with rendered variables against the fake API."""
    gh = gh or _FakeGitHub()
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", gh)
    ctx = {**_BASE_VARS, **vars}
    res = issue._step_issue(ctx, _refine_steps()[name])
    assert res["ok"] is True, res
    return res, gh


# ---------------------------------------------------------------- static invariants
def test_refine_loop_structure():
    steps = _refine_steps()
    assert list(steps) == [
        "list-open",
        "list-closed",
        "classify",
        "dependencies",
        "refine-body",
        "create-prerequisite",
        "link-blockers",
        "propose-close",
        "apply-label",
        "promote",
        "close-issue",
        "report",
    ]
    # classify: untrusted marking + complete schema
    classify = steps["classify"]
    assert classify["untrusted"] == ["issue_title", "issue_body", "open_issues", "closed_issues"]
    assert classify["schema"]["reasoning"] == "string"
    # Fields that may be empty are optional with default "" (LLMs omit them, #80)
    for key in ("background", "acceptance_criteria", "close_reason", "duplicate_of"):
        assert classify["schema"][key] == {"type": "string", "default": ""}
    # label: enum whitelist — the llm step rejects deviations.
    label_spec = classify["schema"]["label"]
    assert label_spec["type"] == "string"
    assert label_spec["enum"] == ["ready for development", "needs approval", CLOSE]


def test_refine_loop_has_no_shell_gh():
    """ADR 0001 §5: issue operations run via native issue steps."""
    for name, st in _refine_steps().items():
        assert st["type"] != "shell", name
    assert _refine_steps()["refine-body"]["unless_contains"] == MARKER  # idempotency guard


def test_human_gate_only_for_needs_approval_and_close():
    """ADR 0017: ready for development runs through without a pause; needs approval and every close gate."""
    steps = _refine_steps()
    assert not any(st.get("approval") for st in steps.values())
    assert "approval_when" not in steps["apply-label"]
    assert steps["promote"]["approval_when"] == {"label": "needs approval"}
    assert steps["close-issue"]["approval_when"] == {"label": CLOSE}


def _gated_steps(**vars) -> list[str]:
    """Refine steps before which the engine would pause for these classify values."""
    ctx = {**_BASE_VARS, **vars}
    return [name for name, st in _refine_steps().items() if _approval_condition(st, ctx) is not None]


def test_gate_per_classification():
    """ADR 0017: exactly one gate for needs approval / close proposed, none otherwise."""
    assert _gated_steps(label="ready for development") == []
    assert _gated_steps(label="needs approval") == ["promote"]
    # Every close reason gates: also duplicate/completed (a reopen does not re-trigger refine,
    # completed frees dependents — ADR 0031).
    for kind, dup in (("duplicate", "#65"), ("completed", ""), ("not_planned", ""), ("", "")):
        assert _gated_steps(label=CLOSE, close_kind=kind, duplicate_of=dup) == ["close-issue"], kind


def test_classify_prompt_defaults_to_ready():
    """Regression protection (ADR 0017): needs approval only for named reasons, not 'when in doubt'."""
    prompt = _refine_steps()["classify"]["prompt"]
    assert 'When in doubt: "needs approval"' not in prompt
    for reason in ("Architecture:", "Very large:", "Critical:", "security model", "GDPR"):
        assert reason in prompt, reason
    assert "is NOT a reason" in prompt  # merely touching engine/ADR topics does not gate


def test_classify_prompt_requires_ac_check_hint_format():
    """ADR 0013 stage 1: AC in the format `- [ ] <criterion> — Check: <…>` — the
    check hint is a reviewer hint, not an executable command."""
    prompt = _refine_steps()["classify"]["prompt"]
    assert "- [ ] <criterion> — Check: <test | command | observation>" in prompt
    assert "NOT an executable command" in prompt
    # The format is also in the answer schema (not just as a prose rule).
    assert "Check: <test | command | observation>" in prompt.split("Answer schema:", 1)[1]


def test_close_issue_closes_not_deletes():
    step = _refine_steps()["close-issue"]
    assert step["action"] == "close"
    assert "delete" not in step["action"]


@pytest.mark.parametrize("loop", ["refine", "approval"])
def test_api_only_loops_run_without_worktree(loop):
    """refine/approval use only llm/API — without a worktree they run in parallel to develop (ADR 0020)."""
    ldef = _spec()["loops"][loop]
    assert ldef.get("worktree") is False
    assert not specs._validate_worktree(loop, ldef, ldef["steps"])


def test_approval_gate_sits_on_merge_with_pr_title():
    """approval loop (ADR 0011): gate directly on pr_merge — the approver sees
    "merge PR" + PR title as the reason instead of a placeholder step."""
    steps = _spec()["loops"]["approval"]["steps"]
    gated = [st for st in steps if _approval_condition(st, {}) is not None]
    assert [st["type"] for st in gated] == ["pr_merge"]
    assert gated[0]["approval_reason"] == "{pr_title}"
    assert not any(st["type"] == "shell" for st in steps)


def test_develop_trigger_label():
    """develop starts only on 'ready for development' — never on needs approval / close proposed."""
    develop = _spec()["loops"]["develop"]
    assert develop["triggers"][0]["labels"] == ["ready for development"]


def test_close_proposal_visible_before_gate():
    """Reason + label are on GitHub before close-issue pauses."""
    names = list(_refine_steps())
    assert names.index("propose-close") < names.index("apply-label") < names.index("close-issue")
    step = _refine_steps()["propose-close"]
    assert step["only_if"] == {"label": CLOSE} and step["unless_contains"] == CLOSE_MARKER


def test_develop_checks_adr_numbers_before_tests_and_ship():
    """ADR 0032: fix → check after the agent, before lint/test/ship (the repair is tested + committed)."""
    names = [st["name"] for st in _spec()["loops"]["develop"]["steps"]]
    assert names.index("changes") < names.index("check-adr") < names.index("lint") < names.index("ship")
    step = next(st for st in _spec()["loops"]["develop"]["steps"] if st["name"] == "check-adr")
    assert step["type"] == "shell"
    assert step["cmd"].index("check-adr-numbers.py fix") < step["cmd"].index("check-adr-numbers.py check")


#: What develop adds to the shared test command: the coverage report, and its copy that leaves the sandbox.
DEVELOP_COVERAGE = (
    " --cov=src --cov-report=xml:coverage.xml"
    " && mkdir -p .fabrikant-session && cp coverage.xml .fabrikant-session/coverage.xml"
)


def _loop_steps(loop: str) -> dict[str, dict]:
    return {st["name"]: st for st in _spec()["loops"][loop]["steps"]}


def test_refine_lists_other_issues_for_duplicate_and_blocker_check():
    """ADR 0031: classify gets open + recently closed fabrikant issues as context."""
    steps = _refine_steps()
    emitted = {steps[n]["emit"]: steps[n] for n in ("list-open", "list-closed")}
    assert emitted["open_issues"]["state"] == "open" and emitted["closed_issues"]["state"] == "closed"
    for st in emitted.values():
        assert st["action"] == "list" and st["labels"] == ["fabrikant"]
    assert "Duplicate check" in steps["classify"]["prompt"]
    assert steps["classify"]["untrusted"][-2:] == ["open_issues", "closed_issues"]


def test_classify_close_kind_maps_to_state_reason():
    """Only `completed` frees dependents → the close reason must go explicitly to GitHub."""
    steps = _refine_steps()
    assert steps["classify"]["schema"]["close_kind"] == {
        "type": "string",
        "enum": ["", "duplicate", "completed", "not_planned"],
        "default": "",
    }
    close = steps["close-issue"]
    assert close["state_reason"] == "{close_kind}" and close["duplicate_of"] == "{duplicate_of}"


def test_dependencies_step_schema_and_untrusted():
    deps = _refine_steps()["dependencies"]
    assert deps["type"] == "llm"
    assert set(deps["schema"]) == {"blocked_by", "prerequisite_title", "prerequisite_body"}
    assert all(v == {"type": "string", "default": ""} for v in deps["schema"].values())
    assert deps["untrusted"] == ["issue_title", "issue_body", "open_issues", "closed_issues"]


def test_link_blockers_runs_before_label():
    """ADR 0031: prerequisite + blockers are settled before develop sees the label."""
    names = list(_refine_steps())
    assert names.index("create-prerequisite") < names.index("link-blockers") < names.index("apply-label")
    refined = {"label": ["ready for development", "needs approval"]}
    for name in ("create-prerequisite", "link-blockers"):
        assert _refine_steps()[name]["only_if"] == refined, name


def test_prerequisite_is_refined_and_keeps_dependent_issue_number():
    """Prerequisite → label fabrikant (goes through refine), priority inherited, issue_number unchanged."""
    step = _refine_steps()["create-prerequisite"]
    assert step["action"] == "create" and step["labels"] == ["fabrikant"]
    assert step["emit"] == "prerequisite_number"
    assert step["inherit_labels"] == _spec()["loops"]["refine"]["triggers"][0]["priority_labels"]
    assert "#{issue_number}" in step["body"]
    link = _refine_steps()["link-blockers"]
    assert link["blocked_by"] == "{blocked_by}"
    assert link["prerequisite"] == "#{prerequisite_number}"
    assert link["skip_if_empty"] == ["blocked_by", "prerequisite_number"]


def test_link_blockers_skipped_on_close_or_without_blockers(monkeypatch):
    for extra in ({"label": CLOSE, "blocked_by": "#12"}, {"blocked_by": ""}):
        res, gh = _run_step(monkeypatch, "link-blockers", gh=None, **extra)
        assert "übersprungen" in res["summary"] and gh.calls == []


def test_deps_backfill_reuses_refine_steps_without_relabel_or_close():
    """Backfill = the same building blocks as refine, without only_if (no label), without label/close."""
    backfill, refine = _loop_steps("deps-backfill"), _refine_steps()
    assert list(backfill) == [
        "list-open",
        "list-closed",
        "dependencies",
        "create-prerequisite",
        "link-blockers",
        "report",
    ]
    for name in ("list-open", "list-closed"):
        assert backfill[name] == refine[name], name
    for name in ("dependencies", "create-prerequisite", "link-blockers"):
        assert backfill[name] == {k: v for k, v in refine[name].items() if k != "only_if"}, name
    assert all(st.get("action") not in ("label", "close", "edit") for st in backfill.values())


def test_deps_backfill_trigger_runs_once_per_issue_slowly():
    (trig,) = _spec()["loops"]["deps-backfill"]["triggers"]
    assert trig["type"] == "on_issue" and trig["reconcile"] is True and trig["labels"] == ["fabrikant"]
    assert trig["max_per_poll"] == 1 and trig["poll"] >= 120


def test_develop_never_starts_blocked_issues():
    """ADR 0031: develop skips issues with open blockers (needs reconcile)."""
    trig = _spec()["loops"]["develop"]["triggers"][0]
    assert trig["skip_blocked"] is True and trig["reconcile"] is True


def test_develop_pr_closes_issue_on_merge():
    """ADR 0013 stage 0: develop PR carries `Closes #{issue_number}` in the body →
    GitHub closes the issue on merge (previously: only "Issue #N", never closed).

    Robust via `in` (not `startswith` + newline): independent of
    leading whitespace and line endings in the YAML block scalar.
    """
    steps = {s["name"]: s for s in _spec()["loops"]["develop"]["steps"]}
    assert "Closes #{issue_number}" in steps["pr"]["body"]


def test_develop_pr_body_carries_issue_number_placeholder():
    """The body template contains the `#{issue_number}` placeholder. If
    issue_number is missing at runtime, the engine substitutes empty → no valid
    closing keyword (the issue stays open instead of closing a wrong one)."""
    steps = {s["name"]: s for s in _spec()["loops"]["develop"]["steps"]}
    assert "#{issue_number}" in steps["pr"]["body"]


def _develop_pr_body(**vars) -> str:
    """Integration: YAML parsing + template substitution of the develop `pr` body.

    Runs the real rendering engine (`context._substitute`) against the body
    loaded from the spec — this ensures empty/missing
    `issue_number` produces no valid closing keyword (otherwise GitHub
    would close a wrong issue on merge).

    `context` is the `fabrikant.context` module (import above, no fixture).
    """
    base = {"issue_number": "70", "issue_title": "Test issue"}
    base.update(vars)
    steps = {s["name"]: s for s in _spec()["loops"]["develop"]["steps"]}
    return context._substitute(steps["pr"]["body"], base)


def test_develop_pr_body_render_valid_issue_number():
    """Valid `issue_number` → `Closes #70` (the issue closes on merge)."""
    assert "Closes #70" in _develop_pr_body()


def test_develop_pr_body_render_empty_issue_number():
    """Empty `issue_number` → no valid closing keyword (`Closes #` without
    a digit closes nothing on GitHub)."""
    body = _develop_pr_body(issue_number="")
    assert not re.search(r"Closes #\d", body)


def test_develop_pr_body_render_missing_issue_number():
    """Missing `issue_number` → placeholder stays unchanged, no
    closing keyword (the engine substitutes missing keys as empty/placeholder)."""
    steps = {s["name"]: s for s in _spec()["loops"]["develop"]["steps"]}
    body = context._substitute(steps["pr"]["body"], {})
    assert "Closes #{issue_number}" in body
    assert not re.search(r"Closes #\d", body)


# ---------------------------------------------------------------- Functional tests (fake API)
def test_refine_body_appends_sections(monkeypatch):
    _, gh = _run_step(monkeypatch, "refine-body")
    assert "Original body" in gh.body
    assert MARKER in gh.body
    assert "## Background (auto)" in gh.body and "Background text" in gh.body
    assert "## Acceptance Criteria (auto)" in gh.body
    assert "- Criterion 1" in gh.body and "- Criterion 2" in gh.body


def test_refine_body_is_idempotent(monkeypatch):
    _, gh = _run_step(monkeypatch, "refine-body")
    _run_step(monkeypatch, "refine-body", gh)
    assert gh.body.count(MARKER) == 1
    assert gh.calls == ["edit"]


def test_refine_body_noop_when_empty(monkeypatch):
    _, gh = _run_step(monkeypatch, "refine-body", background="", acceptance_criteria="")
    assert gh.body == "Original body\n"
    assert gh.calls == []


def test_apply_label_adds_label(monkeypatch):
    _, gh = _run_step(monkeypatch, "apply-label")
    assert gh.labels == ["ready for development"]


def test_apply_label_makes_close_proposal_visible(monkeypatch):
    _, gh = _run_step(monkeypatch, "apply-label", label=CLOSE)
    assert gh.labels == [CLOSE]


def test_propose_close_appends_reason_once(monkeypatch):
    _, gh = _run_step(monkeypatch, "propose-close", label=CLOSE, close_reason="Duplicate of #65")
    _run_step(monkeypatch, "propose-close", gh, label=CLOSE, close_reason="Duplicate of #65")
    assert "Original body" in gh.body and "Duplicate of #65" in gh.body
    assert gh.body.count(CLOSE_MARKER) == 1 and gh.calls == ["edit"]


def test_propose_close_noop_for_labels(monkeypatch):
    gh = _FakeGitHub()
    for label in ("ready for development", "needs approval"):
        _run_step(monkeypatch, "propose-close", gh, label=label)
    assert gh.calls == []


def test_apply_label_makes_needs_approval_visible(monkeypatch):
    _, gh = _run_step(monkeypatch, "apply-label", label="needs approval")
    assert gh.labels == ["needs approval"]


def test_promote_relabels_to_ready_for_development(monkeypatch):
    gh = _FakeGitHub()
    gh.labels = ["needs approval"]
    _run_step(monkeypatch, "promote", gh, label="needs approval")
    assert gh.labels == ["ready for development"]


def test_promote_noop_for_other_labels(monkeypatch):
    gh = _FakeGitHub()
    for label in ("ready for development", CLOSE):
        _run_step(monkeypatch, "promote", gh, label=label)
    assert gh.calls == []


def test_close_issue_closes_with_comment(monkeypatch):
    _, gh = _run_step(monkeypatch, "close-issue", label=CLOSE, close_reason="Duplicate of #65")
    assert gh.calls == ["comment", "close"]  # reason before close
    assert gh.state == "closed"


def test_close_issue_noop_for_labels(monkeypatch):
    gh = _FakeGitHub()
    for label in ("ready for development", "needs approval"):
        _run_step(monkeypatch, "close-issue", gh, label=label)
    assert gh.calls == []


# ---------------------------------------------------------------- Review findings: slots, fix rounds, Sonar
def test_deps_backfill_takes_no_worktree_slot():
    assert _spec()["loops"]["deps-backfill"]["worktree"] is False


def test_spec_with_api_only_loops_is_valid():
    specs._validate_spec(_spec(), check_root=False)


def test_spec_hosting_must_name_registered_provider():
    """A string `hosting` must be registered; the schema (not `_validate_spec`) checks non-strings."""
    specs._validate_spec({**_spec(), "hosting": "gitlab"}, check_root=False)
    with pytest.raises(Exception, match="registrierter Provider"):
        specs._validate_spec({**_spec(), "hosting": "bitbucket"}, check_root=False)


def test_dependencies_skipped_for_close_proposed():
    assert _refine_steps()["dependencies"]["only_if"] == {"label": ["ready for development", "needs approval"]}
    assert "only_if" not in _loop_steps("deps-backfill")["dependencies"]  # backfill: always


def test_builder_variant_shared_by_all_builder_steps():
    variant = _spec()["vars"]["builder_variant"]
    assert variant
    assert _loop_steps("develop")["changes"]["variant"] == variant
    assert _loop_steps("refactor")["refactor"]["variant"] == variant
    assert _loop_steps("refactor-sweep")["sweep"]["variant"] == variant


def test_lint_test_commands_shared_between_develop_and_refactor():
    spec = _spec()
    for loop in ("develop", "refactor"):
        assert _loop_steps(loop)["lint"]["cmd"] == spec["vars"]["lint_cmd"]
    # refactor uses the global test_cmd; develop overrides it with coverage
    # (coverage.xml for the quality report in the review step, sonar-scan.sh --pr).
    assert _loop_steps("refactor")["test"]["cmd"] == spec["vars"]["test_cmd"]
    assert _loop_steps("develop")["test"]["cmd"] == spec["vars"]["test_cmd"] + DEVELOP_COVERAGE


def test_develop_review_fix_rounds_are_bounded_and_checked():
    spec = _spec()
    review = _loop_steps("develop")["review"]
    assert review["fix_timeout"] == 1800
    develop_test_cmd = spec["vars"]["test_cmd"] + DEVELOP_COVERAGE
    assert review["fix_checks"] == ["true", spec["vars"]["lint_cmd"], develop_test_cmd]  # autofix_cmd default: no-op
    assert _loop_steps("develop")["merge"]["update_branch"] is True


def test_develop_lint_test_gates_opt_into_gate_fix_round():
    """ADR 0097: develop's lint/test gates opt into the bounded gate-fix round, naming the builder."""
    steps = _loop_steps("develop")
    assert steps["changes"]["type"] == "agent"  # the builder agent the fix session reuses
    for name in ("lint", "test"):
        assert steps[name]["failure_kind"] == "outcome"
        assert steps[name]["fix_round"] == {"max": 2, "agent": "changes", "timeout": 1800}


def test_sonar_main_scan_is_cron_only():
    """Daily main baseline; PRs run in `sonar-pr` (otherwise PR scans would overwrite the main analysis)."""
    triggers = _spec()["loops"]["sonar-scan"]["triggers"]
    assert [t["type"] for t in triggers] == ["cron"]


def test_sonar_pr_trigger_reconciles_per_head_and_passes_pr_ref():
    loop = _spec()["loops"]["sonar-pr"]
    on_pr = next(t for t in loop["triggers"] if t["type"] == "on_pr")
    assert on_pr["reconcile"] == "head"
    steps = _loop_steps("sonar-pr")
    assert steps["checkout"] == {
        "name": "checkout",
        "type": "git",
        "fetch": True,
        "branch": "{pr_head_ref}",
        "detach": True,
    }
    assert steps["scan"]["inputs"] == [
        {"kind": "coverage", "path": "coverage.xml"},
        {"kind": "coverage-tree", "path": ".fabrikant/coverage.tree"},
    ]
    assert steps["scan"]["env"] == {
        "SONAR_PROJECT_DIR": ".",
        "SONAR_PR_HEAD_REF": "{pr_head_ref}",
        "SONAR_PR": "{pr_number}",
        "SONAR_REPORT_FILE": ".fabrikant/sonar/report.json",
        "SONAR_COMMENT_FILE": ".fabrikant/sonar/comment.md",
        "SONAR_LINK_BASE": "https://github.com/didaskomathetes/fabrikant/blob/{pr_head_sha}",
        "SONAR_COVERAGE_STAMP": ".fabrikant/coverage.tree",
    }
    # No LLM step; comment first, then judge the gate — a red gate should land in the PR.
    assert list(steps) == ["checkout", "scan", "post", "gate"]
    assert steps["gate"]["failure_kind"] == "outcome"


def test_develop_publishes_coverage_artifacts_after_test():
    steps = _spec()["loops"]["develop"]["steps"]
    names = [st["name"] for st in steps]
    assert names == [
        "prepare",
        "changes",
        "check-adr",
        "autofix",
        "lint",
        "test",
        "coverage-artifacts",
        "ship",
        "pr",
        "review",
        "gate",
        "merge",
    ]
    producer = steps[names.index("coverage-artifacts")]
    assert producer["type"] == "shell"
    assert producer["env"] == {"SONAR_PROJECT_DIR": ".", "SONAR_COVERAGE_STAMP": ".fabrikant/coverage.tree"}
    assert "--tree-hash" in producer["cmd"]
    assert producer["artifacts"] == [
        {"kind": "coverage", "path": "coverage.xml"},
        {"kind": "coverage-tree", "path": ".fabrikant/coverage.tree"},
    ]


def test_coverage_wiring_adds_no_inputs_to_develop_or_review_pr():
    spec = _spec()
    for loop in ("develop", "review-pr"):
        for step in spec["loops"][loop]["steps"]:
            assert "inputs" not in step, (loop, step["name"])
    # Same-run behaviour of develop is unchanged apart from the inserted producer step.
    assert _loop_steps("develop")["test"]["cmd"] == (spec["vars"]["test_cmd"] + DEVELOP_COVERAGE)
    assert "artifacts" not in _loop_steps("review-pr")["review"]


def test_coverage_steps_on_the_host_run_the_trusted_scripts():
    """These steps see the agent's or the pull request's worktree and run on the host (ADR 0054)."""
    sonar = _loop_steps("sonar-pr")
    for step in (_loop_steps("develop")["coverage-artifacts"], sonar["scan"], sonar["post"]):
        assert "bash scripts/" in step["cmd"] and "$PWD" not in step["cmd"], step["name"]


def test_shipped_spec_validates():
    specs._validate_spec(_spec(), check_root=False)


def _context_names(loop: str, step: str) -> list[str]:
    steps = {st["name"]: st for st in _spec()["loops"][loop]["steps"]}
    return [entry["name"] for entry in steps[step]["extra_context"]]


def test_both_review_paths_see_acceptance_criteria_and_adr_index():
    """Audit 2026-12-15 §1.1: develop and standalone review-pr must judge against the same criteria
    (linked issue ACs) plus the recorded decisions (ADR index)."""
    for loop in ("develop", "review-pr"):
        names = _context_names(loop, "review")
        assert {"linked_issues", "adr_index"} <= set(names), loop


def test_adr_index_is_untrusted_context():
    """The index lives on the PR branch, so the builder can edit it: it must not be `trusted`."""
    for loop in ("develop", "review-pr"):
        steps = {st["name"]: st for st in _spec()["loops"][loop]["steps"]}
        entry = next(e for e in steps["review"]["extra_context"] if e["name"] == "adr_index")
        assert entry["file"] == "docs/adr/README.md"
        assert not entry.get("trusted"), loop


def test_review_context_maps_gh_token_for_gh_based_contexts():
    """Issue #839: run-Job pods carry COPILOT_GITHUB_TOKEN but not GH_TOKEN; the gh-based review
    contexts map it per command (the `:?` form survives `{var}` substitution) and fetch head-bound."""
    steps = {st["name"]: st for st in _spec()["loops"]["develop"]["steps"]}
    entries = {entry["name"]: entry for entry in steps["review"]["extra_context"]}
    prefix = 'GH_TOKEN="${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}"'
    for name in ("linked_issues", "quality_report"):
        assert entries[name]["cmd"].startswith(prefix + " "), name
    quality = entries["quality_report"]
    assert quality["trusted"] is True
    assert quality["timeout"] == 360
    assert "sonar-pr-fetch.py" in quality["cmd"] and "--wait 300" in quality["cmd"]
    assert "pr-status.py" in entries["linked_issues"]["cmd"]


PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
PROMPT_FILES = sorted(PROMPTS.glob("*.md"))
# Any `-m` option on a line that calls pytest (double/single quotes, reordered flags, `-m=...`).
PYTEST_MARKER_OPTION = re.compile(r"\bpytest\b[^\n]*\s-m(?=[\s=\"']|$)")
# `fabrikant/` assumed to be the package scope (backticked or plain), not e.g. `src/fabrikant/`.
FABRIKANT_PACKAGE_SCOPE = re.compile(r"(?<![\w/])`?fabrikant/`?\s+package")


@pytest.mark.parametrize("prompt", PROMPT_FILES, ids=lambda p: p.name)
def test_prompts_do_not_override_the_default_pytest_marker_filter(prompt):
    """A command-line `-m` replaces the `-m "not browser and not perf"` from addopts and would run the
    serial wall-clock perf tier; the prompts must call plain `uv run pytest`."""
    assert not PYTEST_MARKER_OPTION.search(prompt.read_text()), prompt.name


@pytest.mark.parametrize("prompt", PROMPT_FILES, ids=lambda p: p.name)
def test_prompts_do_not_assume_a_fabrikant_subpackage_checkout(prompt):
    """The checkout root is the repo root (spec: `root = git repo root`); there is no `fabrikant/` package dir."""
    assert not FABRIKANT_PACKAGE_SCOPE.search(prompt.read_text()), prompt.name


def test_pr_reply_does_not_reset_the_previous_commit_on_red_checks():
    """Lint/tests run before the commit, so `git reset --hard HEAD~1` there would drop the pushed previous commit."""
    text = (PROMPTS / "fabrikant-pr-reply.prompt.md").read_text()
    revert = text.split("Lint or tests red after the change?", 1)[1]
    assert "git restore --staged --worktree ." in revert
    assert "Never `git reset --hard HEAD~1` here" in revert


def test_prompts_do_not_hardcode_the_repository():
    """The repo comes from the spec (`{repo}`), so the same prompts serve a fork or a renamed repository."""
    for prompt in PROMPTS.glob("fabrikant-*.md"):
        assert "didaskomathetes/fabrikant" not in prompt.read_text(), prompt.name


def test_failed_develop_fix_round_reaches_an_escalation_loop():
    """The develop review step escalates a red fix check, and an escalation loop waits for exactly those PRs."""
    spec = _spec()
    steps = {st["name"]: st for st in spec["loops"]["develop"]["steps"]}
    assert steps["review"]["escalate_on_fix_failure"] is True
    assert escalation_warnings(spec) == []
    labels = {*steps["pr"]["labels"], escalation_label(spec, REPO)}
    waiting = [
        name
        for name, loop in spec["loops"].items()
        if any(st["type"] == "escalation" for st in loop["steps"])
        and any(set(trigger["labels"]) <= labels for trigger in loop["triggers"])
    ]
    assert waiting == ["escalation-develop"]
