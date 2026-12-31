"""Step: shell — substitution, env mechanism, failure, timeout.

Most important part: untrusted text (LLM output) belongs in `env:` in shell steps,
not as an inline substitution in the command (shell injection: quotes/backticks/
newlines break the shell semantics → silent no-op or command substitution).
Regression: issue #62 (add-acceptance step in the triage loop).
"""

import os
import subprocess
import time

import pytest

from fabrikant import secrets
from fabrikant.steps import _step_shell
from fabrikant.steps import shell as shell_step

NOOP = lambda m: None  # noqa: E731


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """Step tests mock the runtime/sandbox; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


def _ctx(tmp_path, **extra):
    return {"workdir": str(tmp_path), **extra}


# ---------------------------------------------------------------- Basics
def test_shell_pass(tmp_path):
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo hello"}, NOOP)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert "hello" in res["output"]


def test_shell_fail_exit_code(tmp_path):
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo oops >&2; exit 3"}, NOOP)
    assert res["ok"] is False
    assert res["exit_code"] == 3
    assert "oops" in res["output"]


def test_shell_fail_summary_names_last_failure_marker(tmp_path):
    """Regression: stdout ended with a green partial result, the verdict was on stderr."""
    cmd = "echo '3 failed, 10 passed'; echo '851 passed'; echo 'warning: noise' >&2; echo 'red: src/a' >&2; exit 1"
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, NOOP)
    assert res["summary"] == "exit 1: red: src/a"


def test_shell_fail_summary_without_marker_uses_last_stdout_line(tmp_path):
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo first; echo last; exit 2"}, NOOP)
    assert res["summary"] == "exit 2: last"


def test_shell_long_failure_output_keeps_head_and_tail(tmp_path, monkeypatch):
    monkeypatch.setattr("fabrikant.excerpt.cap_output.__defaults__", (200,))
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo START; seq 1 500; echo VERDICT; exit 1"}, NOOP)
    assert res["output"].startswith("START") and res["output"].rstrip().endswith("VERDICT")
    assert "characters omitted" in res["output"]


def test_shell_long_failure_output_keeps_marker_in_the_middle(tmp_path, monkeypatch):
    """Regression: the cap cut the middle before the engine looked for a failure marker — the
    traceback and its diagnostic lines vanished from the record and the log excerpt."""
    from fabrikant.excerpt import failure_excerpt

    monkeypatch.setattr("fabrikant.excerpt.cap_output.__defaults__", (2000,))
    cmd = (
        "seq 1 2000; echo 'Traceback (most recent call last):'; echo '  File \"app.py\", line 3';"
        " echo 'ZeroDivisionError: boom'; seq 1 2000; exit 1"
    )
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, NOOP)
    assert len(res["output"]) < 2200
    for line in ("Traceback (most recent call last):", "ZeroDivisionError: boom"):
        assert line in res["output"]
        assert line in failure_excerpt(res["output"]).render()


def test_cap_output_short_and_empty_unchanged():
    from fabrikant.excerpt import cap_output

    assert cap_output(None) == "" and cap_output("abc", 3) == "abc"
    assert cap_output("abcdefghij", 4) == "ab\n…[6 characters omitted]…\nij"


def test_shell_inline_substitution(tmp_path):
    res = _step_shell(_ctx(tmp_path, issue_number="62"), {"type": "shell", "cmd": "echo issue {issue_number}"}, NOOP)
    assert res["ok"] is True
    assert "issue 62" in res["output"]


def test_shell_unknown_var_stays_literal(tmp_path):
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo {no_var}"}, NOOP)
    assert res["ok"] is True
    assert "{no_var}" in res["output"]


def test_shell_script_path_is_relative_to_spec(tmp_path):
    spec_dir = tmp_path / "project"
    script = spec_dir / "scripts" / "print-value.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\necho spec-script\n")
    res = _step_shell(
        _ctx(tmp_path, spec_path=str(spec_dir / "fabrikant.yaml")),
        {"type": "shell", "cmd": "sh scripts/print-value.sh"},
        NOOP,
    )
    assert res["ok"] is True
    assert "spec-script" in res["output"]


def _same_named_helper(tmp_path):
    """Spec directory and worktree both ship `scripts/which.sh` (e.g. a PR adds a same-named helper)."""
    spec_dir = tmp_path / "project"
    (spec_dir / "scripts").mkdir(parents=True)
    (spec_dir / "scripts" / "which.sh").write_text("echo spec-copy\n")
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "which.sh").write_text("echo worktree-copy\n")
    return {"workdir": str(work), "spec_path": str(spec_dir / "fabrikant.yaml")}, spec_dir


def test_shell_host_runs_spec_helper_not_worktree_copy(tmp_path, monkeypatch):
    """Host provenance: the trusted spec-directory helper runs, never a same-named script from the
    worktree (a PR could ship one that would then run on the host with tokens)."""
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    ctx, _ = _same_named_helper(tmp_path)
    for step in (
        {"type": "shell", "cmd": "sh scripts/which.sh"},
        {"type": "shell", "cmd": "sh scripts/which.sh", "sandboxed": True},
    ):
        res = _step_shell(ctx, step, NOOP)
        assert res["ok"] is True
        assert "spec-copy" in res["output"] and "worktree-copy" not in res["output"]


def test_shell_logs_rewritten_script_and_warns_on_different_worktree_copy(tmp_path, monkeypatch):
    """The run log shows which trusted path replaced each reference and warns about the side effect."""
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    ctx, spec_dir = _same_named_helper(tmp_path)
    messages: list[str] = []
    _step_shell(ctx, {"type": "shell", "cmd": "sh scripts/which.sh"}, messages.append)
    log = "\n".join(messages)
    assert str(spec_dir / "scripts" / "which.sh") in log
    assert "⚠" in log
    assert str(tmp_path / "work" / "scripts" / "which.sh") in log


def test_shell_sandboxed_keeps_worktree_helper_relative(tmp_path, monkeypatch):
    """In the sandbox the worktree's own copy runs (the code under test); the spec checkout's absolute
    path would not exist in the container."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    ctx, spec_dir = _same_named_helper(tmp_path)
    res = _step_shell(ctx, {"type": "shell", "cmd": "sh scripts/which.sh", "sandboxed": True}, NOOP)
    assert res["ok"] is True
    assert calls[0]["cmd"] == "sh scripts/which.sh" and str(spec_dir) not in calls[0]["cmd"]


def test_shell_sandbox_mounts_resolved_spec_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    spec = tmp_path / "spec"
    helper = spec / "scripts" / "check.sh"
    helper.parent.mkdir(parents=True)
    helper.write_text("echo ok\n")
    work = tmp_path / "work"
    work.mkdir()
    _step_shell(
        {"workdir": str(work), "spec_path": str(spec / "spec.yaml")},
        {"type": "shell", "cmd": "sh scripts/check.sh", "sandboxed": True},
        NOOP,
    )
    assert calls[0]["helper_files"] == (str(helper),)


