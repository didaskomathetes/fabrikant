"""Per-user API tokens (ADR 0064, hosted profile): the store module, the ``/api/tokens`` routes, ``fabrikant token``,
redaction of a leaked token and the migration."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import timedelta

import pytest
from alembic import command
from pg_support import sqlite_only
from sqlalchemy import inspect, select

from fabrikant import api_tokens, auth, cli, config
from fabrikant.i18n import t
from fabrikant.runschema import api_tokens as table
from fabrikant.runstore_sql import alembic_config, make_engine, migrate, store_for_url
from fabrikant.secrets import REDACTED, redact_text, secret_shapes

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture(autouse=True)
def users(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.delenv("FABRIKANT_TOKEN", raising=False)
    auth._sessions.clear()
    for role in auth.ROLES:
        auth.add_user(role, PASSWORD, role)


def _later(monkeypatch, **delta):
    moved = config.utcnow() + timedelta(**delta)
    monkeypatch.setattr(config, "utcnow", lambda: moved)
    return moved


# ---------------------------------------------------------------- the store module


def test_a_token_is_stored_only_as_its_hash():
    created = api_tokens.create(auth.VIEWER, name="laptop", created_by="cli:me")

    assert created.secret.startswith(api_tokens.PREFIX)
    assert created.token.id.startswith(api_tokens.ID_PREFIX)
    with store_for_url(config.db_url()).read_tx() as conn:
        row = conn.execute(select(table)).mappings().one()
    assert created.secret not in json.dumps(dict(row))
    assert row["token_hash"] == api_tokens._hash(created.secret)
    assert row["username"] == auth.VIEWER and row["name"] == "laptop" and row["created_by"] == "cli:me"


def test_authenticate_returns_the_user_with_the_current_role():
    secret = api_tokens.create(auth.OPERATOR, created_by="t").secret

    assert api_tokens.authenticate(secret) == auth.Principal(auth.OPERATOR, auth.OPERATOR)
    auth.set_role(auth.OPERATOR, auth.VIEWER)
    assert api_tokens.authenticate(secret) == auth.Principal(auth.OPERATOR, auth.VIEWER)


@pytest.mark.parametrize("secret", ["", "nope", api_tokens.PREFIX, api_tokens.PREFIX + "unknown"])
def test_authenticate_refuses_what_is_no_token(secret):
    api_tokens.create(auth.VIEWER, created_by="t")
    assert api_tokens.authenticate(secret) is None


def test_expiry(monkeypatch):
    created = api_tokens.create(auth.VIEWER, expires_days=2, created_by="t")
    assert created.token.expires_at == created.token.created_at + timedelta(days=2)
    assert api_tokens.authenticate(created.secret) is not None

    now = _later(monkeypatch, days=2)
    assert api_tokens.authenticate(created.secret) is None
    assert api_tokens.get(created.token.id).status(now) == "expired"


def test_revocation_is_immediate_idempotent_and_kept():
    created = api_tokens.create(auth.VIEWER, created_by="t")
    first = api_tokens.revoke(created.token.id, revoked_by="admin")
    again = api_tokens.revoke(created.token.id, revoked_by="someone-else")

    assert api_tokens.authenticate(created.secret) is None
    assert first.revoked_by == again.revoked_by == "admin" and first.revoked_at == again.revoked_at
    assert [t.status(config.utcnow()) for t in api_tokens.list_tokens(auth.VIEWER)] == ["revoked"]


def test_revoking_an_unknown_token_fails():
    with pytest.raises(api_tokens.TokenError, match="tok_x"):
        api_tokens.revoke("tok_x", revoked_by="admin")


def test_a_deleted_user_s_token_no_longer_authenticates():
    secret = api_tokens.create(auth.VIEWER, created_by="t").secret
    remaining = auth.load_users()
    del remaining[auth.VIEWER]
    auth._save_users(remaining)
    assert api_tokens.authenticate(secret) is None


def test_a_re_created_user_does_not_get_the_old_token_back():
    created = api_tokens.create(auth.VIEWER, created_by="t")
    remaining = auth.load_users()
    del remaining[auth.VIEWER]
    auth._save_users(remaining)
    auth.add_user(auth.VIEWER, PASSWORD, auth.ADMIN)

    assert api_tokens.authenticate(created.secret) is None
    assert api_tokens.get(created.token.id).status(config.utcnow()) == "outdated"


def test_a_password_change_ends_the_user_s_tokens_but_a_role_change_does_not():
    old = api_tokens.create(auth.VIEWER, created_by="t")
    auth.set_role(auth.VIEWER, auth.OPERATOR)
    assert api_tokens.authenticate(old.secret) is not None

    auth.set_password(auth.VIEWER, "another-long-password")

    assert api_tokens.authenticate(old.secret) is None
    assert [t.status(config.utcnow()) for t in api_tokens.list_tokens(auth.VIEWER)] == ["outdated"]
    assert api_tokens.authenticate(api_tokens.create(auth.VIEWER, created_by="t").secret) is not None


@pytest.mark.parametrize(
    ("user", "kw", "match"),
    [
        ("ghost", {}, "ghost"),
        (auth.VIEWER, {"name": "x" * (api_tokens.MAX_NAME_LEN + 1)}, str(api_tokens.MAX_NAME_LEN)),
        (auth.VIEWER, {"expires_days": 0}, str(api_tokens.MAX_EXPIRY_DAYS)),
        (auth.VIEWER, {"expires_days": api_tokens.MAX_EXPIRY_DAYS + 1}, str(api_tokens.MAX_EXPIRY_DAYS)),
        (auth.VIEWER, {"expires_days": True}, str(api_tokens.MAX_EXPIRY_DAYS)),
        (auth.VIEWER, {"expires_days": "3"}, str(api_tokens.MAX_EXPIRY_DAYS)),
    ],
)
def test_create_refuses_bad_requests(user, kw, match):
    with pytest.raises(api_tokens.TokenError, match=match):
        api_tokens.create(user, created_by="t", **kw)


def test_last_use_is_recorded_at_most_once_per_resolution(monkeypatch):
    created = api_tokens.create(auth.VIEWER, created_by="t")
    api_tokens.authenticate(created.secret)
    first = api_tokens.get(created.token.id).last_used_at
    assert first is not None

    _later(monkeypatch, seconds=api_tokens.LAST_USED_RESOLUTION_S - 1)
    api_tokens.authenticate(created.secret)
    assert api_tokens.get(created.token.id).last_used_at == first

    moved = _later(monkeypatch, seconds=api_tokens.LAST_USED_RESOLUTION_S)
    api_tokens.authenticate(created.secret)
    assert api_tokens.get(created.token.id).last_used_at == moved


def test_list_newest_first_per_user_or_all(monkeypatch):
    a = api_tokens.create(auth.VIEWER, created_by="t").token
    _later(monkeypatch, seconds=1)
    b = api_tokens.create(auth.VIEWER, created_by="t").token
    c = api_tokens.create(auth.ADMIN, created_by="t").token

    assert [t.id for t in api_tokens.list_tokens(auth.VIEWER)] == [b.id, a.id]
    assert {t.id for t in api_tokens.list_tokens()} == {a.id, b.id, c.id}
    assert api_tokens.get("tok_none") is None


def test_payload_never_holds_the_secret():
    created = api_tokens.create(auth.VIEWER, name="n", expires_days=1, created_by="t")
    payload = created.token.to_payload()

    assert created.secret not in json.dumps(payload)
    assert payload["status"] == "active" and payload["expires_at"] and payload["revoked_at"] is None


def test_a_leaked_token_is_masked_and_recognised_as_a_secret():
    secret = api_tokens.create(auth.VIEWER, created_by="t").secret

    assert redact_text(f"token was {secret} here") == f"token was {REDACTED} here"
    assert "API token" in secret_shapes(f"remember {secret}")


@sqlite_only
def test_migration_downgrade_and_reupgrade(tmp_path):
    """0021 creates ``api_tokens``; downgrading to 0020 drops it, upgrading recreates it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrate(engine)
    cfg = alembic_config()
    with engine.connect() as conn, conn.begin():
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0020")
    with engine.connect() as conn:
        assert "api_tokens" not in inspect(conn).get_table_names()
    migrate(engine)
    with engine.connect() as conn:
        assert "api_tokens" in inspect(conn).get_table_names()
    engine.dispose()


