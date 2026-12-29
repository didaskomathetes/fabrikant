"""Named connections (ADR 0052): LLM providers and agent backends, managed in the UI.

A :class:`Connection` bundles driver, endpoint, model and access under one name. It lives in
the ``connections`` table of the SQL store (secret Fernet-encrypted, key from
``FABRIKANT_SECRET_KEY`` or ``state/secret.key``). Env configuration (``FABRIKANT_LLM_*``,
``FABRIKANT_AGENT_*``) stays valid and appears as a read-only connection; on name clashes
the UI connection wins. Resolution happens before dispatch: :func:`apply_to_step` writes the
connection values into an agent step so the backends stay unchanged.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Connection as DbConnection
from sqlalchemy import RowMapping, delete, insert, select, update

from . import config, secrets
from .agentenv import CLAUDE_API_KEY_PREFIX
from .i18n import t as _t
from .runschema import connections as connections_table
from .tokens import MILLION, TokenCounts

log = logging.getLogger("fabrikant.connections")

KEY_ENV = "FABRIKANT_SECRET_KEY"
SECRET_KEY_FILE = "secret.key"  # nosec B105 # key file name, not a secret
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
ENV_AGENT_NAME = "env"
DRIVER_HTTP = "http"  # LLM: OpenAI-compatible endpoint (counterpart to the CLI drivers)
CLAUDE_CODE_DRIVER = "claude_code"
# LLM: opencode's built-in provider (free models; no endpoint). Agent backend (sandboxed `opencode`) and, as the
# `opencode` CLI provider, chat and `llm` steps.
DRIVER_OPENCODE = "opencode"
AGENT_STEP_TYPES = frozenset({"agent", "review", "pr_review"})


class InvalidConnection(ValueError):
    """Invalid or unknown connection."""


class UndecryptableSecret(InvalidConnection):
    """Stored secret cannot be decrypted with the current key."""


class ConnectionKind(StrEnum):
    LLM = "llm"
    AGENT = "agent"


class AuthMode(StrEnum):
    """Explicit authentication mode of a CLI agent connection's secret (ADR 0052 amendment 2026-12-24)."""

    API_KEY = "api_key"
    SUBSCRIPTION = "subscription"


def parse_auth_mode(value: Any) -> AuthMode | None:
    """Payload/step value → :class:`AuthMode`; empty → ``None``, anything else must be a known mode."""
    if isinstance(value, AuthMode):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return AuthMode(text)
    except ValueError:
        raise InvalidConnection(_t("connections.auth_mode_invalid")) from None


def claude_connection_subject(name: str) -> str:
    """Localized message subject naming a connection, e.g. ``Connection 'cc'``."""
    return _t("connections.claude_code_subject_connection", name=name)


def claude_step_subject(name: str) -> str:
    """Localized message subject naming a step, e.g. ``Step 'build'``."""
    return _t("connections.claude_code_subject_step", name=name)


def _stored_auth_mode(value: Any) -> AuthMode | None:
    """The mode of a stored row; a malformed one counts as unset, so it breaks neither listings nor an update."""
    try:
        return parse_auth_mode(value)
    except InvalidConnection:
        return None


def validate_claude_auth(secret: str, auth_mode: Any, *, subject: str, required: bool = True) -> AuthMode | None:
    """Check a claude_code secret against its explicit authentication mode.

    A secret requires a mode; ``api_key`` needs the Anthropic API-key prefix and ``subscription``
    must not carry it. Every error starts with ``subject`` (the connection or the step owning the
    password) and names the ``auth_mode`` setting, never the secret or a submitted mode value.

    ``required=False``: a secret without a mode gives ``None`` and a logged warning. The caller must then not use
    the secret: a step password falls back to the connection's secret if that has a mode; otherwise the step runs on
    the server's Claude login, as before the mode existed (an error from 0.6.0)."""
    try:
        mode = parse_auth_mode(auth_mode)
    except InvalidConnection:
        raise InvalidConnection(_t("connections.claude_code_auth_mode_invalid", subject=subject)) from None
    if not secret.strip():
        return mode
    if mode is None:
        if not required:
            log.warning(
                _t("connections.claude_code_secret_unused", subject=subject, release=config.NEXT_DEFAULTS_RELEASE)
            )
            return None
        raise InvalidConnection(_t("connections.claude_code_auth_mode_required", subject=subject))
    if mode is AuthMode.API_KEY and not secret.startswith(CLAUDE_API_KEY_PREFIX):
        raise InvalidConnection(
            _t("connections.claude_code_api_key_prefix", subject=subject, prefix=CLAUDE_API_KEY_PREFIX)
        )
    if mode is AuthMode.SUBSCRIPTION and secret.startswith(CLAUDE_API_KEY_PREFIX):
        raise InvalidConnection(
            _t("connections.claude_code_subscription_prefix", subject=subject, prefix=CLAUDE_API_KEY_PREFIX)
        )
    return mode