def test_shell_sandbox_mounts_explicit_helpers_without_naming_them_in_cmd(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    spec = tmp_path / "spec"
    scripts = spec / "scripts"
    scripts.mkdir(parents=True)
    main = scripts / "scan.sh"
    companion = scripts / "probe.py"
    bare = scripts / "report.py"
    main.write_text("echo ok\n")
    companion.write_text("print(1)\n")
    bare.write_text("print(2)\n")
    work = tmp_path / "work"
    work.mkdir()
    _step_shell(
        {"workdir": str(work), "spec_path": str(spec / "spec.yaml")},
        {
            "type": "shell",
            "cmd": "sh scripts/scan.sh",
            "sandboxed": True,
            "helpers": ["scripts/probe.py", "report.py"],
        },
        NOOP,
    )
    assert calls[0]["helper_files"] == (str(main), str(companion), str(bare))


def test_shell_timeout(tmp_path):
    """Timeout raises subprocess.TimeoutExpired (caught by the engine)."""
    import subprocess

    with pytest.raises(subprocess.TimeoutExpired):
        _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "sleep 5", "timeout": 1}, NOOP)


def test_shell_timeout_kills_process_tree(tmp_path, monkeypatch):
    """The host shell path starts the command through procs.run_group with the step timeout
    and propagates its TimeoutExpired."""
    from fabrikant import procs, sandbox

    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    calls: list[tuple[list[str], float, str]] = []

    def fake_run_group(argv, *, timeout: float, cwd: str, **kwargs):
        calls.append((list(argv), timeout, cwd))
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(procs, "run_group", fake_run_group)
    step = {"type": "shell", "cmd": "echo hi", "timeout": 7}
    with pytest.raises(subprocess.TimeoutExpired):
        _step_shell(_ctx(tmp_path), step, NOOP)
    assert calls == [(["sh", "-c", "echo hi"], 7, str(tmp_path))]


# ---------------------------------------------------------------- env mechanism
def test_shell_env_substitution(tmp_path):
    res = _step_shell(
        _ctx(tmp_path, label="ready to develop"),
        {"type": "shell", "env": {"lbl": "{label}"}, "cmd": 'echo "$lbl"'},
        NOOP,
    )
    assert res["ok"] is True
    assert "ready to develop" in res["output"]


def test_shell_env_carries_run_id(tmp_path):
    """Every shell step's env carries FABRIKANT_RUN_ID (this run) — `pr-status.py review-check`
    scopes its posted check by it (#608); a step's own env: entry wins."""
    res = _step_shell(_ctx(tmp_path, run_id="r-608"), {"type": "shell", "cmd": 'echo "$FABRIKANT_RUN_ID"'}, NOOP)
    assert res["ok"] is True and "r-608" in res["output"]
    step = {"type": "shell", "env": {"FABRIKANT_RUN_ID": "own"}, "cmd": 'echo "$FABRIKANT_RUN_ID"'}
    res = _step_shell(_ctx(tmp_path, run_id="r-608"), step, NOOP)
    assert res["ok"] is True and "own" in res["output"]


def test_shell_env_carries_untrusted_text_safely(tmp_path):
    """Untrusted text (newlines, quotes, backticks, $ sequences) stays intact via env:.

    Regression (issue #62): the triage loop substituted LLM `acceptance_criteria`
    inline into the shell command → depending on the LLM wording, a silent no-op (exit 0)
    or command substitution. Via `env:` the text is a single, inert
    argument — the shell does not interpret it.
    """
    # Contains all triggers from issue #62: backticks, quotes with a newline in an
    # unquoted region (mangles inline words), $ sequences, single quotes.
    evil = (
        "- Criterion 1 with `touch " + str(tmp_path / "pwned") + '` and "Quote\n'
        "onwards" + "\" and 'Single' and $HOME and $(echo injected)\n"
        "- Criterion 3"
    )
    out = tmp_path / "out.txt"
    step = {
        "type": "shell",
        "env": {"criteria": "{criteria}"},
        "cmd": 'if [ -n "$criteria" ]; then printf "%s" "$criteria" > out.txt; fi',
    }
    res = _step_shell(_ctx(tmp_path, criteria=evil), step, NOOP)
    assert res["ok"] is True
    assert out.read_text() == evil, "Text must be preserved byte-for-byte ($() stays literal)"
    assert not (tmp_path / "pwned").exists(), "Backtick command must not be executed"


# ---------------------------------------------------------------- Inline-Guard (fail-fast)
def test_shell_fails_on_placeholder_env_key_collision(tmp_path):
    """Mixed pattern (inline placeholder in cmd collides with an env: key) → fail-fast (issue #62).

    Warning alone is not enough: the warning is ignorable and the
    inline substitution would still run. The step must fail clearly.
    """
    emitted = []
    marker = tmp_path / "ran"
    res = _step_shell(
        _ctx(tmp_path, label="ready to develop"),
        {"type": "shell", "env": {"lbl": "{label}"}, "cmd": f"touch {marker}; echo $lbl {{lbl}}"},
        emitted.append,
    )
    assert res["ok"] is False
    assert res["exit_code"] == 1
    assert "env:" in res["summary"]
    assert "{lbl}" in res["summary"], "The colliding placeholder must be named in the error message"
    assert res.get("reason") == "placeholder-env-clash", "Machine-readable error code for automation"
    assert not marker.exists(), "Command must not be executed"
    assert any("ERROR" in m and "env:" in m for m in emitted), "Mixed pattern must be reported as ERROR"


def test_shell_allows_unrelated_inline_placeholders_with_env(tmp_path):
    """env: + inline placeholders WITHOUT a collision with env: keys → allowed.

    Trusted placeholders ({issue_number}) may stand inline even
    when the same step uses env: for untrusted values (trust policy, ADR 0008).
    """
    emitted = []
    res = _step_shell(
        _ctx(tmp_path, issue_number="62", criteria="Criterion 1"),
        {"type": "shell", "env": {"criteria": "{criteria}"}, "cmd": 'echo issue {issue_number} "$criteria"'},
        emitted.append,
    )
    assert res["ok"] is True
    assert "issue 62" in res["output"]
    assert "Criterion 1" in res["output"]
    assert not any("ERROR" in m for m in emitted), "No guard trigger without a collision"


