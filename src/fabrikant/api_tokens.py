"""Per-user API tokens: the bearer credential of the hosted MCP profile (ADR 0064, "Hosted profile").

ADR 0030 deferred per-user tokens; this module adds them for one use, the hosted MCP endpoint
(:mod:`fabrikant.mcp_hosted`). A token belongs to one user of the local user store and acts with that user's role,
read from the store on every call: a role change or a deleted user takes effect on the next call, as for a session.
A token also belongs to the password the account had when it was created: after a password change, or when the name is
removed and added again, it is ``outdated`` and refused (the row keeps a hash of the salted password hash).

- **Secret:** :data:`PREFIX` + 256 random bits (``secrets.token_urlsafe``). It is shown once, at creation, and never
  stored: the store keeps its SHA-256 (a high-entropy secret needs no slow KDF) and looks it up by that hash.
  The prefix lets redaction (:mod:`fabrikant.secrets`) and secret scanners recognise a leaked token.
- **Expiry** is optional (whole days); **revocation** is a timestamp, so revoked and expired tokens stay listed.
  Every call checks both, so revoking cuts off a client on its next call — also one of another server process,
  since the table is in the shared store.
- **Ownership:** a user lists and revokes their own tokens; an admin those of every user (the HTTP API enforces
  this, the CLI is a local admin).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import insert, select, update

from . import auth, config
from .i18n import t
from .runschema import api_tokens as _table

#: Prefix of every secret (recognisable in logs and by secret scanners; masked by :mod:`fabrikant.secrets`).
PREFIX = "fbk_"
SECRET_BYTES = 32
ID_PREFIX = "tok_"
ID_HEX_CHARS = 16
#: Longest label and longest expiry a token may have.
MAX_NAME_LEN = 100
MAX_EXPIRY_DAYS = 3650
#: ``last_used_at`` is written at most this often per token (not one write per MCP call).
LAST_USED_RESOLUTION_S = 60


class TokenError(ValueError):
    """An invalid token request (unknown user, bad label or expiry, unknown token)."""


@dataclass(frozen=True)
class ApiToken:
    """One stored token (never its secret). Times are aware UTC datetimes; ``None`` = never / not yet / not."""

    id: str
    user: str
    name: str
    created_at: datetime
    created_by: str
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    #: The account's password changed since the token was created, or the account is gone.
    outdated: bool = False

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def usable(self, now: datetime) -> bool:
        """Neither revoked, nor outdated, nor expired."""
        return self.revoked_at is None and not self.outdated and not self.expired(now)

    def status(self, now: datetime) -> str:
        """``active``, ``expired``, ``outdated`` or ``revoked`` (revoked wins, then outdated)."""
        if self.revoked_at is not None:
            return "revoked"
        if self.outdated:
            return "outdated"
        return "expired" if self.expired(now) else "active"

    def to_payload(self, now: datetime | None = None) -> dict[str, str | None]:
        """JSON shape for the API and ``fabrikant token list --json``-style output."""
        now = now or config.utcnow()
        return {
            "id": self.id,
            "user": self.user,
            "name": self.name,
            "status": self.status(now),
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
            "expires_at": _iso(self.expires_at),
            "last_used_at": _iso(self.last_used_at),
            "revoked_at": _iso(self.revoked_at),
            "revoked_by": self.revoked_by,
        }


@dataclass(frozen=True)
class CreatedToken:
    """A new token and its secret (the only time the secret is available)."""

    token: ApiToken
    secret: str


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _stamp(user: auth.UserEntry) -> str:
    """What ties a token to its account: the salted password hash, so a new password or a re-created user differs."""
    return _hash(user["hash"])


def _store():
    from .runstore_sql import store_for_url  # local: load SQLAlchemy only when used

    return store_for_url(config.db_url())


def _from_row(row, users: dict[str, auth.UserEntry]) -> ApiToken:
    user = users.get(row["username"])
    return ApiToken(
        outdated=user is None or _stamp(user) != row["user_stamp"],
        id=row["id"],
        user=row["username"],
        name=row["name"],
        created_at=datetime.fromisoformat(row["created_at"]),
        created_by=row["created_by"],
        expires_at=_parse(row["expires_at"]),
        last_used_at=_parse(row["last_used_at"]),
        revoked_at=_parse(row["revoked_at"]),
        revoked_by=row["revoked_by"],
    )


def _require_user(user: str) -> auth.UserEntry:
    entry = auth.load_users().get(user)
    if entry is None:
        raise TokenError(t("tokens.unknown_user", user=user))
    return entry


def create(user: str, *, name: str = "", expires_days: int | None = None, created_by: str) -> CreatedToken:
    """A new token for ``user`` (a user of the local store). ``expires_days``: whole days from now, ``None`` =
    no expiry. Raises :class:`TokenError` for an unknown user, a label over :data:`MAX_NAME_LEN` or an expiry
    outside 1..:data:`MAX_EXPIRY_DAYS`."""
    name = name.strip()
    if len(name) > MAX_NAME_LEN:
        raise TokenError(t("tokens.name_too_long", limit=MAX_NAME_LEN))
    if expires_days is not None and not (
        isinstance(expires_days, int) and not isinstance(expires_days, bool) and 1 <= expires_days <= MAX_EXPIRY_DAYS
    ):
        raise TokenError(t("tokens.bad_expiry", limit=MAX_EXPIRY_DAYS))
    entry = _require_user(user)
    now = config.utcnow()
    token = ApiToken(
        id=ID_PREFIX + uuid.uuid4().hex[:ID_HEX_CHARS],
        user=user,
        name=name,
        created_at=now,
        created_by=created_by,
        expires_at=now + timedelta(days=expires_days) if expires_days else None,
    )
    secret = PREFIX + secrets.token_urlsafe(SECRET_BYTES)
    with _store().write_tx() as conn:
        conn.execute(
            insert(_table).values(
                id=token.id,
                username=user,
                name=name,
                token_hash=_hash(secret),
                user_stamp=_stamp(entry),
                created_at=now.isoformat(),
                created_by=created_by,
                expires_at=_iso(token.expires_at),
            )
        )
    return CreatedToken(token, secret)


def list_tokens(user: str | None = None) -> list[ApiToken]:
    """The tokens of ``user`` (``None``: of every user), newest first, revoked and expired ones included."""
    query = select(_table).order_by(_table.c.created_at.desc(), _table.c.id)
    if user is not None:
        query = query.where(_table.c.username == user)
    users = auth.load_users()
    with _store().read_tx() as conn:
        return [_from_row(row, users) for row in conn.execute(query).mappings()]


def get(token_id: str) -> ApiToken | None:
    """One token by id (``None`` if unknown)."""
    with _store().read_tx() as conn:
        row = conn.execute(select(_table).where(_table.c.id == token_id)).mappings().first()
    return _from_row(row, auth.load_users()) if row else None


def revoke(token_id: str, *, revoked_by: str) -> ApiToken:
    """Revoke a token (idempotent: an already revoked one keeps its first revocation). Unknown id →
    :class:`TokenError`. Returns the token as stored afterwards."""
    now = config.utcnow().isoformat()
    with _store().write_tx() as conn:
        conn.execute(
            update(_table)
            .where(_table.c.id == token_id, _table.c.revoked_at.is_(None))
            .values(revoked_at=now, revoked_by=revoked_by)
        )
        row = conn.execute(select(_table).where(_table.c.id == token_id)).mappings().first()
    if row is None:
        raise TokenError(t("tokens.unknown_token", id=token_id))
    return _from_row(row, auth.load_users())


def authenticate(secret: str) -> auth.Principal | None:
    """The principal a bearer ``secret`` stands for: its user with the role the user store gives them now.

    ``None`` for anything that is not a usable token: no or a malformed secret, an unknown, revoked or expired
    token, a user who no longer exists, or one whose password changed since. Records the use (at most every :data:`LAST_USED_RESOLUTION_S`)."""
    if not secret.startswith(PREFIX):
        return None
    # Lookup is by the SHA-256 of the presented secret: a stored hash is not itself a credential, and the
    # 256-bit secret cannot be guessed from a timing difference, so no constant-time comparison is needed.
    with _store().read_tx() as conn:
        row = conn.execute(select(_table).where(_table.c.token_hash == _hash(secret))).mappings().first()
    if row is None:
        return None
    users = auth.load_users()
    token = _from_row(row, users)
    now = config.utcnow()
    user = users.get(token.user)
    if user is None or not token.usable(now):
        return None
    if token.last_used_at is None or (now - token.last_used_at).total_seconds() >= LAST_USED_RESOLUTION_S:
        with _store().write_tx() as conn:
            conn.execute(update(_table).where(_table.c.id == token.id).values(last_used_at=now.isoformat()))
    return auth.Principal(token.user, user.get("role", auth.VIEWER))