class Source(StrEnum):
    DB = "db"
    ENV = "env"


def valid_model_id(model_id: str) -> bool:
    """A model id is usable when it is non-empty and printable (no newline or other control
    character) — it is sent to the provider and shown/persisted as one line (``active_llm`` in the store)."""
    return bool(model_id) and model_id.isprintable()


@dataclass(frozen=True)
class ModelSpec:
    """One model of a multi-model connection (ADR 0052 amendment 2026-12-09).

    ``id`` is the model id sent to the provider. ``pricing`` carries the optional per-model pricing
    fields, kept as an open mapping and round-tripped unchanged. The price keys
    (:data:`PRICE_KEYS`: ``input``, ``output`` and optional ``cache_read``/``cache_write``, USD per
    1M tokens, the shape of opencode's model ``cost``) feed :meth:`list_price` (issue #289); other
    fields are stored only.
    """

    id: str
    # Excluded from the hash: a dict is unhashable, ``id`` alone identifies the entry.
    pricing: dict[str, Any] = field(default_factory=dict, hash=False)

    def to_payload(self) -> dict[str, Any]:
        """API/DB form: ``id`` plus the pricing fields (the inverse of :meth:`from_payload`)."""
        return {"id": self.id, **self.pricing}

    def list_price(self, tokens: TokenCounts) -> float | None:
        """API list-price equivalent (USD) of ``tokens`` from the price keys, or None when the entry
        carries no usable ``input`` and ``output`` price (cost unknown, never a fake ``0``).

        ``tokens.input`` includes the cache tokens (:mod:`fabrikant.tokens`): fresh input
        (:attr:`TokenCounts.billable_fresh`) is billed at ``input``, cache reads/writes at
        ``cache_read``/``cache_write`` (missing → ``input``)."""
        prices = {k: _price(self.pricing.get(k)) for k in PRICE_KEYS}
        p_in, p_out = prices["input"], prices["output"]
        if p_in is None or p_out is None:
            return None
        p_read = p_in if prices["cache_read"] is None else prices["cache_read"]
        p_write = p_in if prices["cache_write"] is None else prices["cache_write"]
        total = (
            tokens.billable_fresh * p_in
            + tokens.cache_read * p_read
            + tokens.cache_write * p_write
            + tokens.output * p_out
        )
        return total / MILLION

    @classmethod
    def from_payload(cls, data: Any) -> ModelSpec:
        """One ``models`` list entry → :class:`ModelSpec`; requires a non-empty ``id``.

        Raises:
            InvalidConnection: the entry is not an object, has no ``id`` or an id with control characters.
        """
        if not isinstance(data, Mapping):
            raise InvalidConnection(_t("connections.model_entry_must_be_an_object"))
        model_id = str(data.get("id") or "").strip()
        if not model_id:
            raise InvalidConnection(_t("connections.model_entry_needs_id"))
        if not valid_model_id(model_id):
            raise InvalidConnection(_t("connections.model_entry_id_invalid", v1=model_id))
        return cls(id=model_id, pricing={k: v for k, v in data.items() if k != "id"})


#: Price keys of a :class:`ModelSpec` entry (USD per 1M tokens, opencode's model ``cost`` shape).
PRICE_KEYS: tuple[str, ...] = ("input", "output", "cache_read", "cache_write")


