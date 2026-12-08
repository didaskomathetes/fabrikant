"""A project memory's content, its versions and the rules a proposal must meet (ADR 0079, decisions 1-3).

Pure data and validation: no store. :class:`MemoryContent` is what a human approves and what a run will be given
(kind, title, body, scope bindings, tags, ``valid_until``); :func:`content_hash` fingerprints it. A
:class:`MemoryVersion` is one immutable row of the store.

Scope bindings are data: a scope type (``epic``) with a value (``#123``), checked against the known scope types
(:func:`scope_types`). Matching a binding against a run is stage 2 (ADR 0079, decision 2); so are the scope types
a global configuration or a spec adds.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..decisions.model import DecisionError, RequestInvalid, RequestNotFound
from ..i18n import t
from ..runmodel import MemoryStatus

#: Kinds of memory (ADR 0079, decision 1): extensible by adding a value here (and its labels).
KINDS = ("decision", "goal", "convention", "fact", "gotcha")
#: The default scope types fabrikant ships (ADR 0079, decision 2) and the match rule each builds on. A binding of
#: type ``project`` needs no value (the memory's own project); every other type needs one.
DEFAULT_SCOPE_TYPES: Mapping[str, str] = {
    "project": "project",
    "loop": "loop",
    "paths": "paths",
    "epic": "issue_parent",
    "milestone": "milestone",
    "sprint": "",
}
SCOPE_WITHOUT_VALUE = "project"
TITLE_MAX_CHARS = 200
BODY_MAX_CHARS = 4_000
SCOPES_MAX = 10
SCOPE_VALUE_MAX_CHARS = 200
TAGS_MAX = 20
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,39}$")
MEMORY_ID_PREFIX = "mem_"
VERSION_ID_PREFIX = "mv_"
ID_HEX_BYTES = 12
_ID_RE = re.compile(rf"^{MEMORY_ID_PREFIX}[0-9a-f]{{{2 * ID_HEX_BYTES}}}$")
#: Fields of the content (the hash covers them and the project).
CONTENT_FIELDS = ("kind", "title", "body", "scopes", "tags", "valid_until")


class MemoryUnsupported(DecisionError):
    """The active run store cannot hold memories (the JSON store, ADR 0079 decision 1)."""

    status = 501


class MemoryNotFound(RequestNotFound):
    """No memory with this id (never existed, or hard-deleted)."""


def new_memory_id() -> str:
    """A fresh id of a memory (``mem_<hex>``), the same across its versions."""
    return MEMORY_ID_PREFIX + secrets.token_hex(ID_HEX_BYTES)


def new_version_id() -> str:
    """A fresh id of one version row (``mv_<hex>``)."""
    return VERSION_ID_PREFIX + secrets.token_hex(ID_HEX_BYTES)


def valid_memory_id(value: object) -> bool:
    """Whether ``value`` has the form of a memory id (checked before it reaches a query or a URL)."""
    return isinstance(value, str) and bool(_ID_RE.match(value))


def scope_types() -> Mapping[str, str]:
    """The scope types a binding may name: the defaults. Stage 2 adds the global configuration's and a spec's
    ``memory.scopes`` here (ADR 0079, decision 2) — the one place validation reads them from."""
    return DEFAULT_SCOPE_TYPES


@dataclass(frozen=True)
class ScopeBinding:
    """One scope a memory is bound to: a scope type and its value (``epic`` → ``#123``)."""

    type: str
    value: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "value": self.value}

    @classmethod
    def parse(cls, raw: object) -> ScopeBinding:
        """``{"type", "value"?}`` or the short form ``"type:value"``; :class:`RequestInvalid` if malformed or of an
        unknown type."""
        if isinstance(raw, str):
            kind, _, value = raw.partition(":")
            raw = {"type": kind, "value": value}
        if not isinstance(raw, Mapping) or set(raw) - {"type", "value"}:
            raise RequestInvalid(t("memory.scope_invalid"))
        kind, value = raw.get("type"), raw.get("value", "")
        if not isinstance(kind, str) or not isinstance(value, str):
            raise RequestInvalid(t("memory.scope_invalid"))
        kind, value = kind.strip(), value.strip()
        known = scope_types()
        if kind not in known:
            raise RequestInvalid(t("memory.scope_unknown", scope=kind, known=", ".join(known)))
        if len(value) > SCOPE_VALUE_MAX_CHARS or "\n" in value:
            raise RequestInvalid(t("memory.scope_value_invalid", scope=kind, limit=SCOPE_VALUE_MAX_CHARS))
        if not value and kind != SCOPE_WITHOUT_VALUE:
            raise RequestInvalid(t("memory.scope_value_required", scope=kind))
        return cls(kind, value)


def _text(raw: Mapping[str, Any], key: str, limit: int, *, single_line: bool = False) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RequestInvalid(t("memory.field_required", field=key))
    value = value.strip()
    if len(value) > limit:
        raise RequestInvalid(t("memory.too_long", field=key, limit=limit))
    if single_line and "\n" in value:
        raise RequestInvalid(t("memory.single_line", field=key))
    return value


