"""The ``spec_change`` kind's parts (ADR 0078, "Stage 3: ``spec_change``"): the subject, secrets, masking, sources."""

from __future__ import annotations

import pytest
import yaml

from fabrikant import config, specs
from fabrikant.decisions import kinds, spec_change
from fabrikant.decisions.kinds import EffectClass
from fabrikant.decisions.model import RequestInvalid
from fabrikant.secrets import MASKED_VALUE, REDACTED, redact_for_agent

TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv(spec_change.KUBERNETES_ENV, raising=False)


@pytest.fixture
def project(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    path = projects_dir / "p.fabrikant.yaml"
    path.write_text(f"name: p\nroot: {root}\nloops:\n  build:\n    steps:\n      - {{type: shell, cmd: make}}\n")
    return path


def test_registered_as_an_external_kind_with_a_reconciler():
    kind = kinds.get_kind("spec_change")
    assert kind.effect is EffectClass.EXTERNAL and kind.blocks is False
    assert type(kind).find_applied is not kinds.Kind.find_applied


@pytest.mark.parametrize(
    ("base", "new", "refused"),
    [
        ("a: 1\n", f"a: 1\nb: {TOKEN}\n", True),  # a secret-shaped value
        ("a: 1\n", f"a: 1\n# {TOKEN}\n", True),  # also in a comment
        ("a: 1\n", "a: 1\napi_key: literal-value\n", True),  # a literal under a secret key
        ("a: 1\n", "a: 1\napi_key: ${API_KEY}\n", False),  # a reference
        (f"t: {TOKEN}\n", "t: x\n", False),  # removing one
        (f"api_key: {TOKEN}\nb: 1\n", f"api_key: {TOKEN}\nb: 2\n", False),  # keeping one
        ("max_tokens: 1\n", "max_tokens: 2\n", False),  # not a secret key
    ],
)
def test_introduced_secrets(base, new, refused):
    assert bool(spec_change.introduced_secrets(base, new)) is refused


def test_unmask_takes_the_base_value_and_refuses_a_mask_without_one():
    base = {"l": {"env": {"TOKEN": "s3cret"}, "steps": [{"cmd": "a"}]}}
    assert spec_change._unmask({"l": {"env": {"TOKEN": MASKED_VALUE}}}, base) == {"l": {"env": {"TOKEN": "s3cret"}}}
    with pytest.raises(RequestInvalid):
        spec_change._unmask({"l": {"env": {"NEW": MASKED_VALUE}}}, base)


# A bearer token of no known prefix: only the `Bearer …` pattern masks it, to `Bearer [REDACTED]`.
BEARER = "Zx9" + "q7" * 12
OTHER_BEARER = "Yw8" + "p6" * 12


@pytest.fixture
def curl_project(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    path = projects_dir / "p.fabrikant.yaml"
    path.write_text(
        f"name: p\nroot: {root}\nloops:\n  build:\n    steps:\n"
        f"      - type: shell\n        cmd: \"curl -H 'Authorization: Bearer {BEARER}' https://hooks.example/x\"\n"
        "      - {type: shell, cmd: make}\n"
    )
    return path


def _as_read(path):
    """The spec as the copilot reads it (get_spec raw, masked for agents)."""
    return redact_for_agent(yaml.safe_load(path.read_text()))


def test_a_pattern_masked_value_echoed_back_keeps_the_secret(curl_project):
    """H1 (curl reproduction): the copilot sends the loop it read, the masked header included, plus a new step. The
    unchanged command keeps its token; the mask is never written."""
    loops = _as_read(curl_project)["loops"]
    read_cmd = loops["build"]["steps"][0]["cmd"]
    assert REDACTED in read_cmd and BEARER not in read_cmd
    loops["build"]["steps"].append({"type": "shell", "cmd": "make test"})

    subject = spec_change.build_subject(
        {"base_hash": specs.spec_hash(curl_project), "patch": {"loops": loops}}, project="p"
    )
    assert f"Bearer {BEARER}" in subject["content"] and REDACTED not in subject["content"]
    assert "make test" in subject["content"]


def test_a_masked_value_in_a_changed_text_is_refused(curl_project):
    """The copilot changes the URL of the command that holds the masked token: the token cannot be put back."""
    loops = _as_read(curl_project)["loops"]
    loops["build"]["steps"][0]["cmd"] = loops["build"]["steps"][0]["cmd"].replace("/x", "/y")
    with pytest.raises(RequestInvalid, match="re-enter"):
        spec_change.build_subject({"base_hash": specs.spec_hash(curl_project), "patch": {"loops": loops}}, project="p")


def test_a_pattern_mask_on_a_changed_line_of_the_content_is_refused(curl_project):
    base = curl_project.read_text()
    content = base.replace(BEARER, REDACTED).replace("cmd: make}", "cmd: make all}")
    with pytest.raises(RequestInvalid, match="masked value"):
        spec_change.build_subject({"base_hash": specs.spec_hash(curl_project), "content": content}, project="p")


def test_the_review_diff_marks_a_secret_that_changed_behind_its_mask():
    """Both sides mask to `Bearer [REDACTED]`: the diff still shows the line, marked."""
    base = f"cmd: curl -H 'Authorization: Bearer {BEARER}'\nother: 1\n"
    new = f"cmd: curl -H 'Authorization: Bearer {OTHER_BEARER}'\nother: 1\n"
    diff = spec_change.diff_lines(base, new)
    changed = [ln for ln in diff if ln.startswith(("-", "+"))]
    shown = spec_change.mask_line(base.splitlines()[0])
    assert shown == spec_change.mask_line(new.splitlines()[0]) and REDACTED in shown
    assert changed == ["-" + shown, "+" + shown + "  ⚠ secret value changed"]
    assert not any(BEARER in ln or OTHER_BEARER in ln or "\x00" in ln for ln in diff)
    assert spec_change.diff_lines(base, base) == []


def _two_deploys(named: bool) -> dict:
    steps = [
        {"type": "shell", "cmd": "deploy", "env": {"TOKEN": "tok-aaaaaaaaaaaa"}},
        {"type": "shell", "cmd": "deploy", "env": {"TOKEN": "tok-bbbbbbbbbbbb"}},
    ]
    if named:
        steps[0]["name"], steps[1]["name"] = "eu", "us"
    return {"build": {"steps": steps}}


def test_unmask_matches_list_items_not_positions():
    """H2: steps swapped keep their own secrets (by `name`, or as the one element equal once masked)."""
    base = {
        "build": {
            "steps": [
                {"type": "shell", "cmd": "deploy eu", "env": {"TOKEN": "tok-aaaaaaaaaaaa"}},
                {"type": "shell", "cmd": "deploy us", "env": {"TOKEN": "tok-bbbbbbbbbbbb"}},
            ]
        }
    }
    read = redact_for_agent(base)
    swapped = {"build": {"steps": list(reversed(read["build"]["steps"]))}}
    assert spec_change._unmask(swapped, base) == {"build": {"steps": list(reversed(base["build"]["steps"]))}}

    named = _two_deploys(named=True)
    read = redact_for_agent(named)
    swapped = {"build": {"steps": list(reversed(read["build"]["steps"]))}}
    assert spec_change._unmask(swapped, named) == {"build": {"steps": list(reversed(named["build"]["steps"]))}}


def test_unmask_refuses_a_masked_value_that_moved():
    """Two steps that read the same once masked, swapped: which secret belongs where is unknown — refused."""
    base = _two_deploys(named=False)
    read = redact_for_agent(base)
    swapped = {"build": {"steps": list(reversed(read["build"]["steps"]))}}
    with pytest.raises(RequestInvalid, match="re-enter"):
        spec_change._unmask(swapped, base)
    moved = {"build": {"steps": [{**read["build"]["steps"][0], "cmd": "deploy everywhere"}]}}
    with pytest.raises(RequestInvalid, match="re-enter"):
        spec_change._unmask(moved, base)


def test_swapped_steps_with_different_tokens_keep_them_in_the_written_spec(projects_dir, tmp_path):
    """H2 end to end: the copilot reorders two steps that carry different tokens."""
    root = tmp_path / "root"
    root.mkdir()
    path = projects_dir / "p.fabrikant.yaml"
    doc = {"name": "p", "root": str(root), "loops": _two_deploys(named=True)}
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    loops = _as_read(path)["loops"]
    loops["build"]["steps"].reverse()

    subject = spec_change.build_subject({"base_hash": specs.spec_hash(path), "patch": {"loops": loops}}, project="p")
    steps = yaml.safe_load(subject["content"])["loops"]["build"]["steps"]
    assert [(s["name"], s["env"]["TOKEN"]) for s in steps] == [("us", "tok-bbbbbbbbbbbb"), ("eu", "tok-aaaaaaaaaaaa")]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("${TOKEN}", True),
        ("$TOKEN", True),
        ("env:TOKEN", True),
        ("{{ vars.token }}", True),
        ("{{a}}b}}", True),
        ("  ${TOKEN}  ", True),
        ("$9", False),
        ("${}", False),
        ("${a}b}", False),
        ("{{a\nb}}", False),
        ("literal", False),
    ],
)
def test_reference_values(value, expected):
    assert spec_change._is_reference(value) is expected