def _price(value: Any) -> float | None:
    """A price field → non-negative finite float; anything else (absent, bool, text, NaN, inf) → None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _check_prices(spec: ModelSpec) -> None:
    """Strict check of the price keys on the API path (a stored row is read leniently).

    Raises:
        InvalidConnection: a present price key is not a non-negative number."""
    for key in PRICE_KEYS:
        if key in spec.pricing and _price(spec.pricing[key]) is None:
            raise InvalidConnection(_t("connections.model_price_invalid", v1=spec.id, v2=key))


def parse_models(data: Mapping[str, Any]) -> tuple[ModelSpec, ...]:
    """The ``models`` payload field → tuple of :class:`ModelSpec` (absent/empty → empty tuple).

    A present-but-malformed field (not a list, or an entry without ``id``) raises
    :class:`InvalidConnection` so the API answers 400 instead of storing garbage."""
    raw = data.get("models")
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise InvalidConnection(_t("connections.models_must_be_a_list"))
    specs = tuple(ModelSpec.from_payload(entry) for entry in raw)
    for spec in specs:
        _check_prices(spec)
    return specs


def _load_models(raw: Any) -> tuple[ModelSpec, ...]:
    """DB column → tuple of :class:`ModelSpec`; unreadable/empty → empty tuple (a bad row must not
    break the listing). Lenient on read: entries without a usable ``id`` are skipped."""
    if not raw:
        return ()
    try:
        items = raw if isinstance(raw, list) else json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(items, list):
        return ()
    out = []
    for entry in items:
        with contextlib.suppress(InvalidConnection):
            out.append(ModelSpec.from_payload(entry))
    return tuple(out)


def _dump_models(models: tuple[ModelSpec, ...]) -> str:
    """Tuple of :class:`ModelSpec` → the JSON text stored in the ``models`` column."""
    return json.dumps([m.to_payload() for m in models])


@dataclass(frozen=True)
class Connection:
    """A named connection. ``driver``: agent → backend name; LLM → ``http`` or CLI name."""

    name: str
    kind: ConnectionKind
    driver: str = ""
    endpoint: str = ""
    model: str = ""
    models: tuple[ModelSpec, ...] = ()  # ADR 0052 amendment: the models this connection serves
    username: str = ""
    secret: str = field(default="", repr=False)
    auth_mode: AuthMode | None = None
    is_default: bool = False
    source: Source = Source.DB
    secret_unreadable: bool = False  # stored but not decryptable (key changed/lost)

    def __post_init__(self) -> None:
        # Accept the enum or its string value at the boundary; invalid values are reported by validate().
        if isinstance(self.auth_mode, str):
            text = self.auth_mode.strip()
            if not text:
                object.__setattr__(self, "auth_mode", None)
            else:
                with contextlib.suppress(ValueError):
                    object.__setattr__(self, "auth_mode", AuthMode(text))

    def validate(self, *, secret: str | None = None, require_auth_mode: bool = True) -> None:
        """Check required fields per kind/driver and the secret's fit to ``auth_mode``; raises
        :class:`InvalidConnection`. ``secret`` overrides ``self.secret`` (e.g. a stored secret kept on update).
        ``require_auth_mode``: see ``required`` of :func:`validate_claude_auth`."""
        if not NAME_RE.match(self.name):
            raise InvalidConnection(_t("connections.name_1_48_characters_from"))
        if self.kind is ConnectionKind.AGENT:
            self._check_agent_driver()
        else:
            self._check_llm_driver()
        if self.auth_mode is not None and not isinstance(self.auth_mode, AuthMode):
            raise InvalidConnection(_t("connections.auth_mode_invalid"))
        if self.kind is ConnectionKind.AGENT and self.driver == CLAUDE_CODE_DRIVER:
            validate_claude_auth(
                self.secret if secret is None else secret,
                self.auth_mode,
                subject=claude_connection_subject(self.name),
                required=require_auth_mode,
            )
        elif self.auth_mode is not None:
            raise InvalidConnection(_t("connections.auth_mode_only_claude_code", name=self.name))

    def _check_agent_driver(self) -> None:
        from .backends.registry import known_backends

        if self.driver not in known_backends():
            raise InvalidConnection(
                _t("connections.backend_unknown_available", v1=self.driver, v2=", ".join(known_backends()))
            )
        if self.driver == "opencode" and not (self.endpoint and self.model):
            raise InvalidConnection(_t("connections.opencode_needs_endpoint_and_model"))

    def _check_llm_driver(self) -> None:
        from . import llm_cli

        if self.driver == DRIVER_OPENCODE:  # also a CLI (llm_cli.CLIS), with its own message
            if not self.model:
                raise InvalidConnection(_t("connections.opencode_builtin_needs_model"))
        elif self.driver in llm_cli.CLIS:
            if not self.model:
                raise InvalidConnection(_t("connections.model_missing"))
        elif self.driver == DRIVER_HTTP:
            if not (self.endpoint and self.model):
                raise InvalidConnection(_t("connections.http_providers_need_endpoint_and"))
        else:
            raise InvalidConnection(
                _t("connections.llm_driver_unknown_http", v1=self.driver, v2=", ".join(llm_cli.CLIS))
            )

    def model_spec(self, model_id: str = "") -> ModelSpec | None:
        """The ``models`` entry of ``model_id`` (empty → the default model), or None when the list does not
        carry it (a model outside the list passes through unpriced)."""
        wanted = (model_id or self.model).strip()
        return next((m for m in self.models if m.id == wanted), None)

    def public(self) -> dict[str, Any]:
        """API form without secret (``secret_set`` only shows WHETHER one is set)."""
        return {
            "name": self.name,
            "kind": self.kind.value,
            "driver": self.driver,
            "endpoint": self.endpoint,
            "model": self.model,
            "models": [m.to_payload() for m in self.models],
            "username": self.username,
            "secret_set": bool(self.secret) or self.secret_unreadable,
            "secret_unreadable": self.secret_unreadable,
            "auth_mode": self.auth_mode.value if isinstance(self.auth_mode, AuthMode) else "",
            "is_default": self.is_default,
            "source": self.source.value,
        }

    def as_llm_provider(self) -> dict[str, Any]:
        """Provider dict in the format of :mod:`fabrikant.llm` (``cli`` or ``url``); ``models`` lists
        the models this connection serves (empty for single-model connections and env providers)."""
        base: dict[str, Any] = {"models": [m.to_payload() for m in self.models]}
        if self.driver == DRIVER_HTTP:
            return base | {"name": self.name, "url": self.endpoint, "model": self.model, "key": self.secret}
        return base | {"name": self.name, "url": "", "cli": self.driver, "model": self.model, "key": ""}

    @classmethod
    def from_payload(cls, name: str, kind: str, data: Mapping[str, Any]) -> Connection:
        """API payload → connection (without secret semantics; see :func:`save_connection`)."""
        try:
            parsed_kind = ConnectionKind(kind)
        except ValueError:
            raise InvalidConnection(_t("connections.kind_must_be_llm_or", kind=kind)) from None

        def text(key: str) -> str:
            return str(data.get(key) or "").strip()

        return cls(
            name=name,
            kind=parsed_kind,
            driver=text("driver"),
            endpoint=text("endpoint"),
            model=text("model"),
            models=parse_models(data),
            username=text("username"),
            secret=str(data.get("secret") or "").strip(),
            auth_mode=parse_auth_mode(data.get("auth_mode")),
            is_default=bool(data.get("is_default")),
        )


# ---------------------------------------------------------------- encryption
_fernet_guard = threading.Lock()


def _key_file() -> Path:
    return config.STATE_DIR / SECRET_KEY_FILE


def _create_key_file(path: Path) -> None:
    """Create the key file atomically: first write completely to a temp file (0600), then publish via
    ``os.link``. This way no parallel process sees an empty file, and a
    simultaneous winner (``FileExistsError``) is not an error."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
        with contextlib.suppress(FileExistsError):  # another process was faster — its key applies
            os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _load_key() -> bytes:
    """Fernet key: ``FABRIKANT_SECRET_KEY``, otherwise key file (created with 0600 on first need)."""
    env = os.environ.get(KEY_ENV, "").strip()
    if env:
        return env.encode()
    path = _key_file()
    with _fernet_guard:
        if not path.exists():
            _create_key_file(path)
        return path.read_bytes().strip()


