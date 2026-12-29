"""Named connections (ADR 0052): persistence, encryption, env merge, step resolution."""

from __future__ import annotations

import pytest
from helpers import not_none

from fabrikant import config, connections, llm, secrets
from fabrikant.connections import AuthMode, Connection, ConnectionKind, InvalidConnection, ModelSpec, Source
from fabrikant.tokens import TokenCounts

AGENT = ConnectionKind.AGENT
LLM = ConnectionKind.LLM


def _agent(name="oc", **kw) -> Connection:
    base = {"driver": "opencode", "endpoint": "http://127.0.0.1:4096", "model": "llama/q", "secret": "pw-secret-123"}
    return Connection(name=name, kind=AGENT, **{**base, **kw})


def _llm(name="local", **kw) -> Connection:
    base = {"driver": "http", "endpoint": "http://x/v1/chat/completions", "model": "m", "secret": "key-secret-123"}
    return Connection(name=name, kind=LLM, **{**base, **kw})


def _claude(name="cc", **kw) -> Connection:
    base = {"driver": "claude_code", "model": "sonnet", "secret": "sk-ant-api03-connection", "auth_mode": "api_key"}
    return Connection(name=name, kind=AGENT, **{**base, **kw})


@pytest.fixture(autouse=True)
def _no_agent_env(monkeypatch):
    for var in ("FABRIKANT_AGENT_BACKEND", "FABRIKANT_AGENT_ENDPOINT", "FABRIKANT_AGENT_MODEL", "FABRIKANT_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------- Validation
@pytest.mark.parametrize(
    "conn",
    [
        _agent(name="-bad"),
        _agent(name="a b"),
        _agent(driver="nope"),
        _agent(model=""),
        _agent(endpoint=""),
        _llm(driver="nope"),
        _llm(endpoint=""),
        _llm(driver="claude", model=""),
        _llm(driver="opencode", endpoint="", model=""),  # built-in opencode: model missing
    ],
)
def test_validate_rejects(conn):
    with pytest.raises(InvalidConnection):
        conn.validate()


def test_validate_accepts_cli_and_oneshot_backend():
    _llm(name="c", driver="claude", endpoint="", secret="").validate()
    _agent(name="cc", driver="claude_code", endpoint="", model="m", secret="").validate()
    _claude().validate()
    # built-in opencode provider: no endpoint needed, only a model
    _llm(name="oc", driver="opencode", endpoint="", model="deepseek-v4.1-flash-free", secret="").validate()


def test_validate_messages_name_the_opencode_driver_once():
    """The built-in opencode driver is also a CLI driver now: its own message stays, the driver list has it once."""
    from fabrikant.i18n import t

    with pytest.raises(InvalidConnection) as exc:
        _llm(driver="opencode", endpoint="", model="").validate()
    assert str(exc.value) == t("connections.opencode_builtin_needs_model")
    with pytest.raises(InvalidConnection) as exc:
        _llm(driver="nope").validate()
    assert str(exc.value).count("opencode") == 1


def test_builtin_opencode_connection_is_an_opencode_cli_provider():
    conn = _llm(name="free", driver="opencode", endpoint="", model="deepseek-v4.1-flash-free", secret="")
    assert conn.as_llm_provider() == {
        "name": "free",
        "url": "",
        "cli": "opencode",
        "model": "deepseek-v4.1-flash-free",
        "key": "",
        "models": [],
    }


def test_from_payload_rejects_unknown_auth_mode():
    with pytest.raises(InvalidConnection) as exc:
        Connection.from_payload(
            "cc",
            "agent",
            {
                "driver": "claude_code",
                "model": "m",
                "secret": "sk-ant-oat01-test",
                "auth_mode": "bogus",
            },
        )
    assert "auth_mode" in str(exc.value) and "bogus" not in str(exc.value)


def test_invalid_auth_mode_error_never_echoes_the_submitted_value():
    conn = _claude(secret="", auth_mode="sk-ant-api03-pasted-into-the-wrong-field")
    with pytest.raises(InvalidConnection) as exc:
        conn.validate()
    message = str(exc.value)
    assert "auth_mode" in message and "pasted-into-the-wrong-field" not in message


def test_claude_code_secret_requires_an_explicit_auth_mode():
    conn = _claude(secret="sk-ant-oat01-test", auth_mode=None)
    with pytest.raises(InvalidConnection) as exc:
        conn.validate()
    message = str(exc.value)
    assert conn.name in message and "auth_mode" in message
    assert "sk-ant-oat01-test" not in message


def test_claude_code_auth_mode_checks_the_secret_prefix():
    _claude(secret="sk-ant-api03-key", auth_mode="api_key").validate()
    _claude(secret="sk-ant-oat01-token", auth_mode="subscription").validate()
    for conn in (
        _claude(secret="sk-ant-oat01-token", auth_mode="api_key"),
        _claude(secret="sk-ant-api03-key", auth_mode="subscription"),
    ):
        with pytest.raises(InvalidConnection) as exc:
            conn.validate()
        message = str(exc.value)
        assert conn.name in message and "sk-ant-api" in message
        assert conn.secret not in message


@pytest.mark.parametrize("conn", [_agent(auth_mode="api_key"), _llm(auth_mode="subscription")])
def test_auth_mode_is_refused_for_non_claude_code_connections(conn):
    with pytest.raises(InvalidConnection) as exc:
        conn.validate()
    assert conn.name in str(exc.value) and "auth_mode" in str(exc.value)


@pytest.mark.parametrize(
    ("mode", "secret"),
    [("api_key", "sk-ant-api03-persist"), ("subscription", "sk-ant-oat01-persist")],
)
def test_save_persists_auth_mode_without_exposing_the_secret(mode, secret):
    connections.save_connection(_claude(name="cc", secret=secret, auth_mode=mode))
    saved = connections.get_connection("cc", AGENT)
    assert saved is not None and saved.auth_mode == mode
    pub = saved.public()
    assert pub["auth_mode"] == mode and secret not in str(pub)


def test_public_auth_mode_is_empty_when_unset():
    assert _agent().public()["auth_mode"] == ""


def test_empty_string_auth_mode_is_normalized_to_unset():
    agent = _agent(auth_mode="")
    agent.validate()
    assert agent.auth_mode is None and agent.public()["auth_mode"] == ""
    claude = _claude(auth_mode="")
    assert claude.auth_mode is None
    with pytest.raises(InvalidConnection) as exc:
        claude.validate()
    assert claude.name in str(exc.value) and "auth_mode" in str(exc.value)


def test_update_keeping_a_claude_secret_validates_it_against_the_submitted_mode():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-kept", auth_mode="subscription"))
    with pytest.raises(InvalidConnection) as exc:
        connections.save_connection(_claude(name="cc", secret="", auth_mode="api_key"), keep_secret=True)
    assert "sk-ant-api" in str(exc.value)
    with pytest.raises(InvalidConnection) as exc:
        connections.save_connection(_claude(name="cc", secret="", auth_mode=None), keep_secret=True)
    assert "auth_mode" in str(exc.value)
    saved = connections.save_connection(
        _claude(name="cc", secret="", auth_mode="subscription", model="opus"), keep_secret=True
    )
    assert saved.auth_mode == "subscription" and saved.model == "opus"
    assert saved.secret == "sk-ant-oat01-kept"


def test_clear_secret_allows_saving_a_claude_connection_without_auth_mode():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-old", auth_mode="subscription"))
    saved = connections.save_connection(_claude(name="cc", secret="", auth_mode=None))
    assert saved.secret == "" and saved.auth_mode is None


def test_changing_the_driver_cannot_keep_a_stored_secret():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-kept", auth_mode="subscription"))
    with pytest.raises(InvalidConnection) as exc:
        connections.save_connection(
            _agent(name="cc", endpoint="http://127.0.0.1:4096", model="p/m", secret=""), keep_secret=True
        )
    message = str(exc.value)
    assert "cc" in message and "secret" in message.lower() and "sk-ant-oat01-kept" not in message
    # Clearing the old secret works.
    saved = connections.save_connection(_agent(name="cc", endpoint="http://127.0.0.1:4096", model="p/m", secret=""))
    assert saved.driver == "opencode" and saved.secret == ""


def test_changing_an_llm_driver_cannot_keep_a_stored_secret():
    connections.save_connection(_llm(name="llm", secret="key-secret-123"))
    with pytest.raises(InvalidConnection) as exc:
        connections.save_connection(_llm(name="llm", driver="claude", endpoint="", secret=""), keep_secret=True)
    message = str(exc.value)
    assert "llm" in message and "secret" in message.lower() and "key-secret-123" not in message


def test_changing_the_driver_to_claude_code_cannot_keep_an_opencode_password():
    connections.save_connection(_agent(name="oc"))
    with pytest.raises(InvalidConnection) as exc:
        connections.save_connection(
            Connection(
                "oc",
                AGENT,
                driver="claude_code",
                model="sonnet",
                secret="",
                auth_mode=AuthMode.SUBSCRIPTION,
            ),
            keep_secret=True,
        )
    message = str(exc.value)
    assert "oc" in message and "secret" in message.lower() and "pw-secret-123" not in message
    # Entering a new secret works.
    saved = connections.save_connection(_claude(name="oc", secret="sk-ant-api03-new", auth_mode="api_key"))
    assert saved.driver == "claude_code" and saved.secret == "sk-ant-api03-new"


def test_resolve_step_carries_auth_mode_next_to_the_password():
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-step", auth_mode="api_key"))
    step, name = connections.resolve_step({"type": "agent", "connection": "cc"})
    assert name == "cc" and step["backend"] == "claude_code"
    assert step["auth_mode"] == "api_key" and step["password"] == "sk-ant-api03-step"


def test_resolve_step_leaves_out_a_claude_connection_secret_without_auth_mode(caplog):
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-legacy", auth_mode=None), keep_auth_mode=True)
    caplog.clear()
    step, name = connections.resolve_step({"type": "agent", "connection": "cc"})
    assert name == "cc" and step["backend"] == "claude_code" and "password" not in step
    assert "cc" in caplog.text and "auth_mode" in caplog.text and "sk-ant-oat01-legacy" not in caplog.text
    caplog.clear()
    display, _ = connections.resolve_step({"type": "agent", "connection": "cc"}, with_secret=False)
    assert "password" not in display and not caplog.records


def test_from_payload_rejects_unknown_kind():
    with pytest.raises(InvalidConnection):
        Connection.from_payload("x", "bogus", {})


def test_public_never_contains_secret():
    pub = _agent().public()
    assert pub["secret_set"] is True
    assert "pw-secret-123" not in str(pub) and "secret" not in {k for k in pub if k != "secret_set"}


# ---------------------------------------------------------------- Persistence + encryption
def test_save_and_read_roundtrip_encrypts_at_rest():
    connections.save_connection(_agent())
    assert connections.get_connection("oc", AGENT).secret == "pw-secret-123"
    with connections._store().read_tx() as db:
        raw = db.exec_driver_sql("SELECT secret FROM connections").scalar()
    assert raw and "pw-secret-123" not in raw


def test_key_file_created_with_0600():
    connections.save_connection(_agent())
    key_file = config.STATE_DIR / connections.SECRET_KEY_FILE
    assert key_file.is_file() and key_file.stat().st_mode & 0o777 == 0o600


def test_env_key_takes_precedence(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("FABRIKANT_SECRET_KEY", Fernet.generate_key().decode())
    connections.save_connection(_agent())
    assert not (config.STATE_DIR / connections.SECRET_KEY_FILE).exists()
    assert connections.get_connection("oc", AGENT).secret == "pw-secret-123"


def test_wrong_key_yields_empty_secret_not_crash(monkeypatch):
    from cryptography.fernet import Fernet

    connections.save_connection(_agent())
    monkeypatch.setenv("FABRIKANT_SECRET_KEY", Fernet.generate_key().decode())
    conn = connections.get_connection("oc", AGENT)
    assert conn.secret == "" and conn.secret_unreadable
    assert conn.public()["secret_set"] is True and conn.public()["secret_unreadable"] is True


def test_apply_rejects_unreadable_secret(monkeypatch):
    from cryptography.fernet import Fernet

    connections.save_connection(_agent())
    monkeypatch.setenv("FABRIKANT_SECRET_KEY", Fernet.generate_key().decode())
    with pytest.raises(connections.UndecryptableSecret):
        connections.apply_to_step({"type": "agent", "connection": "oc"})


def test_decrypt_raises_on_foreign_token():
    from cryptography.fernet import Fernet

    token = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    with pytest.raises(connections.UndecryptableSecret):
        connections.decrypt(token)


def test_key_file_creation_survives_concurrent_winner(monkeypatch):
    """Another process creates the key file between exists() and link() → its key wins."""
    key_file = config.STATE_DIR / connections.SECRET_KEY_FILE
    real_link = connections.os.link

    def racing_link(src, dst):
        key_file.write_bytes(b"winner-key")
        real_link(src, dst)  # → FileExistsError

    monkeypatch.setattr(connections.os, "link", racing_link)
    assert connections._load_key() == b"winner-key"
    assert not list(key_file.parent.glob("*.tmp"))


def test_concurrent_first_use_yields_one_valid_key():
    import threading

    keys: list[bytes] = []
    threads = [threading.Thread(target=lambda: keys.append(connections._load_key())) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(keys)) == 1 and len(keys[0]) == 44


def test_keep_secret_on_update_and_clear():
    connections.save_connection(_agent())
    connections.save_connection(_agent(secret="", model="other"), keep_secret=True)
    got = connections.get_connection("oc", AGENT)
    assert (got.secret, got.model) == ("pw-secret-123", "other")
    connections.save_connection(_agent(secret=""))
    assert connections.get_connection("oc", AGENT).secret == ""


def test_kind_clash_on_same_name_rejected():
    connections.save_connection(_agent(name="dup"))
    with pytest.raises(InvalidConnection):
        connections.save_connection(_llm(name="dup"))


def test_single_default_per_kind():
    connections.save_connection(_agent("a", is_default=True))
    connections.save_connection(_agent("b", is_default=True))
    connections.save_connection(_llm("l", is_default=True))
    assert connections.default_connection(AGENT).name == "b"
    assert connections.default_connection(LLM).name == "l"


def test_delete():
    connections.save_connection(_agent())
    assert connections.delete_connection("oc") is True
    assert connections.delete_connection("oc") is False
    assert connections.get_connection("oc", AGENT) is None


# ---------------------------------------------------------------- Model list (ADR 0052 amendment 2026-12-09)
def test_models_roundtrip_persists_the_list():
    models = (ModelSpec(id="qwen-big"), ModelSpec(id="qwen-small", pricing={"input_usd_per_mtok": 0.5}))
    connections.save_connection(_llm("multi", models=models))
    got = connections.get_connection("multi", LLM)
    assert got.models == models  # id + pricing fields survive the DB round trip
    assert got.model == "m"  # the `model` column stays the default model, independent of the list


def test_models_default_empty_for_single_model_connections():
    connections.save_connection(_llm("single"))
    assert connections.get_connection("single", LLM).models == ()


def test_public_exposes_models_without_the_secret():
    connections.save_connection(_llm("multi", models=(ModelSpec(id="a"),)))
    pub = connections.get_connection("multi", LLM).public()
    assert pub["models"] == [{"id": "a"}]
    assert "secret" not in pub and pub["secret_set"] is True


def test_from_payload_parses_models_and_rejects_bad_ones():
    conn = Connection.from_payload(
        "c",
        "llm",
        {"driver": "http", "endpoint": "http://e/v1", "model": "m", "models": [{"id": "a"}, {"id": "b", "input": 1}]},
    )
    assert conn.models == (ModelSpec(id="a"), ModelSpec(id="b", pricing={"input": 1}))
    with pytest.raises(InvalidConnection):
        Connection.from_payload("c", "llm", {"models": "not-a-list"})
    with pytest.raises(InvalidConnection):
        Connection.from_payload("c", "llm", {"models": [{"no_id": 1}]})
    with pytest.raises(InvalidConnection):
        Connection.from_payload("c", "llm", {"models": ["not-an-object"]})


def test_from_payload_rejects_model_ids_with_control_characters():
    """A model id is sent to the provider and persisted line-based: no newline/control characters."""
    with pytest.raises(InvalidConnection, match=r"a\\nb"):
        Connection.from_payload("c", "llm", {"models": [{"id": "a\nb"}]})


def test_model_spec_is_hashable_despite_its_pricing_dict():
    spec = ModelSpec(id="a", pricing={"input_usd_per_mtok": 1})
    assert hash(spec) == hash(ModelSpec(id="a", pricing={"input_usd_per_mtok": 1}))
    assert len({spec, ModelSpec(id="a", pricing={"input_usd_per_mtok": 1})}) == 1


@pytest.mark.parametrize(
    ("pricing", "expected"),
    [
        # 1000 fresh input at $2, 500 cache read at $0.5, 100 cache write at $4, 200 output at $10 (per 1M)
        ({"input": 2, "output": 10, "cache_read": 0.5, "cache_write": 4}, (1000 * 2 + 500 * 0.5 + 100 * 4 + 200 * 10)),
        # missing cache prices: cache tokens billed at the input price
        ({"input": 2, "output": 10}, (1600 * 2 + 200 * 10)),
        ({"input": 0, "output": 0}, 0.0),  # a free model is priced 0
        ({}, None),  # no price: unknown, never a fake 0
        ({"input": 2}, None),  # output price missing
        ({"input": "2", "output": 10}, None),  # text is not a price
        ({"input": True, "output": 10}, None),  # nor a bool
        ({"input": -1, "output": 10}, None),
        ({"input": float("nan"), "output": 10}, None),
        ({"input_usd_per_mtok": 2}, None),  # other fields are stored only
    ],
)
def test_model_spec_list_price(pricing, expected):
    tokens = TokenCounts(input=1600, output=200, cache_read=500, cache_write=100)
    got = ModelSpec(id="m", pricing=pricing).list_price(tokens)
    assert got == (None if expected is None else pytest.approx(expected / 1_000_000))


def test_connection_model_spec_finds_the_entry_or_the_default():
    big, small = ModelSpec(id="big", pricing={"input": 1, "output": 2}), ModelSpec(id="small")
    conn = Connection(name="c", kind=ConnectionKind.LLM, driver="http", model="big", models=(big, small))
    assert conn.model_spec("small") is small
    assert conn.model_spec() is big  # empty → the connection's default model
    assert conn.model_spec("other") is None  # outside the list: passes through unpriced


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("cache_read", "3$"),
        ("cache_read", None),
        ("cache_read", -0.5),
        ("cache_read", True),
        ("cache_read", float("inf")),
        ("input", "x"),
        ("output", float("nan")),
    ],
)
def test_from_payload_rejects_a_malformed_price(key, bad):
    """API path: a malformed price is a 400, not a silently unpriced run."""
    entry = {"id": "a", "input": 1, "output": 2} | {key: bad}
    with pytest.raises(InvalidConnection, match=key):
        Connection.from_payload("c", "llm", {"models": [entry]})