def test_shell_guard_allows_inline_placeholder_absent_from_env(tmp_path):
    """Inline placeholder that does NOT occur in env: (even untrusted) → allowed.

    The guard only detects collisions (placeholders ∩ env: keys of the same
    step). Whether a placeholder is trusted, the runtime cannot
    know — the trust policy governs that (shell.py docstring, ADR 0008):
    LLM/issue context belongs in env:, not in cmd. Without a collision the
    substitution proceeds as usual.
    """
    emitted = []
    res = _step_shell(
        _ctx(tmp_path, criteria="Criterion 1", label="ready"),
        {"type": "shell", "env": {"lbl": "{label}"}, "cmd": 'echo "{criteria}" "$lbl"'},
        emitted.append,
    )
    assert res["ok"] is True
    assert "Criterion 1" in res["output"], "Substitution proceeds (no collision case)"
    assert not any("ERROR" in m for m in emitted), "No guard trigger without a collision with env: keys"


def test_shell_guard_ignores_literal_braces(tmp_path):
    """Literal braces that are NOT a placeholder (e.g. JSON) → no guard trigger."""
    emitted = []
    res = _step_shell(
        _ctx(tmp_path),
        {"type": "shell", "env": {"lbl": "x"}, "cmd": 'echo \'{"a": 1}\' "$lbl"'},
        emitted.append,
    )
    assert res["ok"] is True
    assert not any("ERROR" in m for m in emitted)


def test_shell_guard_ignores_digit_leading_braces(tmp_path):
    """Braces with a digit at the start ({123}) are NOT an identifier → no guard trigger.

    The shared placeholder regex (context._PLACEHOLDER_RE) requires a
    letter/underscore in first position — {123} is not a placeholder and
    must not falsely trigger the guard (no false positive).
    """
    emitted = []
    res = _step_shell(
        _ctx(tmp_path),
        {"type": "shell", "env": {"lbl": "x"}, "cmd": 'echo "{123}" "$lbl"'},
        emitted.append,
    )
    assert res["ok"] is True
    assert not any("ERROR" in m for m in emitted)


def test_shell_no_guard_env_only(tmp_path):
    """Pure env: pattern (no placeholders in cmd) → no guard trigger."""
    emitted = []
    res = _step_shell(
        _ctx(tmp_path, label="ready to develop"),
        {"type": "shell", "env": {"lbl": "{label}"}, "cmd": 'echo "$lbl"'},
        emitted.append,
    )
    assert res["ok"] is True
    assert not any("ERROR" in m for m in emitted)


def test_shell_no_guard_inline_only(tmp_path):
    """Inline substitution without env: (trusted config values) → no guard trigger."""
    emitted = []
    res = _step_shell(
        _ctx(tmp_path, issue_number="62"),
        {"type": "shell", "cmd": "echo issue {issue_number}"},
        emitted.append,
    )
    assert res["ok"] is True
    assert not any("ERROR" in m for m in emitted)


# ---------------------------------------------------------------- Log-Masking
def test_shell_logs_template_not_substituted(tmp_path):
    """Log masking: emit logs the template (with {placeholders}), NOT the
    substituted command — substituted values can contain secrets."""
    emitted = []
    secret = "super-secret-token-value"
    secrets.register_secret(secret)
    try:
        res = _step_shell(
            _ctx(tmp_path, token=secret),
            {"type": "shell", "cmd": "echo {token}"},
            emitted.append,
        )
    finally:
        secrets.unregister_secret(secret)
    assert res["ok"] is True
    log_lines = [m for m in emitted if m.startswith("  $ ")]
    assert log_lines, "Command must be logged"
    assert "{token}" in log_lines[0], "Template with placeholder must be logged"
    assert secret not in "".join(emitted), "Substituted value (secret) must not appear in the log"


def test_shell_redacts_secrets(tmp_path, monkeypatch):
    """Secrets in env values are redacted from stdout/stderr output.

    The step masks output/summary itself (defense in depth, secrets._redact);
    the engine additionally masks on record write. A secret (env var with a
    secret name) must land in neither the output nor the summary field.
    """
    secret = "super-secret-value-123"
    monkeypatch.setattr(secrets, "_env_secrets", [secret])
    res = _step_shell(
        _ctx(tmp_path, token=secret),
        {"type": "shell", "env": {"tok": "{token}"}, "cmd": 'echo "$tok"'},
        NOOP,
    )
    assert res["ok"] is True
    assert secret not in res["output"], "Secret must not appear in the output field"
    assert secret not in res["summary"], "Secret must not appear in the summary field"
    assert "[REDACTED]" in res["output"], "Secret must be redacted in the output field"


# ---------------------------------------------------------------- mktemp cleanup (add-acceptance pattern)
def _mktemp_step(tmp_path, extra: str = "") -> dict:
    """add-acceptance pattern from projects/fabrikant.fabrikant.yaml: mktemp + trap EXIT."""
    return {
        "type": "shell",
        "env": {"acceptance_criteria": "{acceptance_criteria}"},
        "cmd": (
            "body_file=$(mktemp /tmp/fabrikant-triage-body.XXXXXX)\n"
            "trap 'rm -f \"$body_file\"' EXIT\n"
            'printf \'%s\\n\' "$acceptance_criteria" > "$body_file"\n'
            f'echo "$body_file" > {tmp_path / "path.txt"}\n' + extra
        ),
    }


def test_shell_mktemp_body_file_cleaned_up(tmp_path):
    """body_file (mktemp) is removed after successful execution (trap EXIT)."""
    res = _step_shell(_ctx(tmp_path, acceptance_criteria="Criterion 1"), _mktemp_step(tmp_path), NOOP)
    assert res["ok"] is True
    body_file = (tmp_path / "path.txt").read_text().strip()
    assert body_file.startswith("/tmp/fabrikant-triage-body.")
    assert not os.path.exists(body_file), "body_file must be removed after execution"


def test_shell_mktemp_body_file_cleaned_up_on_error(tmp_path):
    """body_file (mktemp) is also removed on the error path (trap EXIT)."""
    res = _step_shell(_ctx(tmp_path, acceptance_criteria="Criterion 1"), _mktemp_step(tmp_path, "exit 7\n"), NOOP)
    assert res["ok"] is False
    assert res["exit_code"] == 7
    body_file = (tmp_path / "path.txt").read_text().strip()
    assert not os.path.exists(body_file), "body_file must also be removed on error"


# ---------------------------------------------------------------- Inline traps (documentation)
def test_shell_inline_multiline_mixed_quotes_silently_noops(tmp_path):
    """THE trap (issue #62): a multi-line value with quotes → the word is mangled at the newline
    → the `[` test breaks at runtime → if false → exit 0 → "pass".

    The step reports success although nothing happened — exactly what happened at
    issue #62 (criteria missing, step "pass" in 0.05 s).
    """
    res = _step_shell(
        _ctx(tmp_path, criteria='a "b\nc" d'),
        {"type": "shell", "cmd": 'if [ -n "{criteria}" ]; then echo appended; fi'},
        NOOP,
    )
    assert res["ok"] is True, "exit 0 despite the broken test — the trap"
    assert "appended" not in res["output"], "…but the then block never ran"


