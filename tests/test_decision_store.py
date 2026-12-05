"""Decision requests in the run-store database (ADR proposal 0078, decision 1)."""

from __future__ import annotations

import threading

import pytest

from fabrikant import config
from fabrikant.decisions import model, store
from fabrikant.decisions.model import Actor, DecisionRequest, DecisionsUnsupported, RequestConflict, RequestNotFound
from fabrikant.runmodel import DecisionStatus

S = DecisionStatus


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    """Messages are asserted in English (the suite default is German, see conftest)."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _req(n: int = 0, **kw) -> DecisionRequest:
    data = {
        "id": model.new_request_id(),
        "kind": "git_push",
        "source": "run:r1",
        "subject": {"patch": "x", "n": n},
        "requested_by": "run:r1",
        "requested_at": f"2026-12-05T10:00:{n:02d}.000000Z",
        "project": "p",
        "run_id": "r1",
        "context": {"reason": "protected"},
    }
    return DecisionRequest(**{**data, **kw})


@pytest.fixture
def ds() -> store.DecisionStore:
    return store.decision_store()


def test_ids_are_opaque_and_validated():
    rid = model.new_request_id()
    assert rid.startswith("dr_") and model.valid_request_id(rid)
    assert rid != model.new_request_id()
    for bad in ("", "dr_", "run:1", "dr_" + "z" * 24, "dr_" + "a" * 23, None, 7, "dr_../../etc"):
        assert not model.valid_request_id(bad)


def test_insert_get_round_trip(ds):
    req = ds.insert(_req())
    got = ds.get(req.id)
    assert got == req
    assert got.subject["patch"] == "x" and got.context["reason"] == "protected"
    assert ds.get("dr_" + "0" * 24) is None
    assert ds.get("not-an-id") is None
    with pytest.raises(RequestNotFound):
        ds.require("dr_" + "0" * 24)


def test_subject_is_immutable():
    req = _req()
    with pytest.raises(TypeError):
        req.subject["patch"] = "y"  # type: ignore[index]
    with pytest.raises(ValueError, match="never change"):
        req.evolve(subject={"patch": "y"})


def test_transition_is_compare_and_set(ds):
    req = ds.insert(_req())
    approved = ds.transition(req.id, S.APPROVED, expect=[S.PENDING], decided_by="ui:ann", response="approve")
    assert approved.status is S.APPROVED and approved.decided_by == "ui:ann"
    with pytest.raises(RequestConflict):
        ds.transition(req.id, S.REJECTED, expect=[S.PENDING])
    with pytest.raises(RequestConflict):  # not allowed by the state machine
        ds.transition(req.id, S.PENDING)
    applied = ds.transition(req.id, S.APPLIED, expect=[S.APPROVED], result="abc")
    assert applied.status is S.APPLIED and applied.result == "abc"
    with pytest.raises(ValueError, match="not a decision field"):
        ds.transition(req.id, S.FAILED, subject="{}")


def test_concurrent_responses_one_wins(ds):
    req = ds.insert(_req())
    wins, conflicts = [], []

    def respond(name: str) -> None:
        try:
            ds.transition(req.id, S.APPROVED, expect=[S.PENDING], decided_by=name)
            wins.append(name)
        except RequestConflict:
            conflicts.append(name)

    threads = [threading.Thread(target=respond, args=(f"u{i}",)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(wins) == 1 and len(conflicts) == 5


def test_list_filters_orders_and_pages(ds):
    reqs = [ds.insert(_req(n, project="p" if n % 2 else "q")) for n in range(7)]
    ds.transition(reqs[3].id, S.REJECTED, expect=[S.PENDING], note="no")

    oldest = ds.list(store.Query(statuses=[S.PENDING], limit=2))
    assert [r.id for r in oldest.items] == [reqs[0].id, reqs[1].id] and oldest.next_cursor
    second = ds.list(store.Query(statuses=[S.PENDING], limit=2, cursor=oldest.next_cursor))
    assert [r.id for r in second.items] == [reqs[2].id, reqs[4].id]
    last = ds.list(store.Query(statuses=[S.PENDING], limit=5, cursor=second.next_cursor))
    assert [r.id for r in last.items] == [reqs[5].id, reqs[6].id] and last.next_cursor is None

    newest = ds.list(store.Query(newest_first=True, limit=3))
    assert [r.id for r in newest.items] == [reqs[6].id, reqs[5].id, reqs[4].id]
    after = ds.list(store.Query(newest_first=True, limit=3, cursor=newest.next_cursor))
    assert [r.id for r in after.items] == [reqs[3].id, reqs[2].id, reqs[1].id]

    assert [r.id for r in ds.list(store.Query(statuses=[S.REJECTED])).items] == [reqs[3].id]
    assert {r.project for r in ds.list(store.Query(project="q")).items} == {"q"}
    assert ds.list(store.Query(kind="other")).items == []
    assert len(ds.list(store.Query(run_id="r1")).items) == 7


def test_bad_cursor_is_refused(ds):
    with pytest.raises(ValueError):
        ds.list(store.Query(cursor="nonsense"))


@pytest.mark.run_stores("json")
def test_json_store_refuses_clearly(monkeypatch):
    with pytest.raises(DecisionsUnsupported, match="SQL run store"):
        store.decision_store()
    assert config.run_store_backend() == config.RUN_STORE_JSON


@pytest.mark.parametrize(
    ("actor", "may"),
    [
        (Actor.human("ann", "operator"), True),
        (Actor.human("root", "admin"), True),
        (Actor.human("vic", "viewer"), False),
        (Actor.human("x", "unknown"), False),
        (Actor.agent("run:r1"), False),
        (Actor.agent("mcp:session"), False),
        (Actor(model.ActorKind.AGENT, "chat:ann", "admin"), False),  # an agent never responds, whatever role it claims
    ],
)
def test_only_human_operators_may_respond(actor, may):
    assert actor.may_respond is may