def test_model_spec_list_price_clamps_fresh_input_on_inconsistent_counts():
    """``input < cache_read + cache_write`` (inconsistent backend numbers): fresh input is 0, not negative."""
    spec = ModelSpec(id="m", pricing={"input": 2, "output": 10, "cache_read": 1})
    got = spec.list_price(TokenCounts(input=100, output=0, cache_read=300))
    assert got == pytest.approx(300 * 1 / 1_000_000)


def test_load_models_keeps_entries_with_a_malformed_price():
    """Read path stays lenient: a stored entry with a bad price keeps its id and is just unpriced."""
    (spec,) = connections._load_models('[{"id": "a", "input": "x", "output": 1}]')
    assert spec.id == "a" and spec.list_price(TokenCounts(input=10)) is None


def test_load_models_is_lenient_on_broken_rows():
    """A stored ``models`` value that cannot be read must not break the listing (empty result)."""
    assert connections._load_models("") == ()
    assert connections._load_models("not json") == ()
    assert connections._load_models('{"id": "a"}') == ()  # a JSON object, not a list
    assert connections._load_models('[{"id": "a"}, {"no_id": 1}, "junk"]') == (ModelSpec(id="a"),)  # skips bad entries
    assert connections._load_models('[{"id": "a\\nb"}, {"id": "ok"}]') == (ModelSpec(id="ok"),)  # control chars