def test_shell_inline_backticks_execute_commands(tmp_path):
    """Inline backticks in the substituted text are executed as a command (injection)."""
    marker = tmp_path / "pwned"
    res = _step_shell(
        _ctx(tmp_path, criteria=f"`touch {marker}`"),
        {"type": "shell", "cmd": 'echo "{criteria}"'},
        NOOP,
    )
    assert res["ok"] is True
    assert marker.exists(), "Command substitution was executed — hence: env:, not inline"


# ---------------------------------------------------------------- Verdict
def test_shell_verdict_line_becomes_field_and_leaves_output_and_summary(tmp_path):
    cmd = "echo work; echo '::fabrikant-verdict::fail'; echo 'relay #7 audit: fail'"
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, NOOP)
    assert res["ok"] is True and res["verdict"] == "fail"
    assert res["summary"] == "relay #7 audit: fail"
    assert "fabrikant-verdict" not in res["output"] and "work" in res["output"]


def test_shell_without_verdict_has_no_field(tmp_path):
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo hi"}, NOOP)
    assert "verdict" not in res


# ---------------------------------------------------------------- github_identity (ADR 0010)
HOST_TOKEN_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_REVIEWER_TOKEN",
    "FABRIKANT_GITLAB_TOKEN",
    "FABRIKANT_GITLAB_BUILDER_TOKEN",
    "FABRIKANT_GITLAB_REVIEWER_TOKEN",
)


def _host_token_presence(env):
    """Which code-host token variables are non-empty (names/booleans only, never token values)."""
    return {name: bool(env.get(name)) for name in HOST_TOKEN_VARS}


def _capture_host_env(monkeypatch):
    calls = []

    def fake_execute(cmd, workdir, env, *args, **kwargs):
        calls.append(env)
        return subprocess.CompletedProcess("sh", 0, "ok\n", "")

    monkeypatch.setattr(shell_step, "_execute", fake_execute)
    return calls


@pytest.mark.parametrize(
    ("host", "with_env_file"), [("github", False), ("github", True), ("gitlab", False), ("gitlab", True)]
)
def test_host_shell_step_without_identity_complete_token_set(tmp_path, monkeypatch, host, with_env_file):
    """A host shell step without an identity never carries GitLab role tokens; on GitLab it carries no
    GitHub token either, also with a project token file (ADR 0062 amendment decision 5)."""
    from fabrikant import gitops
    from fabrikant.hosting import spec_context

    tokens = {
        "GH_TOKEN": "base-gh-token-1234",
        "GITHUB_TOKEN": "base-github-token-1234",
        "GITHUB_REVIEWER_TOKEN": "base-reviewer-token-1234",
        "FABRIKANT_GITLAB_TOKEN": "base-gitlab-token-1234",
        "FABRIKANT_GITLAB_BUILDER_TOKEN": "base-builder-token-1234",
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": "base-gitlab-reviewer-1234",
        "COPILOT_GITHUB_TOKEN": "copilot-login-token-1234",
    }
    for name, value in tokens.items():
        monkeypatch.setenv(name, value)
    spec = {"hosting": host}
    if with_env_file:
        proj = tmp_path / "proj.env"
        proj.write_text("GITHUB_TOKEN=project-dev-token-1234\nGITHUB_REVIEWER_TOKEN=project-rev-token-1234\n")
        spec[gitops.SPEC_ENV_FILE_KEY] = str(proj)
    calls = _capture_host_env(monkeypatch)
    with spec_context(spec), gitops.project_github(spec):
        res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "true"}, NOOP)
    assert res["ok"] is True
    env = calls[0]
    expected = {
        "GH_TOKEN": host == "github",
        "GITHUB_TOKEN": host == "github",
        "GITHUB_REVIEWER_TOKEN": host == "github" and not with_env_file,
        "FABRIKANT_GITLAB_TOKEN": True,
        "FABRIKANT_GITLAB_BUILDER_TOKEN": False,
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": False,
    }
    assert _host_token_presence(env) == expected
    assert bool(env.get("COPILOT_GITHUB_TOKEN") == tokens["COPILOT_GITHUB_TOKEN"])


@pytest.mark.parametrize(
    ("role", "role_token_var"),
    [("dev", "FABRIKANT_GITLAB_BUILDER_TOKEN"), ("reviewer", "FABRIKANT_GITLAB_REVIEWER_TOKEN")],
)
def test_host_shell_step_gitlab_identity_complete_token_set(tmp_path, monkeypatch, role, role_token_var):
    """A host shell step with an identity on GitLab carries only the role's token as the general
    ``FABRIKANT_GITLAB_TOKEN``; every other code-host token is empty."""
    from fabrikant import gitops
    from fabrikant.hosting import spec_context

    tokens = {
        "GH_TOKEN": "github-gh-token-1234",
        "GITHUB_TOKEN": "github-token-1234",
        "GITHUB_REVIEWER_TOKEN": "github-reviewer-token-1234",
        "FABRIKANT_GITLAB_TOKEN": "gitlab-general-token-1234",
        "FABRIKANT_GITLAB_BUILDER_TOKEN": "gitlab-builder-token-1234",
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": "gitlab-reviewer-token-1234",
    }
    for name, value in tokens.items():
        monkeypatch.setenv(name, value)
    calls = _capture_host_env(monkeypatch)
    spec = {"hosting": "gitlab"}
    with spec_context(spec), gitops.project_github(spec):
        res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "true", "github_identity": role}, NOOP)
    assert res["ok"] is True
    env = calls[0]
    assert _host_token_presence(env) == {
        "GH_TOKEN": False,
        "GITHUB_TOKEN": False,
        "GITHUB_REVIEWER_TOKEN": False,
        "FABRIKANT_GITLAB_TOKEN": True,
        "FABRIKANT_GITLAB_BUILDER_TOKEN": False,
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": False,
    }
    assert bool(env["FABRIKANT_GITLAB_TOKEN"] == tokens[role_token_var])


def test_shell_github_identity_sets_role_token(tmp_path, monkeypatch):
    """`github_identity: reviewer` → `gh` in the command runs with that role's token."""
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env", lambda role: {"PATH": os.environ["PATH"], "GH_TOKEN": f"tok-{role}"}
    )
    # Print only the role part: the token itself is masked in the output.
    step = {"type": "shell", "cmd": 'echo "role=${GH_TOKEN#tok-}"', "github_identity": "reviewer"}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is True
    assert "role=reviewer" in res["output"]