def encrypt(plain: str) -> str:
    """Plaintext → Fernet token ('' stays '')."""
    return Fernet(_load_key()).encrypt(plain.encode()).decode() if plain else ""


def decrypt(token: str) -> str:
    """Fernet token → plaintext. Not decryptable (key changed) → :class:`UndecryptableSecret`."""
    if not token:
        return ""
    try:
        return Fernet(_load_key()).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError) as e:
        raise UndecryptableSecret(
            _t("connections.secret_cannot_be_decrypted_wrong", v1=KEY_ENV, v2=SECRET_KEY_FILE)
        ) from e


# ---------------------------------------------------------------- Persistence
def _store():
    from .runstore_sql import store_for_url  # local: load SQLAlchemy only when used

    return store_for_url(config.db_url())


_secret_cache: list[str] | None = None
_secret_cache_at = 0.0  # monotonic; time of the last successful load
_secret_cache_failed_at: float | None = None  # monotonic; set when loading last failed
SECRET_CACHE_TTL_S = 30.0  # other fabrikant processes on the same DB see changes at the latest then
SECRET_RETRY_S = 30.0  # after an error, do not query the DB again for this long (masking runs per log line)


def _invalidate() -> None:
    global _secret_cache, _secret_cache_failed_at
    _secret_cache = None
    _secret_cache_failed_at = None


