"""Secret masking: redact_run_record also covers nested verify output.

Regression test for the review finding: verify[].output was an unfiltered
data path into the run JSON (readable in the UI via /api/run/{id} — must not carry a token).
"""

from __future__ import annotations

import pytest

from fabrikant import observability, secrets

SECRET = "sk-SECRET-XYZ999"


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv("FABRIKANT_TEST_SECRET", SECRET)
    monkeypatch.setattr(secrets, "_env_secrets", [])
    secrets.refresh_env_secrets()
    yield


def test_verify_output_is_redacted(secret_env):
    rec = {
        "id": "t",
        "steps": [
            {
                "name": "v",
                "type": "verify",
                "status": "fail",
                "summary": f"verify FAILED: bad: {SECRET} leaked",
                "verify": [
                    {"name": "good", "ok": True, "output": "hello"},
                    {"name": "bad", "ok": False, "output": f"shell: echo $T => {SECRET} leaked"},
                ],
            }
        ],
    }
    out = observability.redact_run_record(rec)
    assert SECRET not in str(out)
    assert "[REDACTED]" in out["steps"][0]["verify"][1]["output"]
    assert "[REDACTED]" in out["steps"][0]["summary"]
    # clean checks stay untouched
    assert out["steps"][0]["verify"][0]["output"] == "hello"


def test_verify_without_key_is_noop(secret_env):
    rec = {"id": "t", "steps": [{"name": "s", "type": "shell", "summary": "ok"}]}
    out = observability.redact_run_record(rec)
    assert out["steps"][0]["summary"] == "ok"