# ---------------------------------------------------------------- /api/tokens


class Session:
    """A logged-in browser session against a live server (cookie + CSRF token)."""

    def __init__(self, base: str, user: str | None) -> None:
        self.base = base
        self.cookie = ""
        self.csrf = ""
        if user:
            status, body, headers = self.call("POST", "/api/login", {"user": user, "password": PASSWORD})
            assert status == 200
            self.cookie = headers["Set-Cookie"].split(";")[0]
            self.csrf = body["csrf"]

    def call(self, method: str, path: str, body: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers |= {"Cookie": self.cookie, auth.CSRF_HEADER: self.csrf}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), dict(e.headers)


@pytest.fixture
def as_user(live_server):
    base = live_server()
    return lambda user=None: Session(base, user)


def test_a_viewer_manages_their_own_tokens(as_user):
    viewer = as_user(auth.VIEWER)
    status, created, headers = viewer.call("POST", auth.TOKENS_PATH, {"name": "laptop", "expires_days": 30})

    assert status == 201
    assert headers.get("Cache-Control") == "no-store"
    assert api_tokens.authenticate(created["secret"]) == auth.Principal(auth.VIEWER, auth.VIEWER)
    listed = viewer.call("GET", auth.TOKENS_PATH)[1]["tokens"]
    assert [t["id"] for t in listed] == [created["token"]["id"]] and "secret" not in listed[0]
    status, revoked, _ = viewer.call("DELETE", f"{auth.TOKENS_PATH}/{created['token']['id']}")
    assert status == 200 and revoked["token"]["status"] == "revoked"
    assert api_tokens.authenticate(created["secret"]) is None


