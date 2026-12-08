"""Project memory, unit level (ADR 0079 stage 1): the content's validation and hash, the ``memory_change`` subject,
the review's diff and similarity match, the list query and who may hard-delete.

The store, the decision flow, the API and the agent tools are covered end to end in ``test_memory_integration.py``.
"""

from __future__ import annotations

import re
from datetime import date
from typing import cast

import pytest

from fabrikant import auth
from fabrikant.decisions import memory_change
from fabrikant.decisions.model import Actor, DecisionRequest, RequestInvalid
from fabrikant.memory import api as memory_api
from fabrikant.memory.model import (
    BODY_MAX_CHARS,
    KINDS,
    SCOPES_MAX,
    TAGS_MAX,
    TITLE_MAX_CHARS,
    MemoryContent,
    MemoryVersion,
    ScopeBinding,
    content_hash,
    new_memory_id,
    valid_memory_id,
)
from fabrikant.memory.store import MemoryQuery, MemoryStore, decode_cursor, encode_cursor
from fabrikant.runmodel import MemoryStatus

TODAY = date(2026, 12, 8)
BASE = {"kind": "decision", "title": "Use the v2 router", "body": "New endpoints go to api/v2."}


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _parse(**changes) -> MemoryContent:
    return MemoryContent.parse({**BASE, **changes}, today=TODAY)


# ---------------------------------------------------------------- the content


def test_a_minimal_memory_is_complete_with_defaults():
    content = _parse()
    assert (content.kind, content.title, content.body) == ("decision", BASE["title"], BASE["body"])
    assert (content.scopes, content.tags, content.valid_until) == ((), (), None)


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_is_accepted(kind):
    assert _parse(kind=kind).kind == kind


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "rumour"}, "rumour"),
        ({"kind": None}, "None"),
        ({"title": ""}, "title"),
        ({"title": "   "}, "title"),
        ({"title": "two\nlines"}, "title"),
        ({"title": "x" * (TITLE_MAX_CHARS + 1)}, str(TITLE_MAX_CHARS)),
        ({"body": ""}, "body"),
        ({"body": 7}, "body"),
        ({"body": "x" * (BODY_MAX_CHARS + 1)}, str(BODY_MAX_CHARS)),
        ({"owner": "me"}, "owner"),
    ],
)
def test_invalid_content_is_refused_never_cut(changes, message):
    with pytest.raises(RequestInvalid, match=message):
        MemoryContent.parse({**BASE, **changes}, today=TODAY)


def test_content_must_be_an_object():
    with pytest.raises(RequestInvalid):
        MemoryContent.parse("remember this", today=TODAY)


def test_text_is_trimmed_and_the_limits_are_inclusive():
    content = _parse(title=" " + "t" * TITLE_MAX_CHARS + " ", body="b" * BODY_MAX_CHARS)
    assert len(content.title) == TITLE_MAX_CHARS and len(content.body) == BODY_MAX_CHARS


def test_scope_bindings_are_validated_against_the_default_scope_types():
    content = _parse(scopes=[{"type": "epic", "value": "#123"}, "paths:src/eval/**", {"type": "project"}])
    assert content.scopes == (
        ScopeBinding("epic", "#123"),
        ScopeBinding("paths", "src/eval/**"),
        ScopeBinding("project"),
    )


@pytest.mark.parametrize(
    ("scopes", "message"),
    [
        ([{"type": "team", "value": "a"}], "team"),  # unknown type: stage 2 adds configured types
        ([{"type": "epic"}], "epic"),  # needs a value
        ([{"type": "loop", "value": "a\nb"}], r"U\+000A"),
        ([{"type": "loop", "value": "x" * 201}], "loop"),
        ([{"type": "loop", "value": 3}], None),
        ([{"type": "loop", "value": "a", "match": "regex"}], None),
        ([{"type": "loop", "value": "a"}, "loop:a"], "twice"),  # duplicate
        ("epic:#1", None),  # not a list
        ([{"type": "sprint", "value": str(i)} for i in range(SCOPES_MAX + 1)], str(SCOPES_MAX)),
    ],
)
def test_invalid_scope_bindings_are_refused(scopes, message):
    with pytest.raises(RequestInvalid, match=message):
        _parse(scopes=scopes)


def test_tags_are_short_labels_deduplicated_in_order():
    assert _parse(tags=["api", "v2", "api"]).tags == ("api", "v2")
    for bad in (["two words"], ["-dash-first"], ["x" * 41], "api", [1], [f"t{i}" for i in range(TAGS_MAX + 1)]):
        with pytest.raises(RequestInvalid):
            _parse(tags=bad)


def test_valid_until_is_a_date_not_in_the_past():
    assert _parse(valid_until="2026-12-31").valid_until == "2026-12-31"
    assert _parse(valid_until="2026-12-08T23:00:00Z").valid_until == "2026-12-08"  # today is still valid
    assert _parse(valid_until="").valid_until is None
    with pytest.raises(RequestInvalid, match="2026-12-07"):
        _parse(valid_until="2026-12-07")
    for bad in ("next week", "2026-13-01", 20261231):
        with pytest.raises(RequestInvalid):
            _parse(valid_until=bad)