def test_save_without_models_keeps_the_stored_list():
    connections.save_connection(_llm("multi", models=(ModelSpec(id="a"), ModelSpec(id="b"))))
    # An update that does not carry models (e.g. only the endpoint changes) must not wipe the list.
    connections.save_connection(_llm("multi", endpoint="http://other/v1"), keep_models=True)
    got = connections.get_connection("multi", LLM)
    assert [m.id for m in got.models] == ["a", "b"]
    assert got.endpoint == "http://other/v1"


def test_save_with_empty_models_clears_the_list():
    connections.save_connection(_llm("multi", models=(ModelSpec(id="a"),)))
    connections.save_connection(_llm("multi", models=()))  # keep_models defaults to False → overwrite
    assert connections.get_connection("multi", LLM).models == ()


def test_as_llm_provider_carries_the_models():
    connections.save_connection(_llm("multi", models=(ModelSpec(id="a"), ModelSpec(id="b"))))
    prov = llm.get_provider("multi")
    assert prov["model"] == "m"  # default model
    assert prov["models"] == [{"id": "a"}, {"id": "b"}]


# ---------------------------------------------------------------- Env-Merge
def test_env_connections_are_read_only_sources(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    monkeypatch.setenv("FABRIKANT_LLM_URL", "http://l/v1")
    monkeypatch.setenv("FABRIKANT_LLM_MODEL", "lm")
    by_name = {c.name: c for c in connections.list_connections()}
    assert by_name["env"].source is Source.ENV and by_name["env"].endpoint == "http://e:1"
    assert by_name["default"].kind is LLM and by_name["default"].source is Source.ENV


def test_db_connection_overrides_env_of_same_name(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LLM_URL", "http://l/v1")
    monkeypatch.setenv("FABRIKANT_LLM_MODEL", "lm")
    connections.save_connection(_llm("default", model="from-ui"))
    assert [p["model"] for p in llm.list_providers() if p["name"] == "default"] == ["from-ui"]


def test_ui_llm_connection_listed_and_default_selected(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LLM_URL", "http://l/v1")
    monkeypatch.setenv("FABRIKANT_LLM_MODEL", "lm")
    connections.save_connection(_llm("local"))
    assert {p["name"] for p in llm.list_providers()} == {"default", "local"}
    assert llm.default_name() == "default"
    connections.save_connection(_llm("local", is_default=True))
    assert llm.default_name() == "local"
    provider = llm.get_provider("local")
    assert provider["key"] == "key-secret-123" and provider["url"].startswith("http://x")


def test_llm_cli_connection_provider_shape():
    connections.save_connection(_llm("cc", driver="claude", endpoint="", secret=""))
    assert llm.get_provider("cc") == {
        "name": "cc",
        "url": "",
        "cli": "claude",
        "model": "m",
        "key": "",
        "models": [],
    }


# ---------------------------------------------------------------- Step resolution
def test_apply_ignores_non_agent_steps():
    step = {"type": "shell", "cmd": "true", "connection": "ignored"}
    assert connections.apply_to_step(step) is step


def test_apply_named_connection_fills_gaps_and_step_wins():
    connections.save_connection(_agent())
    out = connections.apply_to_step({"type": "agent", "connection": "oc", "model": "step/model"})
    assert (out["backend"], out["endpoint"], out["model"], out["password"]) == (
        "opencode",
        "http://127.0.0.1:4096",
        "step/model",
        "pw-secret-123",
    )


def test_apply_unknown_connection_or_backend_conflict_raises():
    connections.save_connection(_agent())
    with pytest.raises(InvalidConnection, match="unbekannt"):
        connections.apply_to_step({"type": "agent", "connection": "nope"})
    with pytest.raises(InvalidConnection, match="passt nicht"):
        connections.apply_to_step({"type": "review", "connection": "oc", "backend": "codex"})


def test_unknown_connection_in_a_worker_without_state_db_explains_the_cause(monkeypatch):
    """A worker has no server state DB: a UI connection is unknown there — the error says why
    and what to use instead (env or step fields), instead of only the bare name."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    with pytest.raises(InvalidConnection) as exc:
        connections.apply_to_step({"type": "agent", "connection": "ui-only"})
    message = str(exc.value)
    assert "worker" in message and "state database" in message and "FABRIKANT_AGENT" in message


def test_worker_without_a_reachable_state_db_reports_the_cause_instead_of_a_db_error(monkeypatch):
    """A worker whose state DB is missing/unreadable must not leak a database traceback:
    the default falls back to env/step fields and an explicit name reports the cause."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    step = {"type": "agent", "prompt": "x"}
    assert connections.apply_to_step(step) is step
    with pytest.raises(InvalidConnection) as exc:
        connections.apply_to_step({"type": "agent", "connection": "ui-only"})
    assert "state database" in str(exc.value) and "worker" in str(exc.value)


def test_env_agent_connection_resolves_without_a_state_db(monkeypatch):
    """An unreadable state DB must not hide the env-defined agent connection (Issue #238)."""
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    out = connections.apply_to_step({"type": "agent", "connection": "env"})
    assert (out["backend"], out["endpoint"], out["model"]) == ("opencode", "http://e:1", "p/m")


def test_display_only_fallback_hides_env_agent_password_without_a_state_db(monkeypatch):
    """``with_secret=False`` promises no password; the env fallback must strip the env secret too."""
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    monkeypatch.setenv("FABRIKANT_AGENT_PASSWORD", "env-secret-123")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    out = connections.apply_to_step({"type": "agent", "connection": "env"}, with_secret=False)
    assert "password" not in out
    assert connections.resolve_connection(None, AGENT, with_secret=False).secret == ""
    monkeypatch.setattr(connections, "db_connections", lambda *a, **k: [])
    assert next(c for c in connections.list_connections(with_secret=False) if c.name == "env").secret == ""


def test_resolve_default_llm_falls_back_to_env_without_a_state_db(monkeypatch):
    """A worker's unreadable state DB must not hide the default env LLM provider either."""
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "envllm")
    monkeypatch.setenv("FABRIKANT_LLM_ENVLLM_URL", "http://env:1/v1")
    monkeypatch.setenv("FABRIKANT_LLM_ENVLLM_MODEL", "m")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    conn = connections.resolve_connection(None, LLM)
    assert conn is not None and (conn.name, conn.source) == ("envllm", Source.ENV)


def test_resolve_default_falls_back_to_env_without_a_ui_default(monkeypatch):
    """A worker's fresh/empty state DB has no default connection; env stays the fallback (ADR 0052)."""
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "envllm")
    monkeypatch.setenv("FABRIKANT_LLM_ENVLLM_URL", "http://env:1/v1")
    monkeypatch.setenv("FABRIKANT_LLM_ENVLLM_MODEL", "m")
    assert connections.default_connection(LLM) is None
    conn = connections.resolve_connection(None, LLM)
    assert conn is not None and (conn.name, conn.source) == ("envllm", Source.ENV)


def test_resolve_prefers_ui_connection_over_env_when_the_state_db_is_healthy(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://env:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    connections.save_connection(_agent(name="env", endpoint="http://ui:1"))
    assert connections.resolve_connection("env", AGENT).endpoint == "http://ui:1"


def test_apply_default_connection_only_when_backend_matches():
    connections.save_connection(_agent(is_default=True))
    assert connections.apply_to_step({"type": "agent"})["endpoint"] == "http://127.0.0.1:4096"
    other = {"type": "agent", "backend": "claude_code"}
    assert connections.apply_to_step(other) is other


def test_apply_without_any_connection_is_noop():
    step = {"type": "agent", "prompt": "x"}
    assert connections.apply_to_step(step) is step


def test_env_agent_password_is_the_opencode_connection_secret(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    monkeypatch.setenv("FABRIKANT_AGENT_PASSWORD", "opencode-server-password")
    env = next(c for c in connections.env_connections() if c.name == "env")
    assert env.secret == "opencode-server-password"
    assert connections.apply_to_step({"type": "agent"})["password"] == "opencode-server-password"


def test_env_agent_password_is_not_a_claude_code_connection_secret(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "claude_code")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "sonnet")
    monkeypatch.setenv("FABRIKANT_AGENT_PASSWORD", "opencode-server-password")
    env = next(c for c in connections.env_connections() if c.name == "env")
    assert env.driver == "claude_code" and env.secret == ""
    step = connections.apply_to_step({"type": "agent"})
    assert step["backend"] == "claude_code" and "password" not in step


def test_resolve_step_names_the_connection_the_step_runs_on(monkeypatch):
    connections.save_connection(_agent(name="oc", driver="opencode", secret="pw"))
    connections.save_connection(
        _agent(
            name="cc-default",
            driver="claude_code",
            model="sonnet",
            secret="sk-ant-oat01-default",
            auth_mode="subscription",
            is_default=True,
        )
    )

    def name(**step):
        return connections.resolve_step({"type": "agent", **step})[1]

    assert name(connection="oc") == "oc"
    assert name() == "cc-default"
    assert name(backend="opencode") == ""  # the default connection has another driver
    assert connections.resolve_step({"type": "shell"}) == ({"type": "shell"}, "")
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    monkeypatch.setattr(connections, "db_connections", lambda *a, **k: [])
    assert name() == "env"


@pytest.mark.parametrize("own", [{"endpoint": "http://own:1"}, {"username": "me"}, {"password": "own-password"}])
def test_resolve_step_names_no_connection_when_the_step_overrides_its_target(own):
    connections.save_connection(_agent(name="oc", driver="opencode", secret="pw"))
    step, name = connections.resolve_step({"type": "agent", "connection": "oc", **own})
    assert name == ""
    assert own.items() <= step.items()


@pytest.mark.parametrize("leftover", [{"endpoint": "http://leftover:1"}, {"username": "leftover"}])
def test_resolve_step_claude_code_leftover_endpoint_and_username_are_not_own_targets(leftover):
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    step, name = connections.resolve_step({"type": "agent", "connection": "cc", **leftover})
    assert name == "cc"
    assert step["password"] == "sk-ant-api03-conn" and step["auth_mode"] == "api_key"


def test_resolve_step_claude_code_step_password_wins_over_the_connection():
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    step, name = connections.resolve_step(
        {"type": "agent", "connection": "cc", "password": "sk-ant-oat01-own", "auth_mode": "subscription"}
    )
    assert name == ""
    assert step["password"] == "sk-ant-oat01-own" and step["auth_mode"] == "subscription"


def test_resolve_step_claude_code_step_password_without_auth_mode_is_not_used(caplog):
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    step, name = connections.resolve_step(
        {"type": "agent", "name": "build", "connection": "cc", "password": "sk-ant-oat01-own"}
    )
    assert name == "cc" and step["password"] == "sk-ant-api03-conn" and step["auth_mode"] == "api_key"
    assert "Step 'build'" in caplog.text and "auth_mode" in caplog.text and "sk-ant-oat01-own" not in caplog.text


@pytest.mark.parametrize(
    ("mode", "secret"),
    [("api_key", "sk-ant-oat01-own"), ("subscription", "sk-ant-api03-own")],
)
def test_resolve_step_claude_code_step_password_prefix_error_names_the_step(mode, secret):
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    with pytest.raises(InvalidConnection) as exc:
        connections.resolve_step(
            {"type": "agent", "name": "build", "connection": "cc", "password": secret, "auth_mode": mode}
        )
    message = str(exc.value)
    assert "Step 'build'" in message and "auth_mode" in message
    assert "Connection 'cc'" not in message and "Verbindung 'cc'" not in message
    assert secret not in message


def test_resolve_step_claude_code_step_password_invalid_auth_mode_names_the_step_without_echo():
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    wrong_mode = "sk-ant-api03-pasted-into-auth_mode"
    with pytest.raises(InvalidConnection) as exc:
        connections.resolve_step(
            {
                "type": "agent",
                "name": "build",
                "connection": "cc",
                "password": "sk-ant-oat01-own",
                "auth_mode": wrong_mode,
            }
        )
    message = str(exc.value)
    assert "Step 'build'" in message and "auth_mode" in message
    assert "Connection 'cc'" not in message and "Verbindung 'cc'" not in message
    assert wrong_mode not in message and "sk-ant-oat01-own" not in message


def test_resolve_step_auth_mode_is_not_an_own_target_and_connection_mode_wins():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-sub", auth_mode="subscription"))
    step, name = connections.resolve_step({"type": "agent", "connection": "cc", "auth_mode": "api_key"})
    assert name == "cc"
    assert step["auth_mode"] == "subscription" and step["password"] == "sk-ant-oat01-sub"


def test_resolve_step_connection_without_mode_ignores_a_step_auth_mode():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-legacy", auth_mode=None), keep_auth_mode=True)
    step, _ = connections.resolve_step({"type": "agent", "connection": "cc", "auth_mode": "subscription"})
    assert "password" not in step and not step["auth_mode"]


def test_a_client_that_does_not_send_auth_mode_keeps_the_stored_one():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-kept", auth_mode="subscription"))
    update = _claude(name="cc", secret="", auth_mode=None, model="opus")
    saved = connections.save_connection(update, keep_secret=True, keep_auth_mode=True)
    assert saved.auth_mode == "subscription" and saved.model == "opus" and saved.secret == "sk-ant-oat01-kept"
    with pytest.raises(InvalidConnection):  # a new secret has to fit the kept mode
        connections.save_connection(_claude(name="cc", secret="sk-ant-api03-new", auth_mode=None), keep_auth_mode=True)


def test_unused_claude_secrets_names_each_connection_and_step_once():
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-legacy", auth_mode=None), keep_auth_mode=True)
    connections.save_connection(_claude(name="ok", secret="sk-ant-oat01-used", auth_mode="subscription"))
    own = {"type": "agent", "backend": "claude_code", "password": "sk-ant-oat01-own"}
    steps = [
        {"type": "agent", "name": "a", "connection": "cc"},
        {"type": "review", "name": "b", "connection": "cc"},
        {"type": "agent", "name": "c", "connection": "ok"},
        {**own, "name": "d"},
        {**own, "name": "e", "auth_mode": "subscription"},
        {"type": "shell", "name": "f", "cmd": "true"},
    ]
    found = connections.unused_claude_secrets({"loops": {"l": {"steps": steps}}})
    assert len(found) == 2 and "'cc'" in found[0] and "'d'" in found[1]
    assert "sk-ant" not in "".join(found)


@pytest.mark.parametrize(
    ("step", "named"),
    [
        ({"connection": "cc", "password": "sk-ant-oat01-own"}, ["'s'", "'cc'"]),  # both are left out at runtime
        ({"password": "sk-ant-oat01-own", "auth_mode": "subscription"}, []),
        ({}, ["'cc'"]),  # the default connection
        ({"connection": "{conn}"}, []),  # only known at runtime
        ({"backend": "codex"}, []),
    ],
)
def test_unused_claude_secrets_matches_the_run(step, named):
    legacy = _claude(name="cc", secret="sk-ant-oat01-legacy", auth_mode=None, is_default=True)
    connections.save_connection(legacy, keep_auth_mode=True)
    found = connections.unused_claude_secrets({"loops": {"l": {"steps": [{"type": "agent", "name": "s", **step}]}}})
    assert len(found) == len(named) and all(name in text for name, text in zip(named, found, strict=True))


def test_unused_claude_secrets_sees_the_backend_from_the_environment(monkeypatch, caplog):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "claude_code")
    step = {"type": "agent", "name": "s", "password": "sk-ant-oat01-own"}
    connections.resolve_step(step)
    found = connections.unused_claude_secrets({"loops": {"l": {"steps": [step]}}})
    assert len(found) == 1 and "'s'" in found[0] and found[0] in caplog.text


def test_update_without_auth_mode_treats_a_malformed_stored_mode_as_unset():
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    t = connections.connections_table
    with connections._store().write_tx() as db:
        db.execute(t.update().where(t.c.name == "cc").values(auth_mode="broken"))
    saved = connections.save_connection(
        _claude(name="cc", secret="", auth_mode=None), keep_secret=True, keep_auth_mode=True
    )
    assert saved.auth_mode is None


def test_saving_a_secret_without_mode_warns_without_the_secret(caplog):
    connections.save_connection(_claude(name="cc", secret="sk-ant-oat01-new", auth_mode=None), keep_auth_mode=True)
    assert "auth_mode" in caplog.text and "'cc'" in caplog.text and "sk-ant" not in caplog.text


def test_a_blank_claude_secret_counts_as_none(caplog):
    connections.validate_claude_auth("   ", None, subject="x")
    assert "auth_mode" not in caplog.text


@pytest.mark.parametrize("blank", ["", "   "])
def test_resolve_step_blank_password_counts_as_not_set(blank):
    connections.save_connection(_claude(name="cc", secret="sk-ant-api03-conn", auth_mode="api_key"))
    step, name = connections.resolve_step({"type": "agent", "connection": "cc", "password": blank})
    assert name == "cc"
    assert step["password"] == "sk-ant-api03-conn" and step["auth_mode"] == "api_key"


def test_env_agent_connection_is_selectable_by_name(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    monkeypatch.setenv("FABRIKANT_AGENT_ENDPOINT", "http://e:1")
    monkeypatch.setenv("FABRIKANT_AGENT_MODEL", "p/m")
    out = connections.apply_to_step({"type": "agent", "connection": "env"})
    assert out["endpoint"] == "http://e:1"


# ---------------------------------------------------------------- Masking
def test_connection_secrets_are_redacted_in_logs():
    connections.save_connection(_agent())
    connections._invalidate()
    assert secrets._redact("token=pw-secret-123 ok") == "token=[REDACTED] ok"


def test_connection_changes_refresh_the_process_log_snapshot(monkeypatch):
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    connections.save_connection(_agent(secret="fresh-secret-456"))
    assert "fresh-secret-456" in secrets._source_snapshot
    assert secrets.redact_cached("x fresh-secret-456") == "x [REDACTED]"
    assert connections.delete_connection("oc") is True
    assert "fresh-secret-456" not in secrets._source_snapshot


def test_secret_values_negative_cache_on_db_failure(monkeypatch):
    calls = []

    def boom(*a, **kw):
        calls.append(1)
        raise RuntimeError("db down")

    connections._invalidate()
    monkeypatch.setattr(connections, "db_connections", boom)
    assert connections.secret_values() == [] and connections.secret_values() == []
    assert len(calls) == 1  # a second call does not hit the DB again
    # window expired
    connections._secret_cache_failed_at = not_none(connections._secret_cache_failed_at) - connections.SECRET_RETRY_S - 1
    connections.secret_values()
    assert len(calls) == 2


def test_save_invalidates_failed_secret_cache():
    connections._secret_cache_failed_at = 1e12
    connections.save_connection(_agent())
    assert connections._secret_cache_failed_at is None


def test_secret_cache_expires_after_ttl(monkeypatch):
    """Changes by other processes become visible after the TTL (masking cache)."""
    connections._invalidate()
    connections.save_connection(_agent(secret="first-secret-1"))
    assert connections.secret_values() == ["first-secret-1"]
    # Another process writes directly to the DB without invalidating our cache:
    with connections._store().write_tx() as db:
        db.execute(
            connections.update(connections.connections_table).values(secret=connections.encrypt("second-secret-2"))
        )
    assert connections.secret_values() == ["first-secret-1"]  # still cached
    monkeypatch.setattr(
        connections, "_secret_cache_at", connections._secret_cache_at - connections.SECRET_CACHE_TTL_S - 1
    )
    assert connections.secret_values() == ["second-secret-2"]


def test_apply_without_secret_skips_decrypt(monkeypatch):
    connections.save_connection(_agent())

    def no_decrypt(token):
        raise AssertionError("decrypt must not run for display")

    monkeypatch.setattr(connections, "decrypt", no_decrypt)
    out = connections.apply_to_step({"type": "agent", "connection": "oc"}, with_secret=False)
    assert out["model"] == "llama/q" and "password" not in out


# ---------------------------------------------------------------- fabrikant validate
def _spec(*steps: dict) -> dict:
    return {"loops": {"dev": {"steps": list(steps)}}}


def test_unknown_references_lists_only_missing_agent_connections(monkeypatch):
    connections.save_connection(_agent())
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "claude_code")  # the env connection `env` counts as known
    spec = _spec(
        {"type": "agent", "name": "ok", "connection": "oc"},
        {"type": "review", "name": "envref", "connection": "env"},
        {"type": "pr_review", "name": "typo", "connection": "ocx"},
        {"type": "agent", "name": "var", "connection": "{conn}"},  # resolved only at runtime
        {"type": "shell", "name": "sh", "connection": "nope"},  # not an agent step
        {"type": "agent", "name": "plain"},
    )
    assert connections.unknown_references(spec) == ["dev/typo: Agent-Verbindung 'ocx' unbekannt"]


def test_unknown_references_without_refs_needs_no_db(monkeypatch):
    monkeypatch.setattr(connections, "list_connections", lambda *a, **k: pytest.fail("DB access without a reference"))
    assert connections.unknown_references(_spec({"type": "agent", "name": "a"})) == []


def test_min_masked_secret_len_matches_masking():
    """The UI warns from the same threshold at which masking kicks in."""
    short = "x" * (secrets.MIN_SECRET_LEN - 1)
    connections.save_connection(_agent(secret=short))
    assert short not in connections.secret_values()
    connections.save_connection(_agent(secret=short + "y"))
    assert short + "y" in connections.secret_values()