def test_whole_number_floats_count_as_days(as_user):
    status, created, _ = as_user(auth.VIEWER).call("POST", auth.TOKENS_PATH, {"expires_days": 2.0})
    assert status == 201 and created["token"]["expires_at"]


def test_a_bad_request_is_400(as_user):
    status, body, _ = as_user(auth.VIEWER).call("POST", auth.TOKENS_PATH, {"expires_days": 0})
    assert status == 400 and body["error"]


def test_a_user_cannot_touch_another_user_s_tokens(as_user):
    other = api_tokens.create(auth.ADMIN, created_by="t").token
    operator = as_user(auth.OPERATOR)

    assert operator.call("POST", auth.TOKENS_PATH, {"user": auth.ADMIN})[0] == 403
    assert operator.call("GET", f"{auth.TOKENS_PATH}?user={auth.ADMIN}")[0] == 403
    assert operator.call("GET", f"{auth.TOKENS_PATH}?all=1")[0] == 403
    assert operator.call("DELETE", f"{auth.TOKENS_PATH}/{other.id}")[0] == 403
    assert api_tokens.get(other.id).revoked_at is None


def test_an_admin_manages_every_user_s_tokens(as_user):
    admin = as_user(auth.ADMIN)
    status, created, _ = admin.call("POST", auth.TOKENS_PATH, {"user": auth.VIEWER})
    mine = api_tokens.create(auth.ADMIN, created_by="t").token

    assert status == 201 and created["token"]["user"] == auth.VIEWER and created["token"]["created_by"] == auth.ADMIN
    listed = admin.call("GET", f"{auth.TOKENS_PATH}?user={auth.VIEWER}")[1]["tokens"]
    assert [t["id"] for t in listed] == [created["token"]["id"]]
    assert {t["id"] for t in admin.call("GET", f"{auth.TOKENS_PATH}?all=1")[1]["tokens"]} == {
        created["token"]["id"],
        mine.id,
    }
    status, revoked, _ = admin.call("DELETE", f"{auth.TOKENS_PATH}/{created['token']['id']}")
    assert status == 200 and revoked["token"]["revoked_by"] == auth.ADMIN