def test_mask_line_fingerprints_secret_keys_and_keeps_references():
    masked = spec_change.mask_line(f"    API_TOKEN: {TOKEN}")
    assert TOKEN not in masked and masked.startswith("    API_TOKEN: ***redacted#")
    assert spec_change.mask_line(f"    API_TOKEN: {TOKEN}") == masked  # stable within the process: diffable
    assert spec_change.mask_line("    API_TOKEN: ${API_TOKEN}") == "    API_TOKEN: ${API_TOKEN}"
    assert spec_change.mask_line("    cmd: make") == "    cmd: make"
    assert TOKEN not in spec_change.mask_line(f"    cmd: curl -H 'Authorization: Bearer {TOKEN}'")


def test_summarize():
    base = "name: p\nloops:\n  a: {x: 1}\n  b: {x: 1}\n"
    new = "name: p\ndescription: d\nloops:\n  a: {x: 2}\n  c: {x: 1}\n"
    assert spec_change.summarize(base, new) == [
        "loop a changed",
        "loop b removed",
        "loop c added",
        "field description changed",
    ]
    assert spec_change.summarize(base, base + "# comment\n") == ["text changed (comments or formatting)"]


def test_build_subject_is_complete(project):
    subject = spec_change.build_subject(
        {"base_hash": specs.spec_hash(project), "patch": {"description": "d"}, "reason": " why "}, project="p"
    )
    assert subject["spec"] == {"project": "p", "source": "projects_dir", "path": "p.fabrikant.yaml", "repo": ""}
    assert subject["base"] == project.read_text() and "description: d" in subject["content"]
    assert subject["result_hash"] == spec_change._sha(subject["content"]) and subject["reason"] == "why"
    assert subject["source_revision"] == "" and subject["changes"] == ["field description changed"]


