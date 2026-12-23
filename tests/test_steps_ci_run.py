"""Step: ci_run, its spec validation and the GitHub side of the capability."""

from __future__ import annotations

import json
import subprocess

import pytest
from helpers import approve_gate, http_error, stored_run

from fabrikant import engine, ghapp, gitops, hosting
from fabrikant.cancellation import RunCanceled
from fabrikant.engine import run_loop
from fabrikant.failures import ConfigError
from fabrikant.hosting import (
    CiConclusion,
    CiRun,
    GitHubProvider,
    HostingConfigError,
    HostingError,
    HostingRefused,
)
from fabrikant.hosting.github import DISPATCH_API_VERSION, DISPATCH_PERMISSIONS, RUN_READ_PERMISSIONS
from fabrikant.runs import get_run_log_path
from fabrikant.runstore import STORE
from fabrikant.specs.core import _STEP_VALIDATORS, _validate_step_verify, load_spec
from fabrikant.specs.schema import validate_spec
from fabrikant.steprecords import RUNNING_STEP_CTX, RunningStep
from fabrikant.steps import ci_run, registry

SPEC = {"github": "acme/app", "ci_identity": "dispatcher", "push_identity": "workflow_pusher"}
STEP = {
    "type": "ci_run",
    "approval": True,
    "workflow": "eval.yml",
    "ref": "main",
    "ci_inputs": {"branch": "{pr_head_ref}", "datasets": "{datasets}"},
}
URL = "https://github.com/acme/app/actions/runs/9"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


class FakeHost:
    """Answers the polls from ``states``: a run, or an exception to raise. Takes any ``workflow`` by default."""

    def __init__(self, *states, dispatch_error=None, workflow_refusal=None):
        self.workflow_refusal = workflow_refusal
        self.states = list(states)
        self.dispatch_error = dispatch_error
        self.dispatched = []

    def workflow_error(self, workflow):
        return self.workflow_refusal

    def start_ci_run(self, repo, identity, workflow, ref, inputs):
        self.dispatched.append((repo, identity, workflow, ref, inputs))
        if self.dispatch_error:
            raise self.dispatch_error
        return CiRun("9", URL)

    def ci_run(self, repo, identity, run_id):
        state = self.states.pop(0)
        if isinstance(state, BaseException):
            raise state
        return state


def done(conclusion, raw=""):
    return CiRun("9", URL, completed=True, conclusion=CiConclusion(conclusion), raw_conclusion=raw or conclusion)