def test_shell_github_identity_keeps_project_env(tmp_path, monkeypatch):
    """The identity env is laid OVER the project env: `github_env` carries no HOME (and PATH only with
    the gh wrapper), yet `gh`/`git` in the command need both."""
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr("fabrikant.steps.shell.identity_env", lambda role: {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok"})
    step = {"type": "shell", "cmd": 'echo "$HOME|$GH_TOKEN"', "github_identity": "dev"}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is True
    assert "/home/someone|tok" in res["output"]


@pytest.mark.parametrize(("timeout", "ok"), [(5400, False), (600, True)])
def test_shell_sandboxed_token_must_outlive_the_step_timeout(tmp_path, monkeypatch, timeout, ok):
    """The preflight measures the token against the step's own timeout (#534)."""
    monkeypatch.setenv("GITHUB_TOKEN", "tok-dev")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(time.time() + 3000))
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(tmp_path / "missing.env"))
    env, failure = shell_step._github_identity_env("dev", True, timeout, NOOP)
    assert (failure is None) is ok
    assert (env is not None) is ok


def test_shell_github_identity_missing_token_fails_as_environment(tmp_path, monkeypatch):
    def _missing(role):
        raise RuntimeError("GITHUB_REVIEWER_TOKEN not available")

    monkeypatch.setattr("fabrikant.steps.shell.identity_env", _missing)
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "true", "github_identity": "reviewer"}, NOOP)
    assert res["ok"] is False
    assert res["failure_kind"] == "environment"
    assert "GITHUB_REVIEWER_TOKEN" in res["summary"]


def test_shell_container_env_never_takes_identity_control_keys_from_step(monkeypatch):
    from fabrikant import gitops

    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", ",".join(gitops.IDENTITY_ENV_VARS))
    for key in gitops.IDENTITY_ENV_VARS:
        monkeypatch.setenv(key, "inherited")
    forged: dict[str, str] = dict.fromkeys(gitops.IDENTITY_ENV_VARS, "forged")
    env = shell_step.container_env(None, {**forged, "X": "1"})
    assert env["X"] == "1"
    assert not set(gitops.IDENTITY_ENV_VARS) & set(env)

    identity = {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok", gitops.GH_IDENTITY_VAR: "dev"}
    env = shell_step.container_env(identity, forged)
    assert env[gitops.GH_IDENTITY_VAR] == "dev"
    assert env["GH_TOKEN"] == "tok" and env["GITHUB_TOKEN"] == "tok"
    assert not {gitops.ENV_FILE_VAR, gitops.PROJECT_ENV_FILE_VAR} & set(env)


def test_shell_sandboxed_env_cannot_choose_identity_or_token_file(tmp_path, monkeypatch):
    from fabrikant import gitops

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env",
        lambda role: {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok", gitops.GH_IDENTITY_VAR: role},
    )
    calls = _capture_run_shell(monkeypatch)
    forged: dict[str, str] = dict.fromkeys((gitops.ENV_FILE_VAR, gitops.PROJECT_ENV_FILE_VAR), "/other")
    step = {
        "type": "shell",
        "cmd": "true",
        "sandboxed": True,
        "github_identity": "dev",
        "env": {gitops.GH_IDENTITY_VAR: "reviewer", **forged, "X": "1"},
    }
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is True
    env = calls[0]["env"]
    assert env[gitops.GH_IDENTITY_VAR] == "dev" and env["X"] == "1"
    assert not {gitops.ENV_FILE_VAR, gitops.PROJECT_ENV_FILE_VAR} & set(env)


# ---------------------------------------------------------------- sandboxed (ADR 0054)
def _capture_run_shell(monkeypatch):
    calls = []

    def fake(session_id, cmd, workdir, env, timeout, helper_files=(), **kwargs):
        calls.append({"cmd": cmd, "workdir": workdir, "env": env, "helper_files": helper_files})
        return subprocess.CompletedProcess([], 0, "in-container\n", "")

    monkeypatch.setattr("fabrikant.sandbox.run_shell", fake)
    return calls


def test_shell_sandboxed_runs_in_container_with_scrubbed_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("SOME_HOST_SECRET", "s3cret")
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env",
        lambda role: {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok", "FABRIKANT_ENV_FILE": "/h"},
    )
    calls = _capture_run_shell(monkeypatch)
    step = {"type": "shell", "cmd": "make lint", "sandboxed": True, "github_identity": "dev", "env": {"X": "{v}"}}
    res = _step_shell(_ctx(tmp_path, v="val"), step, NOOP)
    assert res["ok"] is True and "in-container" in res["output"]
    env = calls[0]["env"]
    assert env["X"] == "val" and env["GH_TOKEN"] == "tok"
    assert "SOME_HOST_SECRET" not in env and "FABRIKANT_ENV_FILE" not in env  # agent allowlist (ADR 0050)


def test_shell_sandboxed_expiring_token_fails_fast_as_transient(tmp_path, monkeypatch):
    """A sandboxed identity whose token is about to expire fails before starting the step (#534)."""
    from fabrikant import gitops

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(tmp_path / "missing.env"))
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_expiring")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", "2000-01-01T00:00:00Z")
    monkeypatch.setattr("fabrikant.steps.shell.identity_env", lambda role: {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok"})
    calls = _capture_run_shell(monkeypatch)
    messages: list[str] = []
    res = _step_shell(
        _ctx(tmp_path),
        {"type": "shell", "cmd": "gh pr comment 1", "sandboxed": True, "github_identity": "dev"},
        messages.append,
    )
    assert res["ok"] is False
    assert res["failure_kind"] == "transient"
    assert res["reason"] == "github-token-expiry"
    assert res["exit_code"] == 1
    assert calls == []
    from fabrikant.i18n import t

    expected = t("gitops.github_token_expiring", role="dev", seconds=0)
    assert any(expected in message for message in messages)


@pytest.mark.parametrize(("spec", "refused"), [({"hosting": "gitlab"}, False), ({"hosting": "github"}, True)])
def test_shell_sandboxed_token_expiry_applies_only_to_github(tmp_path, monkeypatch, spec, refused):
    """An expired GitHub token present in the server env must not stop a GitLab sandboxed step."""
    from fabrikant import gitops
    from fabrikant.hosting import spec_context

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(tmp_path / "missing.env"))
    monkeypatch.setenv("GITHUB_TOKEN", "expired-github-token")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", "2000-01-01T00:00:00Z")
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env",
        lambda role: {"FABRIKANT_GITLAB_TOKEN": "gitlab-token-1234", "GH_TOKEN": "github-token-1234"},
    )
    calls = _capture_run_shell(monkeypatch)
    with spec_context(spec):
        res = _step_shell(
            _ctx(tmp_path),
            {"type": "shell", "cmd": "true", "sandboxed": True, "github_identity": "dev"},
            NOOP,
        )
    if refused:
        assert res["ok"] is False
        assert res["reason"] == "github-token-expiry"
        assert calls == []
    else:
        assert res["ok"] is True
        assert len(calls) == 1