@pytest.mark.parametrize(
    ("subject", "message"),
    [
        ({"base_hash": "", "patch": {"description": "d"}}, "base_hash"),
        ({"base_hash": "x", "patch": {"description": "d"}, "content": "x"}, "either"),
        ({"base_hash": "0" * 64, "patch": {"description": "d"}}, "changed since"),
        ({"patch": {"loops": {"x": {"steps": [{"type": "nope"}]}}}}, "invalid"),
        ({"patch": {"max_parallel": "many"}}, "invalid"),
        ({"content": "name: other\nroot: /\nloops:\n  a:\n    steps:\n      - {type: shell, cmd: x}\n"}, "rename"),
        ({"content": f"name: p\nroot: /tmp\nloops: {{}}\n# {MASKED_VALUE}\n"}, "masked"),
    ],
)
def test_build_subject_refuses(project, subject, message):
    subject = {"base_hash": specs.spec_hash(project), **subject}
    with pytest.raises(RequestInvalid, match=message):
        spec_change.build_subject(subject, project="p")


def test_build_subject_refuses_no_change_and_too_large(project, monkeypatch):
    h = specs.spec_hash(project)
    with pytest.raises(RequestInvalid, match="as it is"):
        spec_change.build_subject({"base_hash": h, "content": project.read_text()}, project="p")
    monkeypatch.setattr(spec_change, "MAX_CONTENT_BYTES", 10)
    with pytest.raises(RequestInvalid, match="larger"):
        spec_change.build_subject({"base_hash": h, "patch": {"description": "d"}}, project="p")