def _scopes(raw: object) -> tuple[ScopeBinding, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, str) or len(raw) > SCOPES_MAX:
        raise RequestInvalid(t("memory.scopes_invalid", limit=SCOPES_MAX))
    bindings = tuple(ScopeBinding.parse(item) for item in raw)
    if len(set(bindings)) != len(bindings):
        raise RequestInvalid(t("memory.scope_duplicate"))
    return bindings


def _tags(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, str) or len(raw) > TAGS_MAX:
        raise RequestInvalid(t("memory.tags_invalid", limit=TAGS_MAX))
    if not all(isinstance(tag, str) and TAG_RE.match(tag.strip()) for tag in raw):
        raise RequestInvalid(t("memory.tags_invalid", limit=TAGS_MAX))
    return tuple(dict.fromkeys(tag.strip() for tag in raw))


def _valid_until(raw: object, today: date, keep: str | None = None) -> str | None:
    """``YYYY-MM-DD`` (a date-time is cut to its date), not in the past unless it is ``keep`` (an update leaves the
    date as it was); ``None`` for none."""
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise RequestInvalid(t("memory.valid_until_invalid"))
    try:
        day = date.fromisoformat(raw.strip()[:10])
    except ValueError:
        raise RequestInvalid(t("memory.valid_until_invalid")) from None
    if day < today and day.isoformat() != keep:
        raise RequestInvalid(t("memory.valid_until_past", day=day.isoformat()))
    return day.isoformat()


@dataclass(frozen=True)
class MemoryContent:
    """What a memory says — the part a human approves and a run is given; immutable per version."""

    kind: str
    title: str
    body: str
    scopes: tuple[ScopeBinding, ...] = ()
    tags: tuple[str, ...] = ()
    valid_until: str | None = None

    @classmethod
    def parse(cls, raw: object, *, today: date, base: MemoryContent | None = None) -> MemoryContent:
        """Validated content from a creator's ``{kind, title, body, scopes?, tags?, valid_until?}``: complete or
        refused (ADR 0078, decision 3). With ``base`` (an update) an omitted field keeps the base's value."""
        if not isinstance(raw, Mapping):
            raise RequestInvalid(t("memory.memory_required"))
        if unknown := sorted(set(raw) - set(CONTENT_FIELDS)):
            raise RequestInvalid(t("memory.unknown_fields", fields=", ".join(unknown)))
        merged = ({**base.to_dict(), **raw}) if base is not None else dict(raw)
        kind = merged.get("kind")
        if kind not in KINDS:
            raise RequestInvalid(t("memory.kind_unknown", kind=kind, known=", ".join(KINDS)))
        return cls(
            kind=str(kind),
            title=_text(merged, "title", TITLE_MAX_CHARS, single_line=True),
            body=_text(merged, "body", BODY_MAX_CHARS),
            scopes=_scopes(merged.get("scopes")),
            tags=_tags(merged.get("tags")),
            valid_until=_valid_until(merged.get("valid_until"), today, base.valid_until if base else None),
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MemoryContent:
        """Content as stored (no validation: it was validated when the request was made)."""
        return cls(
            kind=str(raw.get("kind", "")),
            title=str(raw.get("title", "")),
            body=str(raw.get("body", "")),
            scopes=tuple(ScopeBinding(str(s["type"]), str(s.get("value", ""))) for s in raw.get("scopes") or ()),
            tags=tuple(str(tag) for tag in raw.get("tags") or ()),
            valid_until=raw.get("valid_until") or None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "title": self.title,
            "body": self.body,
            "scopes": [s.to_dict() for s in self.scopes],
            "tags": list(self.tags),
            "valid_until": self.valid_until,
        }

    def text(self) -> str:
        """Every text of the content, for the secret scan and the similarity match."""
        return "\n".join([self.title, self.body, *(s.value for s in self.scopes), *self.tags])


def content_hash(project: str | None, content: MemoryContent) -> str:
    """sha256 of the project and the content as canonical JSON: what ``run_memory_refs`` pins (ADR 0079, decision 6)."""
    canonical = json.dumps({"project": project, **content.to_dict()}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MemoryVersion:
    """One version of a memory, as stored. ``status`` is the only thing that changes after the insert."""

    id: str
    memory_id: str
    version: int
    project: str | None
    content: MemoryContent
    status: MemoryStatus
    content_hash: str
    created_by: str
    approved_by: str
    created_at: str
    request_id: str | None = None
    source_run_id: str | None = None
    supersedes_id: str | None = None
    expired_at: str | None = None
    expired_by: str | None = None
    expire_request_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "memory_id": self.memory_id,
            "version": self.version,
            "project": self.project,
            **self.content.to_dict(),
            "status": str(self.status),
            "content_hash": self.content_hash,
            "supersedes_id": self.supersedes_id,
            "created_by": self.created_by,
            "approved_by": self.approved_by,
            "request_id": self.request_id,
            "source_run_id": self.source_run_id,
            "created_at": self.created_at,
            "expired_at": self.expired_at,
            "expired_by": self.expired_by,
            "expire_request_id": self.expire_request_id,
        }