def test_shell_sandboxed_without_identity_gets_no_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("GH_TOKEN", "host-token")
    monkeypatch.setenv("GITHUB_TOKEN", "host-token")
    calls = _capture_run_shell(monkeypatch)
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "make test", "sandboxed": True}, NOOP)
    assert res["ok"] is True
    assert "GH_TOKEN" not in calls[0]["env"] and "GITHUB_TOKEN" not in calls[0]["env"]


def test_shell_sandboxed_passes_the_identity_marker_without_the_token_file_path(tmp_path, monkeypatch):
    from fabrikant import gitops

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env",
        lambda role: {
            "GH_TOKEN": "tok",
            "GITHUB_TOKEN": "tok",
            gitops.GH_IDENTITY_VAR: role,
            "FABRIKANT_ENV_FILE": "/host/project.env",
        },
    )
    calls = _capture_run_shell(monkeypatch)
    _step_shell(
        _ctx(tmp_path), {"type": "shell", "cmd": "gh api user", "sandboxed": True, "github_identity": "dev"}, NOOP
    )
    env = calls[0]["env"]
    assert env[gitops.GH_IDENTITY_VAR] == "dev"
    assert "FABRIKANT_ENV_FILE" not in env  # agent allowlist (ADR 0050)


def test_shell_sandboxed_without_global_switch_runs_on_host(tmp_path, monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    calls = _capture_run_shell(monkeypatch)
    messages = []
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo host", "sandboxed": True}, messages.append)
    assert res["ok"] is True and "host" in res["output"] and calls == []
    from fabrikant.i18n import t

    assert any(t("steps.shell.sandbox_disabled_host_fallback") in msg for msg in messages)


def test_shell_sandbox_error_fails_as_environment(tmp_path, monkeypatch):
    from fabrikant import sandbox

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")

    def boom(*a, **k):
        raise sandbox.SandboxError("result rejected: symlink")

    monkeypatch.setattr("fabrikant.sandbox.run_shell", boom)
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "true", "sandboxed": True}, NOOP)
    assert res["ok"] is False and res["failure_kind"] == "environment" and "symlink" in res["summary"]


def test_shell_sandboxed_missing_result_fails_as_environment_not_outcome(tmp_path, monkeypatch):
    """A test step with `failure_kind: outcome` whose result export failed is an infrastructure failure."""
    from fabrikant import sandbox

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")

    def no_result(*a, **k):
        raise sandbox.SandboxError(sandbox.t("sandbox.shell_result_missing", code=1))

    monkeypatch.setattr("fabrikant.sandbox.run_shell", no_result)
    step = {"type": "shell", "cmd": "make test", "sandboxed": True, "failure_kind": "outcome"}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert sandbox.t("sandbox.shell_result_missing", code=1) in res["summary"]


# ---------------------------------------------------------------- warnings / done
@pytest.mark.parametrize("exit_code", [0, 3])
def test_shell_warning_lines_go_to_log_and_output_end(tmp_path, exit_code):
    log: list[str] = []
    cmd = (
        f"echo '::fabrikant-warning::ref discarded' >&2; echo '::fabrikant-warning::second';"
        f" echo done; exit {exit_code}"
    )
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, log.append)
    assert [m for m in log if "⚠" in m] == ["  ⚠ second", "  ⚠ ref discarded"]
    assert "fabrikant-warning" not in res["output"]
    assert res["output"].endswith("[warnings]\nWARNING: second\nWARNING: ref discarded")
    assert res["summary"].endswith("done")


def test_shell_done_marker_ends_run_and_is_stripped(tmp_path):
    step = {"type": "shell", "cmd": "echo nothing to do; echo ::fabrikant-done::", "done_marker": True}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is True and res.get("done") is True
    assert "::fabrikant-done::" not in res["output"] and res["summary"] == "nothing to do"


def test_shell_done_marker_without_opt_in_is_plain_output(tmp_path):
    """Without `done_marker: true` the line is ordinary output: kept, no early end (untrusted output)."""
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "echo nothing to do; echo ::fabrikant-done::"}, NOOP)
    assert res["ok"] is True and "done" not in res
    assert "::fabrikant-done::" in res["output"] and res["summary"] == "::fabrikant-done::"


def test_shell_done_marker_ignored_on_failure(tmp_path):
    step = {"type": "shell", "cmd": "echo ::fabrikant-done::; exit 1", "done_marker": True}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["ok"] is False and not res.get("done")


# ---------------------------------------------------------------- created issues (gate sign-off)
def test_shell_issue_marker_registers_and_leaves_output(tmp_path):
    cmd = (
        "echo created: a; echo '::fabrikant-issue::https://gh/o/r/issues/506'; echo '::fabrikant-issue::#7'; echo done"
    )
    ctx = _ctx(tmp_path)
    res = _step_shell(ctx, {"type": "shell", "cmd": cmd}, NOOP)
    assert res["ok"] is True
    assert ctx["created_issues"] == "o/r#506\n#7"  # normalized (URL keeps its repo), first-seen order
    assert "fabrikant-issue" not in res["output"] and res["summary"] == "done"


def test_shell_issue_marker_counted_even_on_failure(tmp_path):
    """The issue exists before a later failure: the reference still registers (like a warning on exit ≠ 0)."""
    ctx = _ctx(tmp_path)
    res = _step_shell(ctx, {"type": "shell", "cmd": "echo '::fabrikant-issue::#9'; exit 1"}, NOOP)
    assert res["ok"] is False and ctx["created_issues"] == "#9"


def test_shell_without_issue_marker_has_no_created_issues(tmp_path):
    ctx = _ctx(tmp_path)
    _step_shell(ctx, {"type": "shell", "cmd": "echo hi"}, NOOP)
    assert "created_issues" not in ctx


@pytest.mark.parametrize(("exit_code", "ok"), [(0, True), (2, False)])
def test_shell_only_warning_output_is_summary(tmp_path, exit_code, ok):
    cmd = f"echo '::fabrikant-warning::config missing'; exit {exit_code}"
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, NOOP)
    assert res["ok"] is ok
    assert res["summary"].endswith("WARNING: config missing")


def test_shell_blank_stdout_after_markers_falls_back_to_stderr(tmp_path):
    cmd = "echo; echo '::fabrikant-warning::w'; echo oops >&2; exit 1"
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": cmd}, NOOP)
    assert res["summary"] == "exit 1: oops"


# ---------------------------------------------------------------- helper mounts and tokens (PR #17 review)
def _spec_with_helper(tmp_path):
    spec = tmp_path / "spec"
    (spec / "scripts").mkdir(parents=True)
    (spec / "scripts" / "check.sh").write_text("echo ok\n")
    (spec / "secret.env").write_text("TOKEN=x\n")
    work = tmp_path / "work"
    work.mkdir()
    return {"workdir": str(work), "spec_path": str(spec / "spec.yaml")}