@pytest.fixture
def run_step(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(ci_run.cancellation, "wait", lambda delay, **_: waits.append(delay))

    def run(host, step=STEP, spec=SPEC, **ctx):
        monkeypatch.setattr(ci_run, "ci_runner_host", lambda _spec, _remote: host)
        context = {"project": "p", "run_id": "r", "pr_head_ref": "feat/x", "datasets": "", **ctx}
        context[RUNNING_STEP_CTX] = RunningStep("eval", "ci_run", 0, lambda _output: None)
        with hosting.spec_context(spec):
            return ci_run._step_ci_run(context, step, lambda _line: None), context

    run.waits = waits  # type: ignore[attr-defined]
    return run


def test_starts_the_workflow_and_waits_for_success(run_step):
    host = FakeHost(CiRun("9", URL), done("success"))

    result, ctx = run_step(host)

    assert result["ok"] and URL in result["summary"]
    # The empty `datasets` input is left out, so the workflow's own default applies.
    assert host.dispatched == [("acme/app", "dispatcher", "eval.yml", "main", {"branch": "feat/x"})]
    assert ctx["ci_run_url"] == URL and ctx["ci_conclusion"] == "success"


@pytest.mark.parametrize(
    ("value", "sent"),
    [(True, "true"), (False, "false"), (3, "3"), (0, "0"), (0.5, "0.5"), ("True", "True"), ("007", "007")],
)
def test_booleans_and_numbers_are_sent_as_json_text(run_step, value, sent):
    host = FakeHost(done("success"))

    run_step(host, {**STEP, "ci_inputs": {"value": value}})

    assert host.dispatched[0][-1] == {"value": sent}


@pytest.mark.parametrize(
    ("run", "kind", "conclusion", "shown"),
    [
        (done("failure"), "outcome", "failure", "failure"),
        (done("canceled", raw="cancelled"), "environment", "canceled", "cancelled"),
        (done("other", raw="action_required"), "environment", "other", "action_required"),
        (CiRun("9", URL, completed=True), "environment", "other", "other"),
    ],
)
def test_only_a_red_workflow_is_an_outcome(run_step, run, kind, conclusion, shown):
    result, ctx = run_step(FakeHost(run))

    assert not result["ok"] and result["failure_kind"] == kind
    assert ctx["ci_conclusion"] == conclusion and type(ctx["ci_conclusion"]) is str
    assert f"finished: {shown} (" in result["summary"]  # the host's own word


def test_a_failed_poll_is_tried_again(run_step):
    result, _ = run_step(FakeHost(HostingError("HTTP 502"), OSError("reset"), done("success")))

    assert result["ok"]


def test_a_finished_run_is_not_waited_for(run_step):
    run_step(FakeHost(done("success")))
    assert run_step.waits == [0]  # only the check for a cancel before the start

    run_step(FakeHost(CiRun("9", URL), done("success")))
    assert run_step.waits == [0, 0, ci_run.POLL_INTERVAL_S]


@pytest.mark.parametrize("error", [HostingRefused(404, "HTTP 404: Not Found"), HostingConfigError("no identity")])
def test_a_permanent_poll_error_ends_the_wait_at_once(run_step, error):
    result, ctx = run_step(FakeHost(CiRun("9", URL), error))

    assert result["failure_kind"] == "environment" and str(error) in result["summary"] and URL in result["summary"]
    assert run_step.waits == [0, ci_run.POLL_INTERVAL_S]
    assert ctx["ci_conclusion"] == ci_run.STILL_RUNNING
    assert ci_run.StartNote.from_output(result["output"]).run_id == "9"  # a retry reads the same run


def test_a_failed_dispatch_is_not_retried(run_step):
    host = FakeHost(dispatch_error=HostingError("HTTP 403: Resource not accessible"))

    result, ctx = run_step(host)

    assert result["failure_kind"] == "environment" and "HTTP 403" in result["summary"]
    assert len(host.dispatched) == 1 and "ci_run_url" not in ctx


def test_a_run_still_going_at_the_timeout_is_reported(run_step, monkeypatch):
    clock = iter([0.0, 5.0, 11.0])
    monkeypatch.setattr(ci_run.time, "monotonic", lambda: next(clock))

    result, ctx = run_step(FakeHost(CiRun("9", URL), CiRun("9", URL)), {**STEP, "timeout": 10})

    assert result["failure_kind"] == "environment" and URL in result["summary"]
    assert ctx["ci_conclusion"] == ci_run.STILL_RUNNING


def test_a_canceled_run_dispatches_nothing(run_step, monkeypatch):
    def canceled(_delay, **_):
        raise RunCanceled()

    monkeypatch.setattr(ci_run.cancellation, "wait", canceled)
    host = FakeHost()

    with pytest.raises(RunCanceled):
        run_step(host)
    assert host.dispatched == []


@pytest.mark.parametrize(
    ("step", "match"),
    [
        ({**STEP, "ci_inputs": {"pr": "{pr_number}"}}, "pr_number"),
        ({**STEP, "ci_inputs": ["x"]}, "mapping"),
        ({**STEP, "ci_inputs": []}, "mapping"),
        ({**STEP, "approval": False}, "approval"),
    ],
)
def test_a_wrong_step_dispatches_nothing(run_step, step, match):
    host = FakeHost()

    with pytest.raises(ConfigError, match=match):
        run_step(host, step)
    assert host.dispatched == []


def test_a_host_without_the_capability_is_refused(run_step):
    with pytest.raises(ConfigError, match="code host"):
        run_step(None)
    assert hosting.ci_runner_host({"hosting": "gitlab"}) is None
    assert isinstance(hosting.ci_runner_host({"hosting": "github"}), GitHubProvider)
    assert hosting.ci_runner_host({}, "https://gitlab.example.com/g/p.git") is None
    assert isinstance(hosting.ci_runner_host({}, "https://github.com/o/r.git"), GitHubProvider)


GITLAB_URL = "https://gitlab.example.com/g/p.git"
GITHUB_URL = "https://github.com/acme/app.git"


@pytest.mark.parametrize(
    ("step", "spec", "origin", "supported"),
    [
        ({}, {}, GITLAB_URL, False),
        ({}, {}, GITHUB_URL, True),
        ({}, {}, None, True),
        ({"repo": GITLAB_URL}, {}, GITHUB_URL, False),
        ({"repo": GITHUB_URL}, {}, GITLAB_URL, True),
        ({}, {"github": GITLAB_URL}, GITHUB_URL, False),
        ({}, {"hosting": "github"}, GITLAB_URL, True),
        ({}, {"hosting": "gitlab"}, GITHUB_URL, False),
    ],
)
def test_the_host_comes_from_hosting_then_the_repo_url_then_the_origin(tmp_path, step, spec, origin, supported):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if origin:
        subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", origin], check=True)

    errors = ci_run.validate_step({**STEP, **step}, {**SPEC, "root": str(tmp_path), **spec}, "w")

    assert (errors == []) is supported, errors
    assert supported or "code host" in errors[0]


@pytest.mark.parametrize(
    ("step", "spec", "match"),
    [
        ({"approval": None}, {}, "approval: true"),
        ({"approval": "true"}, {}, "approval: true"),
        ({"workflow": "{name}.yml"}, {}, "`workflow` must be a literal"),
        ({"workflow": " "}, {}, "`workflow` must be a literal"),
        ({"workflow": 7}, {}, "`workflow` must be a literal"),
        ({"workflow": "../eval.yml"}, {}, "on GitHub: a workflow file name"),
        ({"workflow": "eval"}, {}, "on GitHub: a workflow file name"),
        ({"workflow": None}, {}, "on GitHub: a workflow file name"),
        ({}, {"hosting": "nowhere"}, "unknown hosting provider 'nowhere'"),
        ({"ref": "{pr_head_ref}"}, {}, "`ref`"),
        ({"ref": None}, {}, "`ref`"),
        ({"ref": "a..b"}, {}, "`ref`"),
        ({"ref": "release/"}, {}, "`ref`"),
        ({"ref": "/release"}, {}, "`ref`"),
        ({"ref": "a//b"}, {}, "`ref`"),
        ({"ref": "main.lock"}, {}, "`ref`"),
        ({"ref": "a.lock/b"}, {}, "`ref`"),
        ({"ref": "main."}, {}, "`ref`"),
        ({"ref": "-main"}, {}, "`ref`"),
        ({"optional_inputs": ["branch", "dataset"]}, {}, "no input of `ci_inputs`: dataset"),
        ({"ci_inputs": None, "optional_inputs": ["branch"]}, {}, "no input of `ci_inputs`: branch"),
        ({}, {"github": None}, "`repo`"),
        ({}, {"ci_identity": None}, "ci_identity"),
    ],
)
def test_validation_names_the_problem(step, spec, match):
    errors = ci_run.validate_step({**STEP, **step}, {**SPEC, **spec}, "loop l step 1")

    assert len(errors) == 1 and match in errors[0]


@pytest.mark.parametrize("ref", ["main", "v1.2.3", "release/2026-12", "_x", "refs/heads/main", "a.locked"])
def test_a_ref_git_accepts_is_valid(ref):
    subprocess.run(["git", "check-ref-format", "--allow-onelevel", ref], check=True)

    assert ci_run.validate_step({**STEP, "ref": ref, "optional_inputs": ["datasets"]}, SPEC, "w") == []


WRONG_IDENTITIES = [
    ("Dispatcher!", "ci_identity must match"),
    ("builder", "ci_identity must not be an everyday identity"),
    ("workflow_pusher", "ci_identity must not be the push_identity"),
]


def _load(tmp_path, step=None, **project):
    """Load a project with one loop (a ``shell`` step unless ``step`` is given) from a spec file."""
    spec = {"name": "p", "root": str(tmp_path), **project}
    spec["loops"] = {"l": {"trigger": {"type": "manual"}, "steps": [step or {"type": "shell", "cmd": "true"}]}}
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(json.dumps(spec), encoding="utf-8")  # JSON is YAML
    return load_spec(path)


@pytest.mark.parametrize(("identity", "match"), WRONG_IDENTITIES)
def test_the_identity_is_validated_without_a_ci_run_step(tmp_path, identity, match):
    with pytest.raises(ValueError, match=match):
        _load(tmp_path, ci_identity=identity, push_identity="workflow_pusher")
    assert _load(tmp_path, ci_identity="dispatcher", push_identity="workflow_pusher")


@pytest.mark.parametrize(("identity", "match"), WRONG_IDENTITIES)
def test_the_step_checks_the_identity_again(run_step, identity, match):
    host = FakeHost()

    with pytest.raises(ConfigError, match=match):
        run_step(host, spec={**SPEC, "ci_identity": identity})
    assert host.dispatched == []


@pytest.mark.parametrize(
    ("step", "project", "match"),
    [
        ({}, {"hosting": "gitlab"}, "loop l step 0: ci_run needs a code host"),
        ({"timeout": 0}, {}, "timeout"),
        ({"approval": False}, {}, "approval"),
        ({"ci_inputs": []}, {}, "ci_inputs"),
        ({"ref": "a..b"}, {}, "ref"),
        ({"optional_inputs": ["other"]}, {}, "optional_inputs"),
    ],
)
def test_a_wrong_step_is_refused_at_load(tmp_path, step, project, match):
    assert _load(tmp_path, STEP, **SPEC)
    with pytest.raises(ValueError, match=match):
        _load(tmp_path, {**STEP, **step}, **SPEC, **project)


@pytest.mark.parametrize("timeout", [0, -1, True, "60"])
def test_the_timeout_is_a_positive_number_of_seconds(timeout):
    errors = _STEP_VALIDATORS["ci_run"]({**STEP, "timeout": timeout}, "w", SPEC)

    assert len(errors) == 1 and "timeout" in errors[0]
    assert _STEP_VALIDATORS["ci_run"]({**STEP, "timeout": 1}, "w", SPEC) == []


def test_the_host_decides_about_the_workflow(run_step):
    """A host that needs no workflow gets a step without one; its refusal is a spec error like any other."""
    step = {k: v for k, v in STEP.items() if k != "workflow"}
    host = FakeHost(done("success"))

    result, _ = run_step(host, step)

    assert result["ok"] and host.dispatched[0][2] is None
    assert registry.intent_for(step, {"pr_head_ref": "x", "datasets": "a"}).startswith("Start CI run - on main")
    with pytest.raises(ConfigError, match="no such pipeline"):
        run_step(FakeHost(workflow_refusal="no such pipeline"), step)


@pytest.mark.parametrize("workflow", ["{name}", ""])
def test_a_workflow_is_a_literal_on_every_host(run_step, workflow):
    with pytest.raises(ConfigError, match="`workflow` must be a literal"):
        run_step(FakeHost(), {**STEP, "workflow": workflow})


def test_a_correct_step_is_valid_but_not_inside_verify():
    assert ci_run.validate_step(STEP, SPEC, "w") == []
    errors = _validate_step_verify({"checks": [STEP]}, "w", SPEC)
    assert any("verify check" in e for e in errors)


@pytest.mark.parametrize(
    ("step", "valid"),
    [
        (STEP, True),
        ({k: v for k, v in STEP.items() if k != "workflow"}, True),  # the host's rule, not the schema's
        ({k: v for k, v in STEP.items() if k != "ref"}, False),
        ({k: v for k, v in STEP.items() if k != "approval"}, False),
        ({**STEP, "approval": False}, False),
        ({"type": "shell", "cmd": "true", "approval": False}, True),
        ({**STEP, "ci_inputs": [{"kind": "coverage", "path": "coverage.xml"}]}, False),
        ({"type": "shell", "cmd": "true", "inputs": [{"kind": "coverage", "path": "coverage.xml"}]}, True),
        ({"type": "shell", "cmd": "true", "inputs": {"branch": "main"}}, False),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_the_schema_checks_the_step_keys(step, valid, nested):
    """``ci_inputs`` is a mapping; ``inputs`` stays the ``shell`` step's list of artifacts."""
    steps = [{"type": "verify", "checks": [step]}] if nested else [step]

    errors = validate_spec({"project": "p", "workdir": ".", "loops": {"l": {"steps": steps}}})

    assert (errors == []) is valid, errors


def test_the_approval_card_shows_the_filled_in_inputs():
    text = registry.intent_for({**STEP, "repo": "acme/app"}, {"pr_head_ref": "feat/x", "datasets": "a,b"})

    assert text == 'Start CI run eval.yml on main — acme/app (inputs: branch="feat/x", datasets="a,b")'
    assert "inputs: -" in registry.intent_for({**STEP, "ci_inputs": {}}, {})


def test_an_optional_input_without_its_variable_is_left_out_of_the_card_and_the_dispatch(run_step):
    step = {**STEP, "ci_inputs": {"branch": "{pr_head_ref}", "only": "{chosen}"}, "optional_inputs": ["only"]}
    unset, chosen = FakeHost(done("success")), FakeHost(done("success"))

    run_step(unset, step)
    run_step(chosen, step, chosen="a")

    assert unset.dispatched[0][-1] == {"branch": "feat/x"}
    assert chosen.dispatched[0][-1] == {"branch": "feat/x", "only": "a"}
    assert '(inputs: branch="feat/x")' in registry.intent_for(step, {"pr_head_ref": "feat/x"})
    # A value that looks like a placeholder is still shown: only an unset variable hides an input.
    assert 'only="{odd}"' in registry.intent_for(step, {"pr_head_ref": "feat/x", "chosen": "{odd}"})


def _card_inputs(step, ctx):
    """The inputs the approval card lists, read back from its text."""
    listed = registry.intent_for(step, ctx).partition("(inputs: ")[2].removesuffix(")")
    values, decoder = {}, json.JSONDecoder()
    while listed not in ("", "-"):
        name, _, rest = listed.partition("=")
        values[name], end = decoder.raw_decode(rest)
        listed = rest[end:].removeprefix(", ")
    return values


@pytest.mark.parametrize(
    "ctx",
    [
        {"pr_head_ref": "feat/x", "datasets": ""},
        {"pr_head_ref": "  feat/x\n", "datasets": " \t"},
        {"pr_head_ref": "", "datasets": ""},
        {"pr_head_ref": 'x", datasets="all', "datasets": "a, only=b"},
        {"pr_head_ref": "{datasets}", "datasets": "{run_id}"},
        {"pr_head_ref": "a\nb\u202ec", "datasets": "ä"},
    ],
)
def test_the_approval_card_lists_exactly_the_inputs_that_are_sent(run_step, ctx):
    host = FakeHost(done("success"))
    step = {**STEP, "ci_inputs": {**STEP["ci_inputs"], "flag": True}}

    _, used = run_step(host, step, **ctx)

    assert _card_inputs(step, used) == host.dispatched[0][-1]
    assert "\u202e" not in registry.intent_for(step, used)  # a character that reorders the line is shown escaped


class Killed(BaseException):
    """The run's worker dies: nothing after it runs, and the run record stays as it was stored."""


NAME = "ci_repeat"
EVAL = {**STEP, "name": "eval", "ci_inputs": {"attempt": "{run_id}"}}


@pytest.fixture
def attempt(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Run one attempt of a loop through the engine up to its end, or until ``Killed`` interrupts it."""
    monkeypatch.setattr(ci_run, "POLL_INTERVAL_S", 0)

    def run(host, *steps, retry_of="", kill=False):
        monkeypatch.setattr(ci_run, "ci_runner_host", lambda _spec, _remote: host)
        spec = {"name": NAME, "root": str(tmp_path), **SPEC, "loops": {"s": {"worktree": False}}}
        spec["loops"]["s"]["steps"] = list(steps or (EVAL,))
        (projects_dir / f"{NAME}.fabrikant.yaml").write_text(json.dumps(spec), encoding="utf-8")
        record = run_loop(NAME, "s", retry_of=retry_of, attempt=int(bool(retry_of)))
        while record["status"] == "needs_approval":
            approve_gate(NAME, record["id"])
            if kill:
                engine._enter_launcher_runner()  # in this thread: a dead pool worker would affect later tests
                with pytest.raises(Killed):
                    run_loop(NAME, "s", resume_id=record["id"])
                return STORE.reap(NAME, record["id"], error="process died")
            record = run_loop(NAME, "s", resume_id=record["id"])
        return stored_run(record["id"], NAME)

    return run


def _notes(record):
    """The CI run ids the ``ci_run`` steps of a run recorded."""
    return [json.loads(s["output"])["ci_run"]["run_id"] for s in record["steps"] if s["type"] == "ci_run"]


def test_a_retry_after_an_interrupt_waits_for_the_run_already_started(attempt):
    first_host, second_host, third_host = FakeHost(Killed()), FakeHost(Killed()), FakeHost(done("success"))

    first = attempt(first_host, kill=True)
    second = attempt(second_host, retry_of=first["id"], kill=True)
    third = attempt(third_host, retry_of=second["id"])

    assert first["failure_kind"] == "interrupted" and _notes(first) == ["9"]  # stored while the step waited
    assert third["status"] == "pass" and _notes(third) == ["9"]
    assert third["vars"]["ci_run_url"] == URL and third["vars"]["ci_conclusion"] == "success"
    assert [len(h.dispatched) for h in (first_host, second_host, third_host)] == [1, 0, 0]


@pytest.mark.parametrize("error", [Killed(), HostingError("HTTP 502"), OSError("reset"), HostingError("named no run")])
def test_a_start_with_an_unknown_outcome_is_not_repeated(attempt, error):
    first = attempt(FakeHost(dispatch_error=error), kill=isinstance(error, Killed))
    host = FakeHost()

    second = attempt(host, retry_of=first["id"])
    third = attempt(host, retry_of=second["id"])

    assert _notes(first) == _notes(second) == _notes(third) == [""]
    assert third["status"] == "fail" and "may have started" in third["steps"][0]["summary"]
    assert host.dispatched == []


OTHER_INPUTS = "earlier attempt started with other inputs"


@pytest.mark.parametrize(
    ("before", "after", "differ"),
    [
        ({"mode": "fast"}, {"mode": "fast"}, False),
        ({"a": "1", "b": "2"}, {"b": "2", "a": "1"}, False),
        ({"mode": "fast"}, {"mode": "full"}, True),
        ({"attempt": "{run_id}"}, {"attempt": "{run_id}"}, True),
    ],
)
@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_a_retry_with_other_inputs_says_whose_result_it_reports(attempt, before, after, differ, conclusion):
    first = attempt(FakeHost(Killed()), {**EVAL, "ci_inputs": before}, kill=True)
    second_host, third_host = FakeHost(Killed()), FakeHost(done(conclusion))

    second = attempt(second_host, {**EVAL, "ci_inputs": after}, retry_of=first["id"], kill=True)
    third = attempt(third_host, {**EVAL, "ci_inputs": after}, retry_of=second["id"])

    summary, log = third["steps"][0]["summary"], get_run_log_path(third["id"], NAME)
    assert log and (OTHER_INPUTS in log.read_text(encoding="utf-8")) is differ
    assert (OTHER_INPUTS in summary) is differ and f"finished: {conclusion}" in summary
    assert _notes(third) == ["9"]
    assert second_host.dispatched == third_host.dispatched == []


def test_the_start_note_holds_a_digest_and_not_the_inputs(attempt):
    record = attempt(FakeHost(done("success")), {**EVAL, "ci_inputs": {"mode": "secret-value"}})

    note = json.loads(record["steps"][0]["output"])["ci_run"]
    assert len(note["inputs_digest"]) == 64 and "secret-value" not in record["steps"][0]["output"]


def test_a_retry_reports_an_unknown_variable_although_a_run_was_started(attempt):
    first = attempt(FakeHost(Killed()), kill=True)
    host = FakeHost()

    second = attempt(host, {**EVAL, "ci_inputs": {"pr": "{no_such_variable}"}}, retry_of=first["id"])

    assert second["status"] != "pass" and "no_such_variable" in json.dumps(second["steps"][0])
    assert host.dispatched == []


@pytest.mark.parametrize("error", [HostingRefused(422, "HTTP 422: No ref found"), HostingConfigError("no identity")])
def test_a_retry_starts_again_after_a_definite_refusal(attempt, error):
    first = attempt(FakeHost(dispatch_error=error))
    host = FakeHost(done("success"))

    second = attempt(host, retry_of=first["id"])

    step = first["steps"][0]
    assert first["status"] == "fail" and step["failure_kind"] == "environment" and str(error) in step["summary"]
    assert not step.get("output")
    assert second["status"] == "pass" and _notes(second) == ["9"] and len(host.dispatched) == 1


def test_a_retry_after_a_timeout_waits_again(attempt, monkeypatch):
    host = FakeHost()
    monkeypatch.setattr(host, "ci_run", lambda *_: CiRun("9", URL))
    first = attempt(host, {**EVAL, "timeout": 1})

    second = attempt(FakeHost(done("success")), retry_of=first["id"])

    assert first["status"] == "fail" and "still going" in first["steps"][0]["summary"]
    assert second["status"] == "pass" and len(host.dispatched) == 1


@pytest.mark.parametrize("change", [{"workflow": "other.yml"}, {"ref": "v1"}, {"repo": "acme/other"}, {"name": "new"}])
def test_another_step_or_a_new_run_starts_its_own_ci_run(attempt, change):
    first = attempt(FakeHost(done("success")))
    changed, new_run = FakeHost(done("success")), FakeHost(done("success"))

    attempt(changed, {**EVAL, **change}, retry_of=first["id"])
    attempt(new_run)

    assert len(changed.dispatched) == len(new_run.dispatched) == 1


def test_steps_of_the_same_name_each_start_one_run(attempt):
    host, retry_host = FakeHost(done("success"), done("success")), FakeHost(done("success"), done("success"))

    first = attempt(host, EVAL, EVAL)
    second = attempt(retry_host, EVAL, EVAL, retry_of=first["id"])

    assert len(host.dispatched) == 2 and retry_host.dispatched == []
    assert first["status"] == second["status"] == "pass"


@pytest.mark.parametrize("output", ["", "text", "[]", "{}", '{"ci_run": 1}', '{"ci_run": {"other": "x"}}'])
def test_an_output_without_a_start_note_is_none(output):
    assert ci_run.StartNote.from_output(output) is None


@pytest.fixture
def github(tmp_path, monkeypatch):
    """The GitHub provider with a configured identity; returns the recorded calls and the answers to give."""
    key = tmp_path / "key.pem"
    key.write_text("dummy")
    for name, value in (("APP_ID", "1"), ("APP_KEY_FILE", str(key)), ("INSTALLATION_ID", "7")):
        monkeypatch.setenv(f"DISPATCHER_{name}", value)
    monkeypatch.setattr(ghapp, "make_jwt", lambda app_id, key: "jwt")
    calls: list[dict] = []
    answers: list = []

    def api(method, url, token, payload=None, accept=None, *, scheme="token", api_version=None):
        if url.endswith("/access_tokens"):
            calls.append({"permissions": payload["permissions"], "repositories": payload["repositories"]})
            return {"token": "ghs_dispatch_token_value"}
        calls.append({"method": method, "url": url, "token": token, "payload": payload, "version": api_version})
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gitops, "_gh_api", api)
    return calls, answers


def test_github_dispatches_with_a_token_for_actions_only(github):
    calls, answers = github
    answers.append({"workflow_run_id": 9, "html_url": URL})

    run = GitHubProvider().start_ci_run("acme/app", "dispatcher", "eval.yml", "main", {"branch": "feat/x"})

    assert run == CiRun("9", URL)
    assert calls[0] == {"permissions": DISPATCH_PERMISSIONS, "repositories": ["app"]}
    assert set(DISPATCH_PERMISSIONS) == {"actions", "metadata"}
    assert calls[1]["url"] == "https://api.github.com/repos/acme/app/actions/workflows/eval.yml/dispatches"
    assert calls[1]["payload"] == {"ref": "main", "inputs": {"branch": "feat/x"}}
    assert calls[1]["version"] == DISPATCH_API_VERSION and calls[1]["token"] == "ghs_dispatch_token_value"


def test_github_starts_nothing_without_a_workflow_file(github):
    calls, _ = github

    with pytest.raises(HostingConfigError, match="workflow file name"):
        GitHubProvider().start_ci_run("acme/app", "dispatcher", None, "main", {})
    assert calls == []


def test_github_reads_a_run_with_a_read_only_token(github):
    calls, answers = github
    answers += [
        {"status": "in_progress", "conclusion": None, "html_url": URL},
        {"status": "completed", "conclusion": "failure", "html_url": URL},
    ]
    host = GitHubProvider()

    assert host.ci_run("acme/app", "dispatcher", "9") == CiRun("9", URL)
    assert host.ci_run("acme/app", "dispatcher", "9") == done("failure")
    assert calls[0]["permissions"] == RUN_READ_PERMISSIONS and calls[1]["url"].endswith("/actions/runs/9")


@pytest.mark.parametrize(
    ("raw", "conclusion"),
    [
        ("success", CiConclusion.SUCCESS),
        ("failure", CiConclusion.FAILURE),
        ("cancelled", CiConclusion.CANCELED),
        ("timed_out", CiConclusion.OTHER),
        ("skipped", CiConclusion.OTHER),
        ("a_new_value", CiConclusion.OTHER),
        (None, CiConclusion.OTHER),
    ],
)
def test_github_maps_its_conclusions(github, raw, conclusion):
    _, answers = github
    answers.append({"status": "completed", "conclusion": raw, "html_url": URL})

    run = GitHubProvider().ci_run("acme/app", "dispatcher", "9")

    assert run == CiRun("9", URL, completed=True, conclusion=conclusion, raw_conclusion=raw or "")


def test_github_masks_the_token_of_a_ci_identity(github, monkeypatch):
    _, answers = github
    answers.append({"status": "in_progress", "html_url": URL})
    registered: list[str] = []
    monkeypatch.setattr("fabrikant.secrets.register_secret", registered.append)

    GitHubProvider().ci_run("acme/app", "dispatcher", "9")

    assert registered == ["ghs_dispatch_token_value"]


def test_github_errors_are_hosting_errors_with_the_message(github):
    _, answers = github
    answers += [http_error(422, body=json.dumps({"message": "Unexpected inputs provided"}).encode()), {}]
    host = GitHubProvider()

    with pytest.raises(HostingError, match="HTTP 422: Unexpected inputs provided"):
        host.start_ci_run("acme/app", "dispatcher", "eval.yml", "main", {})
    with pytest.raises(HostingError, match="named no run"):
        host.start_ci_run("acme/app", "dispatcher", "eval.yml", "main", {})


def _start(host):
    return host.start_ci_run("acme/app", "dispatcher", "eval.yml", "main", {})


@pytest.mark.parametrize(
    ("status", "refused"),
    [(401, True), (403, True), (404, True), (422, True), (429, False), (500, False), (502, False)],
)
@pytest.mark.parametrize("minting", [False, True])
def test_github_tells_a_refused_start_from_an_unknown_one(github, monkeypatch, status, refused, minting):
    _, answers = github
    error = http_error(status, body=b'{"message": "GitHub says no"}')
    answers.append(error)
    if minting:

        def no_token(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(gitops, "_gh_api", no_token)

    with pytest.raises(HostingError, match="GitHub says no") as caught:
        _start(GitHubProvider())

    assert isinstance(caught.value, HostingRefused) is refused


RATE_LIMITED = {"X-RateLimit-Remaining": "0"}


@pytest.mark.parametrize(
    ("status", "headers", "permanent"),
    [
        (401, None, True),
        (403, None, True),
        (404, None, True),
        (403, RATE_LIMITED, False),
        (429, None, False),
        (500, None, False),
        (503, None, False),
    ],
)
def test_github_tells_a_permanent_read_error_from_a_passing_one(github, status, headers, permanent):
    _, answers = github
    answers.append(http_error(status, headers=headers))

    with pytest.raises(HostingError, match=f"HTTP {status}") as caught:
        GitHubProvider().ci_run("acme/app", "dispatcher", "9")

    assert isinstance(caught.value, HostingRefused) is permanent


def test_github_refuses_a_rate_limited_start(github):
    _, answers = github
    answers.append(http_error(403, headers=RATE_LIMITED))

    with pytest.raises(HostingRefused, match="HTTP 403"):  # nothing was started, unlike a read it is not repeated
        _start(GitHubProvider())


def test_github_leaves_a_start_without_an_answer_or_a_run_id_unknown(github):
    _, answers = github
    answers += [{}, ConnectionResetError("reset")]

    with pytest.raises(HostingError, match="named no run") as caught:
        _start(GitHubProvider())
    assert not isinstance(caught.value, HostingRefused)
    with pytest.raises(ConnectionResetError):
        _start(GitHubProvider())


def test_github_names_a_missing_identity_and_a_refused_token(github, monkeypatch):
    with pytest.raises(HostingConfigError, match="^identity 'other' is not configured: missing .*OTHER_APP_ID"):
        GitHubProvider().ci_run("acme/app", "other", "9")

    def refused(*_args, **_kwargs):
        raise http_error(422, body=b'{"message": "permission not granted"}')

    monkeypatch.setattr(gitops, "_gh_api", refused)
    with pytest.raises(HostingError, match="permission not granted"):
        GitHubProvider().ci_run("acme/app", "dispatcher", "9")