def _from_row(row: RowMapping, *, with_secret: bool = True) -> Connection:
    """DB row → connection. An undecryptable secret does not abort listings but is
    marked as ``secret_unreadable`` (``apply_to_step`` then rejects it with a clear message).
    ``with_secret=False`` does not decrypt at all (secret empty) — for display only."""
    secret, unreadable = "", False
    try:
        secret = decrypt(row["secret"]) if with_secret else ""
    except UndecryptableSecret:
        unreadable = True
        log.warning(_t("connections.connection_s_secret_cannot_be"), row["name"], KEY_ENV, SECRET_KEY_FILE)
    return Connection(
        name=row["name"],
        kind=ConnectionKind(row["kind"]),
        driver=row["driver"],
        endpoint=row["endpoint"],
        model=row["model"],
        models=_load_models(row["models"]),
        username=row["username"],
        secret=secret,
        auth_mode=_stored_auth_mode(row.get("auth_mode", "")),
        is_default=bool(row["is_default"]),
        secret_unreadable=unreadable,
    )


def db_connections(kind: ConnectionKind | None = None, *, with_secret: bool = True) -> list[Connection]:
    """UI-managed connections (secret decrypted unless ``with_secret=False``), sorted by name."""
    q = select(connections_table).order_by(connections_table.c.name)
    if kind is not None:
        q = q.where(connections_table.c.kind == kind.value)
    with _store().read_tx() as conn:
        return [_from_row(r, with_secret=with_secret) for r in conn.execute(q).mappings()]


def env_connections() -> list[Connection]:
    """Read-only connections from the env configuration (agent ``env`` + LLM providers)."""
    from . import llm

    out = [
        Connection(
            name=p["name"],
            kind=ConnectionKind.LLM,
            driver=p.get("cli") or DRIVER_HTTP,
            endpoint=p.get("url", ""),
            model=p["model"],
            secret=p.get("key", ""),
            source=Source.ENV,
        )
        for p in llm.env_providers()
    ]
    backend = os.environ.get("FABRIKANT_AGENT_BACKEND", "").strip()
    if backend:
        # FABRIKANT_AGENT_PASSWORD is the opencode server's basic-auth password; for another driver
        # the implicit env connection has no secret (a `claude_code` step keeps the server auth).
        secret = os.environ.get("FABRIKANT_AGENT_PASSWORD", "").strip() if backend == DRIVER_OPENCODE else ""
        out.append(
            Connection(
                name=ENV_AGENT_NAME,
                kind=ConnectionKind.AGENT,
                driver=backend,
                endpoint=os.environ.get("FABRIKANT_AGENT_ENDPOINT", "").strip(),
                model=os.environ.get("FABRIKANT_AGENT_MODEL", "").strip(),
                username=os.environ.get("FABRIKANT_AGENT_USERNAME", "").strip(),
                secret=secret,
                source=Source.ENV,
            )
        )
    return out


def list_connections(kind: ConnectionKind | None = None, *, with_secret: bool = True) -> list[Connection]:
    """All connections: env first, UI connections replace env entries of the same name.

    ``with_secret=False`` never exposes a secret, including those read from the environment."""
    merged: dict[tuple[ConnectionKind, str], Connection] = {}
    for c in env_connections() + db_connections(with_secret=with_secret):
        if not with_secret and c.secret:
            c = replace(c, secret="")  # nosec B106 # empty value clears the secret, not a credential
        if kind is None or c.kind is kind:
            merged[(c.kind, c.name)] = c
    return list(merged.values())


def get_connection(name: str, kind: ConnectionKind, *, with_secret: bool = True) -> Connection | None:
    return next((c for c in list_connections(kind, with_secret=with_secret) if c.name == name), None)


def default_connection(kind: ConnectionKind, *, with_secret: bool = True) -> Connection | None:
    """UI connection of the kind marked as default (``None`` → env/legacy configuration applies)."""
    return next((c for c in db_connections(kind, with_secret=with_secret) if c.is_default), None)


def _env_connection(name: str | None, kind: ConnectionKind, *, with_secret: bool = True) -> Connection | None:
    """Env connection by name, or the first of the kind for the default lookup (``name=None``).

    ``with_secret=False`` strips the env secret, so the display-only contract of
    :func:`apply_to_step` holds on the fallback path too."""
    conn = next((c for c in env_connections() if c.kind is kind and (name is None or c.name == name)), None)
    return replace(conn, secret="") if conn is not None and not with_secret else conn  # nosec B106 # empty value clears the secret, not a credential