@pytest.mark.parametrize(
    ("cmd", "value"),
    [
        ("sh scripts/../secret.env", ""),  # `..` in the template
        ("echo {title}", "scripts/../secret.env"),  # traversal from untrusted context
        ("echo {title}", "scripts/check.sh"),  # context must not choose mounts at all
    ],
)
def test_shell_sandbox_mounts_only_helpers_named_in_the_template(tmp_path, monkeypatch, cmd, value):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    _step_shell(_spec_with_helper(tmp_path) | {"title": value}, {"type": "shell", "cmd": cmd, "sandboxed": True}, NOOP)
    assert calls[0]["helper_files"] == ()


def test_shell_sandboxed_with_identity_runs_the_spec_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr("fabrikant.steps.shell.identity_env", lambda role: {"GH_TOKEN": "tok"})
    calls = _capture_run_shell(monkeypatch)
    ctx, spec_dir = _same_named_helper(tmp_path)
    step = {"type": "shell", "cmd": "sh scripts/which.sh", "sandboxed": True, "github_identity": "reviewer"}
    _step_shell(ctx, step, NOOP)
    helper = str(spec_dir / "scripts" / "which.sh")
    assert calls[0]["cmd"] == f"sh {helper}" and calls[0]["helper_files"] == (helper,)


def test_shell_sandbox_helpers_ignore_substituted_values_and_dotdot(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    spec = tmp_path / "spec"
    scripts = spec / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "check.sh").write_text("echo ok\n")
    (scripts / "companion.py").write_text("print(1)\n")
    (spec / "secret.env").write_text("TOKEN=x\n")
    work = tmp_path / "work"
    work.mkdir()
    ctx = {
        "workdir": str(work),
        "spec_path": str(spec / "spec.yaml"),
        "title": "scripts/companion.py",
    }
    _step_shell(
        ctx,
        {
            "type": "shell",
            "cmd": "bash scripts/check.sh {title}",
            "sandboxed": True,
            "helpers": ["scripts/../secret.env", "/etc/passwd", "{title}"],
        },
        NOOP,
    )
    assert calls[0]["helper_files"] == (str(scripts / "check.sh"),)


def test_shell_sandboxed_with_identity_prefers_spec_helper_and_mounts_it(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setattr("fabrikant.steps.shell.identity_env", lambda role: {"GH_TOKEN": "tok"})
    calls = _capture_run_shell(monkeypatch)
    ctx, spec_dir = _same_named_helper(tmp_path)
    step = {
        "type": "shell",
        "cmd": "sh scripts/which.sh",
        "sandboxed": True,
        "github_identity": "reviewer",
        "helpers": ["scripts/which.sh"],
    }
    _step_shell(ctx, step, NOOP)
    helper = str(spec_dir / "scripts" / "which.sh")
    assert calls[0]["helper_files"] == (helper,)


def test_shell_sandboxed_worktree_first_mounts_spec_helper_when_cmd_script_uses_spec_copy(tmp_path, monkeypatch):
    """Mixed state: the worktree lacks scan.sh (so cmd uses the spec copy) but has probe.py; the
    spec probe.py must still be mounted next to the running scan.sh (instead of suppressed)."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    spec = tmp_path / "spec"
    scripts = spec / "scripts"
    scripts.mkdir(parents=True)
    scan = scripts / "scan.sh"
    probe = scripts / "probe.py"
    scan.write_text("echo scan\n")
    probe.write_text("print(1)\n")
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "probe.py").write_text("print(work)\n")
    ctx = {"workdir": str(work), "spec_path": str(spec / "spec.yaml")}
    _step_shell(
        ctx,
        {"type": "shell", "cmd": "bash scripts/scan.sh", "sandboxed": True, "helpers": ["scripts/probe.py"]},
        NOOP,
    )
    assert calls[0]["cmd"] == f"bash {scan}"
    assert calls[0]["helper_files"] == (str(scan), str(probe))


def test_shell_sandboxed_worktree_first_skips_spec_helper_for_worktree_running_script(tmp_path, monkeypatch):
    """Inverse mixed state: the worktree has scan.sh (it runs the worktree copy) but not probe.py;
    the spec probe.py is not next to the running script and must not be mounted."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    calls = _capture_run_shell(monkeypatch)
    spec = tmp_path / "spec"
    scripts = spec / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "scan.sh").write_text("echo spec\n")
    (scripts / "probe.py").write_text("print(spec)\n")
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "scan.sh").write_text("echo work\n")
    ctx = {"workdir": str(work), "spec_path": str(spec / "spec.yaml")}
    _step_shell(
        ctx,
        {"type": "shell", "cmd": "bash scripts/scan.sh", "sandboxed": True, "helpers": ["scripts/probe.py"]},
        NOOP,
    )
    assert calls[0]["cmd"] == "bash scripts/scan.sh"
    assert calls[0]["helper_files"] == ()


def test_shell_identity_token_is_redacted_from_output(tmp_path, monkeypatch):
    from fabrikant import secrets

    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.setattr(secrets, "_runtime_secrets", [])
    monkeypatch.setattr("fabrikant.steps.shell.identity_env", lambda role: {"GH_TOKEN": "rotated-token-value"})
    step = {"type": "shell", "cmd": 'echo "got $GH_TOKEN"', "github_identity": "reviewer"}
    res = _step_shell(_ctx(tmp_path), step, NOOP)
    assert res["summary"] == "got [REDACTED]" and "rotated-token-value" not in res["output"]


def test_shell_host_does_not_resolve_paths_leaving_scripts(tmp_path, monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    ctx = _spec_with_helper(tmp_path)
    res = _step_shell(ctx, {"type": "shell", "cmd": "cat scripts/../secret.env"}, NOOP)
    assert res["ok"] is False  # stays relative to the worktree, where the file does not exist


def test_shell_sandboxed_reviewer_gets_only_the_reviewer_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "ambient-reviewer-token")
    monkeypatch.setattr(
        "fabrikant.steps.shell.identity_env",
        lambda role: {"GH_TOKEN": f"{role}-token", "GITHUB_TOKEN": f"{role}-token", "FABRIKANT_ENV_FILE": "/h"},
    )
    calls = _capture_run_shell(monkeypatch)
    step = {"type": "shell", "cmd": "gh pr view 1", "sandboxed": True, "github_identity": "reviewer"}
    _step_shell(_ctx(tmp_path), step, NOOP)
    env = calls[0]["env"]
    assert env["GH_TOKEN"] == env["GITHUB_TOKEN"] == "reviewer-token"
    assert "GITHUB_REVIEWER_TOKEN" not in env and "FABRIKANT_ENV_FILE" not in env