def test_projects_dir_is_refused_on_kubernetes(project, monkeypatch):
    monkeypatch.setenv(spec_change.KUBERNETES_ENV, "10.0.0.1")
    with pytest.raises(RequestInvalid, match="Kubernetes"):
        spec_change.spec_source("p")


def test_a_bundled_spec_cannot_change(tmp_path, monkeypatch):
    bundled = config.BUNDLED_PROJECTS_DIR
    bundled.mkdir(parents=True)
    (bundled / "demo.fabrikant.yaml").write_text(f"name: demo\nroot: {tmp_path}\nloops: {{}}\n")
    with pytest.raises(RequestInvalid, match="neither"):
        spec_change.spec_source("demo")
    with pytest.raises(RequestInvalid, match="unknown project"):
        spec_change.spec_source("nope")


@pytest.mark.parametrize("request_id", ["main", "dr_../../main", "dr_ABC", "dr_1234567\nx", "dr_"])
def test_a_target_request_writes_only_its_own_branch(request_id):
    """M5: the branch is written outside the push service, so anything but fabrikant/spec-change/<request id> is
    refused before the host is asked."""
    import dataclasses

    from fabrikant.decisions.model import DecisionRequest

    req = DecisionRequest(
        id="dr_" + "a" * 24, kind="spec_change", source="s", subject={}, requested_by="s", requested_at="t"
    )
    assert spec_change.branch_name(req) == "fabrikant/spec-change/dr_" + "a" * 24
    with pytest.raises(RequestInvalid, match="fabrikant/spec-change"):
        spec_change.branch_name(dataclasses.replace(req, id=request_id))


def test_spec_change_refuses_duplicate_yaml_keys(project):
    """A duplicate mapping key is refused wherever the spec is read: in the new content, and in the base spec on
    disk (the issue scenario — a script copied a block and duplicated a loop name) for both a content and a patch
    proposal. The refusal names the key and both line numbers."""
    clean = project.read_text(encoding="utf-8")
    duplicated = clean + "  build:\n    steps:\n      - {type: shell, cmd: make2}\n"
    # 1. the new content repeats a loop name → refused by the validation of the content
    with pytest.raises(RequestInvalid, match="Duplicate YAML key 'build'"):
        spec_change.build_subject({"base_hash": specs.spec_hash(project), "content": duplicated}, project="p")
    # 2. the base spec on disk holds the duplicate → refused while the secrets analysis parses the base
    project.write_text(duplicated, encoding="utf-8")
    with pytest.raises(RequestInvalid, match="Duplicate YAML key 'build'"):
        spec_change.build_subject({"base_hash": specs.spec_hash(project), "content": clean}, project="p")
    # 3. same broken base, a patch proposal → refused when the base document is read for unmasking
    with pytest.raises(RequestInvalid, match="Duplicate YAML key 'build'"):
        spec_change.build_subject({"base_hash": specs.spec_hash(project), "patch": {"description": "d"}}, project="p")