def resolve_connection(name: str | None, kind: ConnectionKind, *, with_secret: bool = True) -> Connection | None:
    """Lookup for dispatch; an unreadable state DB falls back to env connections.

    A Kubernetes worker pod has no server state DB (or an empty one), so a UI connection is
    unknown there. A raw database error would hide the env connection that still works, so the
    lookup falls back to :func:`env_connections`. With a healthy DB, UI connections keep their
    precedence over env entries of the same name. ``name=None`` selects the default connection
    and falls back to the env default when no UI connection is marked as default."""
    try:
        if name is None:
            return default_connection(kind, with_secret=with_secret) or _env_connection(
                None, kind, with_secret=with_secret
            )
        return get_connection(name, kind, with_secret=with_secret)
    except Exception:
        log.warning(_t("connections.state_db_unreadable"), exc_info=True)
        return _env_connection(name, kind, with_secret=with_secret)


def save_connection(
    conn: Connection, *, keep_secret: bool = False, keep_models: bool = False, keep_auth_mode: bool = False
) -> Connection:
    """Create/replace a connection (after validation). ``keep_secret``: keep the existing secret.
    ``keep_models``: keep the existing model list (a payload without ``models`` must not wipe it).
    ``keep_auth_mode``: keep the existing mode of the same driver (a payload without ``auth_mode``, from a client that
    does not know it). Without a stored mode the secret is saved but not used until one is set.

    One default per kind: ``is_default`` clears the mark on the others. An update keeping a stored
    claude_code secret validates that kept secret against the submitted ``auth_mode`` too. Changing
    the driver cannot keep a stored secret; enter a new one or clear it."""
    t = connections_table
    with _store().write_tx() as db:
        existing = (
            db.execute(select(t.c.kind, t.c.driver, t.c.secret, t.c.models, t.c.auth_mode).where(t.c.name == conn.name))
            .mappings()
            .first()
        )
        if keep_auth_mode and existing and existing["driver"] == conn.driver:
            conn = replace(conn, auth_mode=_stored_auth_mode(existing["auth_mode"]))
        _write_connection(db, conn, existing, keep_secret, keep_models, require_auth_mode=not keep_auth_mode)
    _invalidate()
    secrets.refresh_source_snapshot()  # process logs mask the new/rotated secret immediately
    saved = next(c for c in db_connections(conn.kind) if c.name == conn.name)
    return replace(saved)


def _secret_to_check(conn: Connection, kept: RowMapping | None) -> str:
    """The secret ``conn`` is validated with: for claude_code the stored one of the row ``kept``, if it is kept."""
    if kept and conn.kind is ConnectionKind.AGENT and conn.driver == CLAUDE_CODE_DRIVER:
        return decrypt(kept["secret"]) if kept["secret"] else ""
    return conn.secret


def _write_connection(
    db: DbConnection,
    conn: Connection,
    existing: RowMapping | None,
    keep_secret: bool,
    keep_models: bool,
    *,
    require_auth_mode: bool,
) -> None:
    """Validate ``conn`` against the stored row and insert or update it."""
    t = connections_table
    values = {
        "kind": conn.kind.value,
        "driver": conn.driver,
        "endpoint": conn.endpoint,
        "model": conn.model,
        "models": _dump_models(conn.models),
        "username": conn.username,
        "auth_mode": conn.auth_mode.value if isinstance(conn.auth_mode, AuthMode) else "",
        "is_default": conn.is_default,
        "updated_at": config.utcnow().isoformat(),
    }
    if existing and existing["kind"] != conn.kind.value:
        raise InvalidConnection(_t("connections.already_exists_as_a_connection", v1=conn.name, v2=existing["kind"]))
    if keep_secret and existing and existing["secret"] and existing["driver"] != conn.driver:
        raise InvalidConnection(_t("connections.driver_change_keep_secret", name=conn.name))
    kept = existing if keep_secret else None
    conn.validate(secret=_secret_to_check(conn, kept), require_auth_mode=require_auth_mode)
    values["secret"] = existing["secret"] if (keep_secret and existing) else encrypt(conn.secret)
    if keep_models and existing:
        values["models"] = existing["models"]  # pass the stored JSON text through unchanged
    if conn.is_default:
        db.execute(update(t).where(t.c.kind == conn.kind.value).values(is_default=False))
    if existing:
        db.execute(update(t).where(t.c.name == conn.name).values(**values))
    else:
        db.execute(insert(t).values(name=conn.name, **values))


def delete_connection(name: str) -> bool:
    """Delete a UI connection; ``False`` = did not exist (env connections cannot be deleted)."""
    with _store().write_tx() as db:
        deleted = db.execute(delete(connections_table).where(connections_table.c.name == name)).rowcount
    _invalidate()
    if deleted:
        secrets.refresh_source_snapshot()  # stop masking a deleted connection's secret
    return bool(deleted)