def test_usage_key_survives_redaction(secret_env):
    """usage (tokens/model/provider) carries no secret material — stays intact."""
    rec = {
        "steps": [
            {
                "name": "l",
                "type": "llm",
                "usage": {"model": "m", "provider": "p", "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            }
        ]
    }
    out = observability.redact_run_record(rec)
    assert out["steps"][0]["usage"]["total_tokens"] == 3


def test_approval_context_is_redacted(secret_env):
    """Approval context (what/permissions) is its own data path into the UI-readable JSON."""
    rec = {
        "id": "t",
        "approval": {
            "reason": "step",
            "step": "deploy",
            "what": f"Shell command: deploy --token {SECRET}",
            "permissions": ["bash * → allow", f"env {SECRET}"],
            "issue": "https://github.com/o/r/issues/1",
            "tier": 2,
        },
    }
    out = observability.redact_run_record(rec)
    assert SECRET not in str(out)
    assert "[REDACTED]" in out["approval"]["what"]
    assert "[REDACTED]" in out["approval"]["permissions"][1]
    # clean values stay untouched
    assert out["approval"]["permissions"][0] == "bash * → allow"
    assert out["approval"]["issue"] == "https://github.com/o/r/issues/1"
    assert out["approval"]["tier"] == 2


def test_run_vars_are_redacted(secret_env):
    """Run variables (record['vars']) are their own data path into the UI-readable JSON."""
    rec = {
        "id": "t",
        "vars": {
            "issue_number": "42",
            "token": f"Bearer {SECRET}",
            "label": "ready to develop",
        },
    }
    out = observability.redact_run_record(rec)
    assert SECRET not in str(out)
    assert "[REDACTED]" in out["vars"]["token"]
    # clean values stay untouched
    assert out["vars"]["issue_number"] == "42"
    assert out["vars"]["label"] == "ready to develop"


def test_queued_vars_are_redacted(secret_env):
    """Queued trigger variables (record['queued_vars']) carry untrusted payloads
    (issue_body, pr_body, Slack alert_text) and persist before the run starts —
    a registered secret inside them must be masked like in `vars`."""
    rec = {
        "id": "t",
        "queued_vars": {
            "issue_number": "42",
            "issue_body": f"body with {SECRET} inside",
            "alert_text": f"help {SECRET}",
        },
    }
    out = observability.redact_run_record(rec)
    assert SECRET not in str(out)
    assert "[REDACTED]" in out["queued_vars"]["issue_body"]
    assert "[REDACTED]" in out["queued_vars"]["alert_text"]
    assert out["queued_vars"]["issue_number"] == "42"


def test_secrets_does_not_iterate_environ(monkeypatch):
    """The hot path must not iterate os.environ (issue #13: segfault hazard)."""

    def boom(*_a, **_k):
        raise AssertionError("os.environ iterated")

    monkeypatch.setattr(secrets.os.environ.__class__, "items", boom)
    monkeypatch.setattr(secrets, "_env_secrets", [SECRET])
    assert SECRET in secrets._secrets()
    assert secrets._redact(f"x {SECRET} y") == "x [REDACTED] y"


def test_refresh_env_secrets_picks_up_new_value(monkeypatch):
    monkeypatch.setattr(secrets, "_env_secrets", [])
    monkeypatch.setenv("FABRIKANT_TEST_SECRET", SECRET)
    assert SECRET not in secrets._secrets()
    secrets.refresh_env_secrets()
    assert SECRET in secrets._secrets()


def test_refresh_ignores_short_and_non_secret_names(monkeypatch):
    monkeypatch.setattr(secrets, "_env_secrets", [])
    monkeypatch.setenv("FABRIKANT_SHORT_TOKEN", "abc")
    monkeypatch.setenv("FABRIKANT_PLAIN", SECRET)
    secrets.refresh_env_secrets()
    assert "abc" not in secrets._secrets()
    assert SECRET not in secrets._secrets()


def test_bedrock_bearer_env_var_is_a_secret_by_name(monkeypatch):
    """Issue #720: `AWS_BEARER_TOKEN_BEDROCK` is masked as an env value and as a secret-looking key."""
    token = "bedrock-env-token-value-0123456789"
    monkeypatch.setattr(secrets, "_env_secrets", [])
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", token)
    secrets.refresh_env_secrets()
    assert token in secrets._secrets()
    assert secrets.redact_cached(f"Bearer value {token}") == "Bearer value [REDACTED]"
    assert secrets.is_secret_key("AWS_BEARER_TOKEN_BEDROCK")
    assert secrets.redact_secret_keys({"AWS_BEARER_TOKEN_BEDROCK": token}) == {
        "AWS_BEARER_TOKEN_BEDROCK": secrets.MASKED_VALUE
    }


def test_concurrent_redact_and_env_mutation(monkeypatch):
    """Redaction in parallel with setenv writers: no crash, stable result."""
    import threading

    monkeypatch.setattr(secrets, "_env_secrets", [SECRET])
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        i = 0
        while not stop.is_set():
            monkeypatch.setenv(f"FABRIKANT_RACE_{i % 50}", str(i))
            i += 1

    t = threading.Thread(target=writer)
    t.start()
    mismatch: str | None = None
    try:
        for _ in range(2000):
            try:
                result = secrets._redact(f"a {SECRET}")
            except BaseException as e:  # noqa: BLE001
                errors.append(e)
                break
            if result != "a [REDACTED]":
                mismatch = result
                break
    finally:
        stop.set()
        t.join()
    assert not errors
    assert mismatch is None


@pytest.mark.parametrize("key", ["max_tokens", "num_tokens", "completion_tokens", "token_budget", "tokens_used"])
def test_token_counts_are_not_masked(key):
    assert secrets.redact_secret_keys({key: 5}) == {key: 5}


@pytest.mark.parametrize("key", ["token", "api_token", "access_token", "tokens", "GITHUB_TOKEN", "password"])
def test_token_secrets_are_still_masked(key):
    assert secrets.redact_secret_keys({key: "x"}) == {key: secrets.MASKED_VALUE}


@pytest.mark.parametrize(
    "key", ["secret_max_tokens", "input_token", "output_token", "key", "auth", "bearer", "pat", "dsn", "API_KEY"]
)
def test_more_secret_key_names_are_masked(key):
    assert secrets.redact_secret_keys({key: "x"}) == {key: secrets.MASKED_VALUE}


@pytest.mark.parametrize("key", ["monkey", "author", "input_tokens", "output_tokens"])
def test_lookalike_keys_are_not_masked(key):
    assert secrets.redact_secret_keys({key: 5}) == {key: 5}


def test_redact_for_agent_scrubs_strings_under_innocent_keys():
    out = secrets.redact_for_agent(
        {"DB_URL": "postgres://u:hunter2@h/db", "args": ["--x", "Bearer abcdefgh12345678"], "n": 3, "ok": "plain"}
    )
    dumped = str(out)
    assert "hunter2" not in dumped and "abcdefgh12345678" not in dumped
    assert out["n"] == 3 and out["ok"] == "plain"


def test_contains_masked_value_finds_nested_mask():
    mask = secrets.MASKED_VALUE
    assert secrets.contains_masked_value({"a": [{"b": mask}]})
    assert not secrets.contains_masked_value({"a": [{"b": "real"}], "n": 1})


def test_redact_secret_keys_masks_whole_value_any_type():
    # A secret-looking key masks its ENTIRE value (any type), so a secret held as a
    # list or nested dict is not returned verbatim.
    out = secrets.redact_secret_keys(
        {
            "api_keys": ["hunter2", "x"],
            "credentials": {"user": "u", "password": "pw"},
            "token": 7,
            "name": "n",
            "nested": {"ok": 1, "secret": ["leak"]},
        }
    )
    assert out["api_keys"] == secrets.MASKED_VALUE
    assert out["credentials"] == secrets.MASKED_VALUE
    assert out["token"] == secrets.MASKED_VALUE
    assert out["name"] == "n"
    assert out["nested"] == {"ok": 1, "secret": secrets.MASKED_VALUE}


@pytest.mark.parametrize(
    ("value", "kept"),
    [({"input": 1, "cache_read": 2.5}, True), ({}, True), ({"input": True}, False), ("ghp_x", False)],
)
def test_token_counts_map_is_not_a_secret_key(value, kept):
    """Bare ``tokens`` holding only numbers is per-call usage (step_finish), anything else stays masked."""
    out = secrets.redact_secret_keys({"tokens": value})["tokens"]
    assert (out == value) is kept


def test_redact_values_preserves_order_and_non_overlapping_matches():
    """The sanitizer matches left to right per value, in list order, like repeated str.replace."""
    assert secrets._redact_values("x-ab-b-y", ["ab", "b"]) == f"x-{secrets.REDACTED}-{secrets.REDACTED}-y"
    assert secrets._redact_values("ab-ab-ab", ["ab"]) == f"{secrets.REDACTED}-{secrets.REDACTED}-{secrets.REDACTED}"
    assert secrets._redact_values("abab", ["ab"]) == f"{secrets.REDACTED}{secrets.REDACTED}"
    assert secrets._redact_values("aaa", ["aa"]) == f"{secrets.REDACTED}a"
    assert secrets._redact_values("plain", ["missing", ""]) == "plain"


def test_redact_cached_masks_env_and_runtime_secrets_without_sources(secret_env, monkeypatch):
    """The store-free redaction (process logging) masks env and spec-env values, never consults sources."""

    def store_lookup():
        raise AssertionError("store queried")

    monkeypatch.setattr(secrets, "_sources", [store_lookup])
    monkeypatch.setattr(secrets, "_runtime_secrets", ["postgres://u:runtime-pass-123@h/db"])
    out = secrets.redact_cached(f"a {SECRET} b runtime-pass-123 c")
    assert out == f"a {secrets.REDACTED} b {secrets.REDACTED} c"


def test_redact_cached_masks_token_shapes(monkeypatch):
    """The store-free redaction also masks token shapes, not only known secret values."""
    monkeypatch.setattr(secrets, "_cached_secrets", lambda: [])
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    token = "fbk_" + "1234567890abcdefghijklmnopqrstuvwxyzABCDEFG"
    assert secrets.redact_cached(f"Authorization: {token}") == f"Authorization: {secrets.REDACTED}"


def test_redact_includes_source_values_and_their_url_passwords(monkeypatch):
    monkeypatch.setattr(secrets, "_sources", [lambda: ["https://u:source-pass-456@h"]])
    monkeypatch.setattr(secrets, "_runtime_secrets", [])
    assert secrets._redact("x source-pass-456 y") == f"x {secrets.REDACTED} y"


def test_redact_event_uses_the_given_redaction():
    event = observability.Event(kind="k", message="m1", attributes={"a": ["m1"]}, state={"s": "m1"})
    out = observability.redact_event(event, lambda s: s.replace("m1", "*"))
    assert (out.message, out.attributes, out.state) == ("*", {"a": ["*"]}, {"s": "*"})


def test_redact_cached_masks_the_last_source_snapshot_without_querying(monkeypatch):
    """Process logs mask the registered sources' values as last seen, never querying them while formatting."""
    calls: list[int] = []

    def source():
        calls.append(1)
        return ["store-secret-789"]

    monkeypatch.setattr(secrets, "_sources", [source])
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    assert secrets.redact_cached("x store-secret-789") == "x store-secret-789"  # not seen yet
    secrets._redact("prime")
    assert calls == [1]
    assert secrets.redact_cached("x store-secret-789") == f"x {secrets.REDACTED}"
    assert calls == [1]


def test_runtime_url_password_does_not_split_a_longer_source_secret(monkeypatch):
    """Regression: whole values (runtime, source) are masked before any derived URL password."""
    password = "sourcepass123"
    source_secret = f"prefix-{password}-suffix"
    monkeypatch.setattr(secrets, "_runtime_secrets", [f"postgres://u:{password}@h/db"])
    monkeypatch.setattr(secrets, "_sources", [lambda: [source_secret]])
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    line = f"log {source_secret}"
    assert secrets._redact(line) == f"log {secrets.REDACTED}"
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    secrets.refresh_source_snapshot()
    assert secrets.redact_cached(line) == f"log {secrets.REDACTED}"
    assert secrets.redact_cached(f"password {password}") == f"password {secrets.REDACTED}"