def test_an_update_keeps_omitted_fields_and_a_past_date_it_does_not_touch():
    base = MemoryContent.parse({**BASE, "tags": ["api"], "valid_until": "2026-12-10"}, today=TODAY)
    later = date(2026, 12, 20)
    updated = MemoryContent.parse({"body": "New endpoints go to api/v3."}, today=later, base=base)
    assert (updated.title, updated.tags, updated.valid_until) == (base.title, ("api",), "2026-12-10")
    with pytest.raises(RequestInvalid):
        MemoryContent.parse({"valid_until": "2026-12-11"}, today=later, base=base)


def test_round_trip_and_text():
    content = _parse(scopes=["epic:#1"], tags=["api"], valid_until="2027-01-01")
    assert MemoryContent.from_dict(content.to_dict()) == content
    assert "#1" in content.text() and "api" in content.text() and BASE["body"] in content.text()


def test_the_content_hash_covers_project_and_every_field():
    content = _parse()
    assert content_hash("p", content) == content_hash("p", _parse())
    others = {
        content_hash("q", content),
        content_hash(None, content),
        content_hash("p", _parse(kind="fact")),
        content_hash("p", _parse(title="Other")),
        content_hash("p", _parse(body="Other")),
        content_hash("p", _parse(scopes=["loop:build"])),
        content_hash("p", _parse(tags=["x"])),
        content_hash("p", _parse(valid_until="2027-01-01")),
    }
    assert content_hash("p", content) not in others and len(others) == 8


def test_memory_ids():
    mid = new_memory_id()
    assert valid_memory_id(mid) and mid != new_memory_id()
    for bad in ("", "mem_", "mem_XYZ", "dr_" + "a" * 24, None, 5, mid + "0", "../" + mid):
        assert not valid_memory_id(bad)


# ---------------------------------------------------------------- the review


def _request(subject: dict, project: str | None = "p") -> DecisionRequest:
    return DecisionRequest(
        id="dr_" + "0" * 24,
        kind=memory_change.KIND,
        source="mcp:1",
        subject={"project": project, **subject},
        requested_by="mcp:1",
        requested_at="2026-12-08T00:00:00.000000Z",
        project=project,
    )


def test_changed_fields_and_body_diff():
    old = {"version": 1, **_parse().to_dict()}
    new = _parse(body="New endpoints go to api/v2.\nNever v1.", tags=["api"]).to_dict()
    assert memory_change.changed_fields(old, new) == ["body", "tags"]
    assert memory_change.changed_fields(None, new) == ["kind", "title", "body", "tags"]  # what a create sets
    assert memory_change.changed_fields(old, None) == []  # an expiry changes no content
    diff = memory_change.body_diff(old, new)
    assert "+Never v1." in diff and not any(line.startswith(("---", "+++")) for line in diff)
    assert memory_change.body_diff(None, new) == ["@@ -0,0 +1,2 @@", "+New endpoints go to api/v2.", "+Never v1."]
    assert memory_change.body_diff(old, None) == []


class _Candidates:
    def __init__(self, *versions: MemoryVersion):
        self.versions = versions
        self.asked: list = []

    def active(self, project):
        self.asked.append(project)
        return list(self.versions)


def _version(memory_id: str, title: str, body: str, created_at: str = "2026-12-01T00:00:00.000000Z") -> MemoryVersion:
    content = MemoryContent("fact", title, body)
    return MemoryVersion(
        id="mv_" + memory_id[-24:],
        memory_id=memory_id,
        version=1,
        project="p",
        content=content,
        status=MemoryStatus.ACTIVE,
        content_hash=content_hash("p", content),
        created_by="mcp:1",
        approved_by="ann",
        created_at=created_at,
    )


def test_similar_entries_share_significant_words_most_shared_first():
    near = _version("mem_" + "1" * 24, "Router module location", "The v2 router module lives in api/v2.")
    weak = _version("mem_" + "2" * 24, "Router naming", "Routers are named after the resource.")
    unrelated = _version("mem_" + "3" * 24, "Release train", "We release on Thursdays.")
    itself = _version("mem_" + "4" * 24, "Use the v2 router module", "New endpoints go to the v2 router module.")
    store = _Candidates(weak, near, unrelated, itself)
    req = _request({"op": "update", "memory_id": itself.memory_id, "new": itself.content.to_dict()})
    found = memory_change.similar_entries(req, cast(MemoryStore, store))
    assert [f["memory_id"] for f in found] == [near.memory_id]  # weak shares one word, itself is excluded
    assert found[0]["shared_words"] == ["module", "router"] and store.asked == ["p"]