def secret_values() -> list[str]:
    """Decrypted secrets of all UI connections — for log/record masking (cached for :data:`SECRET_CACHE_TTL_S`).

    Errors (DB/key) never abort the caller; they are cached negatively (:data:`SECRET_RETRY_S`)
    and logged once per window, so not every log line queries the DB."""
    global _secret_cache, _secret_cache_at, _secret_cache_failed_at
    now = time.monotonic()
    if _secret_cache is not None and now - _secret_cache_at < SECRET_CACHE_TTL_S:
        return _secret_cache
    if _secret_cache_failed_at is not None and now - _secret_cache_failed_at < SECRET_RETRY_S:
        return []
    try:
        _secret_cache = [c.secret for c in db_connections() if len(c.secret) >= secrets.MIN_SECRET_LEN]
        _secret_cache_at = now
    except Exception:
        _secret_cache_failed_at = now
        log.warning(_t("connections.connection_secrets_could_not_be"), exc_info=True)
        return []
    return _secret_cache


secrets.register_source(secret_values)


def unknown_references(spec: Mapping[str, Any]) -> list[str]:
    """Agent steps of the spec whose ``connection:`` does not exist (for ``fabrikant validate``).

    Host-dependent (DB + env of this host) — therefore a warning, not a spec error. Values with
    placeholders (``{var}``) are only resolved at runtime and not checked."""
    refs = [
        (loop_name, str(step.get("name") or "?"), str(step["connection"]).strip())
        for loop_name, loop in (spec.get("loops") or {}).items()
        for step in (loop.get("steps") or [])
        if isinstance(step, dict) and step.get("type") in AGENT_STEP_TYPES and step.get("connection")
    ]
    refs = [r for r in refs if "{" not in r[2]]
    if not refs:
        return []
    known = {c.name for c in list_connections(ConnectionKind.AGENT, with_secret=False)}
    return [
        _t("connections.agent_connection_unknown", loop=loop, step=step, name=name)
        for loop, step, name in refs
        if name not in known
    ]


def _unused_secret_subjects(step: Mapping[str, Any], conn: Connection | None) -> list[str]:
    """The owners of the claude_code secrets an agent step leaves unused: the step itself, its connection ``conn``.
    A step password without a mode does not hide the connection: the step then falls back to the connection's secret."""
    if (step.get("backend") or (conn.driver if conn else "")) != CLAUDE_CODE_DRIVER:
        return []
    subjects = []
    if str(step.get("password") or "").strip():
        if step.get("auth_mode"):
            return []
        subjects.append(claude_step_subject(str(step.get("name") or step["type"])))
    if conn and conn.driver == CLAUDE_CODE_DRIVER and conn.secret.strip() and conn.auth_mode is None:
        subjects.append(claude_connection_subject(conn.name))
    return subjects


def unused_claude_secrets(spec: Mapping[str, Any]) -> list[str]:
    """claude_code secrets the spec's agent steps do not use because no ``auth_mode`` is set (for ``fabrikant
    validate``): a step's own password, or the secret of its connection. Host-dependent like
    :func:`unknown_references`."""
    steps = [
        step
        for loop in (spec.get("loops") or {}).values()
        for step in (loop.get("steps") or [])
        if isinstance(step, dict) and step.get("type") in AGENT_STEP_TYPES
    ]
    if not steps:
        return []
    known = {c.name: c for c in list_connections(ConnectionKind.AGENT)}
    default = resolve_connection(None, ConnectionKind.AGENT)  # as a run does, incl. the env connection
    subjects: dict[str, None] = {}  # ordered, each connection once
    for step in steps:
        conn = known.get(str(step["connection"]).strip()) if step.get("connection") else default
        subjects.update(dict.fromkeys(_unused_secret_subjects(step, conn)))
    return [
        _t("connections.claude_code_secret_unused", subject=subject, release=config.NEXT_DEFAULTS_RELEASE)
        for subject in subjects
    ]


# ---------------------------------------------------------------- resolution in the step
_STEP_FIELDS = (("backend", "driver"), ("endpoint", "endpoint"), ("model", "model"), ("username", "username"))


#: Step fields that carry a resolved connection; a step that moves to another connection drops them together.
CONNECTION_FIELDS = ("connection", "endpoint", "username", "password", "auth_mode")