def test_an_unknown_token_is_404(as_user):
    assert as_user(auth.ADMIN).call("DELETE", f"{auth.TOKENS_PATH}/tok_nope")[0] == 404


def test_a_token_that_vanishes_between_get_and_revoke_is_404(as_user, monkeypatch):
    viewer = as_user(auth.VIEWER)
    created = api_tokens.create(auth.VIEWER, created_by="t").token

    def vanish(token_id, *, revoked_by):
        raise api_tokens.TokenError(t("tokens.unknown_token", id=token_id))

    monkeypatch.setattr(api_tokens, "revoke", vanish)
    assert viewer.call("DELETE", f"{auth.TOKENS_PATH}/{created.id}")[0] == 404


def test_tokens_need_a_logged_in_user(as_user, monkeypatch):
    assert as_user().call("GET", auth.TOKENS_PATH)[0] == 401
    monkeypatch.setenv("FABRIKANT_AUTH", "none")  # the gate lets GET through; there is still nobody to own a token
    assert as_user().call("GET", auth.TOKENS_PATH)[0] == 401
    assert as_user().call("POST", auth.TOKENS_PATH, {})[0] == 401
    assert as_user().call("DELETE", f"{auth.TOKENS_PATH}/tok_x")[0] == 401


def _oidc_session(base: str, name: str, role: str) -> Session:
    """A caller logged in through OIDC as ``name`` (no password login; the role is the IdP's)."""
    session = Session(base, None)
    sid, who = auth.create_session(name, role)
    assert who.csrf
    session.cookie, session.csrf = f"{auth.COOKIE_NAME}={sid}", who.csrf
    return session


@pytest.mark.parametrize("role", [auth.VIEWER, auth.OPERATOR])
def test_an_oidc_session_cannot_use_the_local_account_of_its_name(live_server, monkeypatch, role):
    monkeypatch.setenv("FABRIKANT_AUTH", "oidc")
    theirs = api_tokens.create(auth.ADMIN, created_by="t").token
    intruder = _oidc_session(live_server(), auth.ADMIN, role)  # the IdP name equals the local admin's

    assert intruder.call("POST", auth.TOKENS_PATH, {})[0] == 403
    assert intruder.call("GET", auth.TOKENS_PATH)[0] == 403
    assert intruder.call("DELETE", f"{auth.TOKENS_PATH}/{theirs.id}")[0] == 403
    assert [t.id for t in api_tokens.list_tokens()] == [theirs.id]
    assert api_tokens.get(theirs.id).revoked_at is None


def test_an_oidc_admin_manages_tokens(live_server, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "oidc")
    admin = _oidc_session(live_server(), "sso-admin", auth.ADMIN)

    status, created, _ = admin.call("POST", auth.TOKENS_PATH, {"user": auth.VIEWER})

    assert status == 201 and created["token"]["created_by"] == "sso-admin"


# ---------------------------------------------------------------- fabrikant token


def test_cli_create_list_revoke(capsys):
    cli.main(["token", "create", auth.VIEWER, "--name", "ci", "--expires-days", "7"])
    out, err = capsys.readouterr()
    secret = out.strip().splitlines()[-1]
    assert api_tokens.authenticate(secret) is not None
    assert "Hash" in err
    token = api_tokens.list_tokens(auth.VIEWER)[0]
    assert token.created_by.startswith("cli:") and token.name == "ci"

    cli.main(["token", "list"])
    listed = capsys.readouterr().out
    assert token.id in listed and "active" in listed and secret not in listed

    cli.main(["token", "revoke", token.id])
    assert token.id in capsys.readouterr().out
    assert api_tokens.authenticate(secret) is None
    cli.main(["token", "list", auth.ADMIN])
    assert capsys.readouterr().out.strip() == "(keine Tokens)"


@pytest.mark.parametrize("argv", [["token", "create", "ghost"], ["token", "revoke", "tok_nope"]])
def test_cli_errors_exit_1(argv, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 1
    assert capsys.readouterr().out