def test_sandboxed_fix_checks_reach_the_container_without_any_token(tmp_path, monkeypatch):
    """pr_review `fix_checks_sandboxed` takes the shell path; even allowlisted token variables stay out."""
    from fabrikant.steps.pr_review import _run_fix_checks

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", "GH_TOKEN,GITHUB_TOKEN,GITHUB_REVIEWER_TOKEN,EXTRA_OK")
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_REVIEWER_TOKEN"):
        monkeypatch.setenv(name, "host-token")
    monkeypatch.setenv("EXTRA_OK", "yes")
    calls = _capture_run_shell(monkeypatch)
    step = {"fix_checks": ["make lint", "make test"], "fix_checks_sandboxed": True}
    assert _run_fix_checks(_ctx(tmp_path), step, NOOP) is None
    assert [c["cmd"] for c in calls] == ["make lint", "make test"]
    assert all("host-token" not in c["env"].values() and c["env"]["EXTRA_OK"] == "yes" for c in calls)


@pytest.mark.parametrize(
    ("error", "kind"),
    [("SandboxUnavailable", "transient"), ("SandboxError", "environment")],
)
def test_shell_sandbox_failure_kind(tmp_path, monkeypatch, error, kind):
    """ADR 0075: an unreachable runtime (e.g. the Kubernetes API) is transient, other sandbox failures environment."""
    from fabrikant import sandbox

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")

    def fail(*a, **k):
        raise getattr(sandbox, error)("no result")

    monkeypatch.setattr("fabrikant.sandbox.run_shell", fail)
    res = _step_shell(_ctx(tmp_path), {"type": "shell", "cmd": "true", "sandboxed": True}, NOOP)
    assert res["ok"] is False and res["failure_kind"] == kind


def test_shell_on_the_host_sees_the_specs_provider_selection(tmp_path, monkeypatch):
    """Helper scripts (pr-status.py) choose the same hosting provider as the run."""
    from fabrikant.hosting import spec_context

    monkeypatch.delenv("FABRIKANT_HOSTING", raising=False)
    step = {"type": "shell", "cmd": 'echo "$FABRIKANT_HOSTING $FABRIKANT_GITLAB_BASE_URL"'}

    with spec_context({"hosting": "gitlab", "gitlab_base_url": "http://127.0.0.1:8929/api/v4"}):
        res = _step_shell(_ctx(tmp_path), step, NOOP)

    assert res["ok"] and "gitlab http://127.0.0.1:8929/api/v4" in res["output"]


# ---------------------------------------------------------------- Output parsing and artifact exchange helpers
def test_shell_output_parse_splits_markers_and_assembles_sections():
    stdout = "one\n::fabrikant-verdict::fail\n::fabrikant-issue::#7\n::fabrikant-warning::careful\ntwo\n"
    out = shell_step._ShellOutput.parse(stdout, "boom\n", done_marker=False)
    assert (out.verdict, out.created_issues, out.warnings, out.done) == ("fail", ["#7"], ["careful"], False)
    assert "::fabrikant-" not in out.text
    assert out.text.index("two") < out.text.index("[stderr]\nboom") < out.text.index("[warnings]\nWARNING: careful")
    assert out.tail.splitlines()[-1] == "two"  # stdout wins over stderr and warnings


@pytest.mark.parametrize(
    ("stdout", "stderr", "last"),
    [
        ("", "only stderr\n", "only stderr"),
        ("::fabrikant-warning::only warning\n", "", "WARNING: only warning"),
        ("", "", "fallback"),
    ],
)
def test_shell_output_last_line_falls_back(stdout, stderr, last):
    assert shell_step._ShellOutput.parse(stdout, stderr, done_marker=False).last_line("fallback") == last


@pytest.mark.parametrize("opt_in", [True, False])
def test_shell_output_done_needs_opt_in(opt_in):
    out = shell_step._ShellOutput.parse("::fabrikant-done::\n", "", done_marker=opt_in)
    assert out.done is opt_in
    assert out.success().get("done", False) is opt_in
    assert ("::fabrikant-done::" in out.text) is not opt_in


def test_shell_output_tail_is_limited():
    stdout = "\n".join(f"line {i}" for i in range(20))
    out = shell_step._ShellOutput.parse(stdout, "", done_marker=False)
    assert out.tail.splitlines() == [f"line {i}" for i in range(20 - shell_step._TAIL_LINES, 20)]


def test_cancel_check_needs_a_run_context(monkeypatch):
    monkeypatch.setattr(shell_step.cancellation, "requested", lambda project, run_id: (project, run_id) == ("p", "r"))
    assert shell_step._cancel_check({"project": "p"}) is None
    check = shell_step._cancel_check({"project": "p", "run_id": "r"})
    assert check is not None and check() is True


@pytest.mark.parametrize("error", [RuntimeError("collect"), None])
def test_artifact_stage_is_removed_however_the_command_ends(tmp_path, monkeypatch, error):
    """The staging directory goes away after success and when reading the outputs raises."""
    stage = tmp_path / "stage"
    stage.mkdir()

    def collect(_stage, _entries):
        if error:
            raise error
        return {}

    monkeypatch.setattr(shell_step, "_use_sandbox", lambda step, emit: True)
    monkeypatch.setattr(shell_step.step_artifacts, "stage_sandbox_exchange", lambda *a: (stage, [], []))
    monkeypatch.setattr(shell_step.step_artifacts, "collect_sandbox_outputs", collect)
    monkeypatch.setattr(shell_step, "_execute", lambda *a, **kw: subprocess.CompletedProcess("sh", 0, "ok\n", ""))
    step = {"type": "shell", "cmd": "true", "artifacts": [{"kind": "coverage", "path": "coverage.xml"}]}
    if error:
        with pytest.raises(RuntimeError, match="collect"):
            _step_shell(_ctx(tmp_path), step, NOOP)
    else:
        assert _step_shell(_ctx(tmp_path), step, NOOP)["ok"] is True
    assert not stage.exists()


def test_shell_streams_output_to_the_run_log_with_split_secret_redaction(tmp_path):
    """Shell output reaches the run log while running; a secret split across chunks is masked."""
    from fabrikant.secrets import REDACTED, register_secret, unregister_secret

    secret = "split-live-secret-123456"
    register_secret(secret)
    messages: list[str] = []
    try:
        cmd = (
            "printf 'out-before %s' \"${MY_SECRET%%-*}\"; sleep 0.05; "
            "printf '%s\\n' \"-${MY_SECRET#*-}\"; echo err-line >&2"
        )
        res = _step_shell(
            _ctx(tmp_path),
            {"type": "shell", "cmd": cmd, "env": {"MY_SECRET": secret}},
            messages.append,
        )
    finally:
        unregister_secret(secret)
    assert res["ok"] is True
    joined = "\n".join(messages)
    assert any("out-before" in line for line in messages)
    assert any("err-line" in line for line in messages)
    assert secret not in joined
    assert any(REDACTED in line for line in messages)
    assert "split" not in joined or "[REDACTED]" in joined
    # The step record keeps its own redaction too.
    assert secret not in res["output"] and REDACTED in res["output"]