#: Run variable with the name of the builder's connection (never its secret), set by the engine only.
BUILDER_CONNECTION_VAR = "last_agent_connection"


def without_connection(step: Mapping[str, Any]) -> dict:
    """``step`` without the fields of the connection it was resolved for."""
    return {k: v for k, v in step.items() if k not in CONNECTION_FIELDS}


def apply_to_step(step: dict, *, with_secret: bool = True) -> dict:
    """Complement an agent step with connection values (step fields win, env stays fallback).

    ``connection: <name>`` in the step selects explicitly (unknown or differing ``backend`` → error);
    without it the default connection applies, provided its backend matches the step.
    ``with_secret=False``: display fields only (no decrypting, no ``password``) — e.g. for the step intent."""
    return resolve_step(step, with_secret=with_secret)[0]


def _step_connection(step: Mapping[str, Any], *, with_secret: bool) -> Connection | None:
    """The connection an agent step runs on: the named one (unknown or another backend → error), else the default one
    if its backend matches the step; None without one."""
    name = str(step.get("connection") or "").strip()
    if name:
        conn = resolve_connection(name, ConnectionKind.AGENT, with_secret=with_secret)
        if conn is None:
            raise InvalidConnection(
                f"{_t('connections.agent_connection_unknown_2', name=name)} — "
                f"{_t('connections.agent_connection_not_visible')}"
            )
        if step.get("backend") and step["backend"] != conn.driver:
            raise InvalidConnection(
                _t("connections.backend_does_not_match_connection", v1=step["backend"], name=name, v3=conn.driver)
            )
        return conn
    conn = resolve_connection(None, ConnectionKind.AGENT, with_secret=with_secret)
    if conn is None or (step.get("backend") and step["backend"] != conn.driver):
        return None
    return conn


def resolve_step(step: dict, *, with_secret: bool = True) -> tuple[dict, str]:
    """:func:`apply_to_step` plus the name of the connection the step runs on.

    The name is ``""`` without a connection, and when the step sets its own endpoint, username or password (for
    claude_code, which ignores the other two, only the password): the connection alone then does not describe
    where and as whom the step runs."""
    if step.get("type") not in AGENT_STEP_TYPES:
        return step, ""
    conn = _step_connection(step, with_secret=with_secret)
    if conn is None:
        return step, ""
    if conn.secret_unreadable:
        raise UndecryptableSecret(_t("connections.connection_secret_cannot_be_decrypted", v1=conn.name))
    out = dict(step)
    for step_key, attr in _STEP_FIELDS:
        value = getattr(conn, attr)
        if value and not out.get(step_key):
            out[step_key] = value
    own_password = _apply_login(out, step, conn, check=with_secret)
    own_target = own_password or (
        out.get("backend") != CLAUDE_CODE_DRIVER
        and any(str(step.get(field) or "").strip() for field in ("endpoint", "username"))
    )
    return out, "" if own_target else conn.name


def _own_password(step: Mapping[str, Any], *, claude: bool, check: bool) -> str:
    """The step's own password, ``""`` without a usable one: a claude_code password needs the step's ``auth_mode``."""
    password = str(step.get("password") or "").strip()
    if not password or not claude:
        return password
    if check:
        step_name = str(step.get("name") or step.get("type") or "step").strip() or "step"
        validate_claude_auth(password, step.get("auth_mode"), subject=claude_step_subject(step_name), required=False)
    return password if str(step.get("auth_mode") or "").strip() else ""


def _apply_login(out: dict, step: dict, conn: Connection, *, check: bool) -> bool:
    """Set ``password`` and ``auth_mode`` of the resolved step ``out``; True = the step's own password is used.

    A claude_code secret without its own mode is left out (:func:`validate_claude_auth`). ``check=False``: display
    only, without validation and warnings."""
    claude = out.get("backend") == CLAUDE_CODE_DRIVER
    out.pop("password", None)
    if password := _own_password(step, claude=claude, check=check):
        # A step's auth_mode applies only to the step's own password, never to a connection secret.
        out["password"] = password
        return True
    if not conn.secret:
        if conn.auth_mode is not None and not out.get("auth_mode"):
            out["auth_mode"] = conn.auth_mode.value
        return False
    # The connection's mode decides for its secret; never let a step auth_mode replace or supply it.
    out["auth_mode"] = conn.auth_mode.value if conn.auth_mode is not None else ""
    if claude and check:
        validate_claude_auth(conn.secret, conn.auth_mode, subject=claude_connection_subject(conn.name), required=False)
    if not claude or conn.auth_mode is not None:
        out["password"] = conn.secret
    return False