def test_similar_entries_of_a_global_memory_are_global_ones_and_short_words_do_not_count():
    store = _Candidates(_version("mem_" + "1" * 24, "API v2", "use v2 api"))
    assert (
        memory_change.similar_entries(
            _request({"op": "create", "new": {"title": "API", "body": "v2"}}, None), cast(MemoryStore, store)
        )
        == []
    )
    assert store.asked == []  # nothing long enough to match: the store is not even asked
    memory_change.similar_entries(
        _request({"op": "create", "new": {"title": "Deploy freeze", "body": "x"}}, None), cast(MemoryStore, store)
    )
    assert store.asked == [None]


def test_summary_names_the_operation_title_and_project():
    kind = memory_change.MemoryChange()
    assert "Use the v2 router" in kind.summary(_request({"op": "create", "new": BASE}))
    assert "global" in kind.summary(_request({"op": "expire", "base": BASE}, None))
    assert kind.summary(_request({"op": "update", "new": BASE})) != kind.summary(
        _request({"op": "create", "new": BASE})
    )


# ---------------------------------------------------------------- list query, cursor, delete rule


def test_list_query_parsing():
    q = memory_api.parse_query({})
    assert (list(q.statuses), q.project, q.kind) == ([MemoryStatus.ACTIVE], None, None)
    q = memory_api.parse_query({"status": "all", "project": "p", "kind": "goal", "limit": "5"})
    assert (list(q.statuses), q.project, q.kind, q.limit) == ([], "p", "goal", 5)
    assert list(memory_api.parse_query({"status": "expired"}).statuses) == [MemoryStatus.EXPIRED]
    for bad in ({"status": "superseded"}, {"status": "nope"}, {"kind": "rumour"}, {"limit": "many"}):
        with pytest.raises(ValueError):
            memory_api.parse_query(bad)


def test_cursor_round_trip_and_garbage():
    version = _version("mem_" + "1" * 24, "t", "b")
    assert decode_cursor(encode_cursor(version)) == (version.created_at, version.id)
    for bad in ("not-base64!", "WzEsMl0="):
        with pytest.raises(ValueError):
            MemoryQuery(cursor=bad).where()


@pytest.mark.parametrize(
    ("actor", "allowed"),
    [
        (Actor.human("ada", auth.ADMIN), True),
        (Actor.human("ann", auth.OPERATOR), False),
        (Actor.human("vera", auth.VIEWER), False),
        (Actor.human("eve", "root"), False),
        (Actor.machine("api:token"), False),
        (Actor.agent("mcp:1"), False),
        (Actor.agent("chat:ada"), False),
    ],
)
def test_only_a_human_admin_may_hard_delete(actor, allowed):
    assert memory_api.may_delete(actor) is allowed


# ---------------------------------------------------------------- canonical form and hidden characters


def test_tags_are_canonical_so_the_hash_does_not_depend_on_their_order():
    """Review finding: the store reads tags ORDER BY tag; the parsed content must already be in that order, and the
    hash must not depend on it."""
    content = _parse(tags=["zeta", "alpha", "zeta"])
    assert content.tags == ("alpha", "zeta")
    assert content_hash("p", content) == content_hash(
        "p", MemoryContent(**{**content.__dict__, "tags": ("zeta", "alpha")})
    )
    assert MemoryContent.parse(content.to_dict(), today=TODAY) == content


def test_text_is_nfc_normalised_so_equal_text_hashes_equally():
    decomposed = _parse(title="Café rule", body="Crème")
    composed = _parse(title="Café rule", body="Crème")
    assert decomposed == composed and content_hash("p", decomposed) == content_hash("p", composed)


HIDDEN = {
    "right-to-left override": "‮",
    "zero-width space": "​",
    "tag character": "\U000e0049",
    "carriage return": "\r",
    "private use": "",
    "escape": "\x1b",
}


@pytest.mark.parametrize("char", HIDDEN.values(), ids=list(HIDDEN))
@pytest.mark.parametrize("field", ["title", "body", "scope", "tag"])
def test_invisible_and_control_characters_are_refused_everywhere(field, char):
    code = f"U+{ord(char):04X}"
    changes = {
        "title": {"title": f"Use{char} v2"},
        "body": {"body": f"New endpoints{char} go to api/v2."},
        "scope": {"scopes": [{"type": "loop", "value": f"build{char}"}]},
        "tag": {"tags": [f"api{char}"]},
    }[field]
    with pytest.raises(RequestInvalid, match=re.escape(code) if field != "tag" else None):
        _parse(**changes)


def test_the_body_keeps_line_breaks_and_tabs():
    assert _parse(body="line one\n\tline two").body == "line one\n\tline two"


def test_the_refusal_names_the_character_in_both_languages(monkeypatch):
    for lang, word in (("en", "invisible"), ("de", "unsichtbares")):
        monkeypatch.setenv("FABRIKANT_LANG", lang)
        with pytest.raises(RequestInvalid, match=rf"{word}.*U\+202E RIGHT-TO-LEFT OVERRIDE"):
            _parse(body="a‮b")
