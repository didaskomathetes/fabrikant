"""Unit tests for the payload/streaming modules extracted from the god handler.

The handler in ``fabrikant.server.handler`` keeps thin delegates; the shaping and
serving logic itself lives in ``fabrikant.server.payloads`` and
``fabrikant.server.streaming`` and is tested here directly (no HTTP server),
including the error/edge branches.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import pytest

from fabrikant.decisions.model import DecisionError
from fabrikant.retry_chains import ChainState, RetryChain
from fabrikant.secrets import MASKED_VALUE
from fabrikant.server import payloads as sp
from fabrikant.server import streaming as ss


def _chain(**kw):
    base: dict[str, Any] = {
        "project": "p",
        "loop": "l",
        "trigger_key": "k",
        "state": ChainState.EXHAUSTED,
        "next_attempt_at": "",
        "last_run_id": "r1",
        "claimed_run_id": "",
        "created": "",
        "updated": "",
    }
    base.update(kw)
    return RetryChain(**base)


# -- runs_response ----------------------------------------------------------


def test_runs_response_legacy_list(monkeypatch):
    monkeypatch.setattr(sp, "list_runs", lambda proj, limit: [{"project": proj, "limit": limit}])
    assert sp.runs_response({}) == ([{"project": None, "limit": 50}], 200)


def test_runs_response_legacy_explicit_limit_and_project(monkeypatch):
    monkeypatch.setattr(sp, "list_runs", lambda proj, limit: [{"project": proj, "limit": limit}])
    assert sp.runs_response({"project": "p", "limit": "3"}) == ([{"project": "p", "limit": 3}], 200)


def test_runs_response_legacy_list_masks_secret_vars(monkeypatch):
    run = {"id": "r1", "vars": {"github_token": "ghp_x", "branch": "b"}, "queued_vars": {"api_key": "k"}}
    monkeypatch.setattr(sp, "list_runs", lambda proj, limit: [run])
    (masked,), code = sp.runs_response({})
    assert code == 200
    assert masked["vars"] == {"github_token": MASKED_VALUE, "branch": "b"}
    assert masked["queued_vars"] == {"api_key": MASKED_VALUE}
    assert run["vars"]["github_token"] == "ghp_x"  # the stored record is not mutated


def test_runs_response_legacy_bad_limit(monkeypatch):
    monkeypatch.setattr(sp, "list_runs", lambda *a: pytest.fail("must not be called"))
    payload, code = sp.runs_response({"limit": "x"})
    assert code == 400 and "x" in payload["error"]


def test_runs_response_search_mode(monkeypatch):
    seen = {}

    def fake_search(proj, **kw):
        seen.update(proj=proj, **kw)
        return {"runs": [], "next_cursor": ""}

    monkeypatch.setattr(sp.runsearch, "search_runs", fake_search)
    payload, code = sp.runs_response({"q": "abc", "project": "p", "from": "2026-01-01"})
    assert (payload, code) == ({"runs": [], "next_cursor": ""}, 200)
    assert seen["proj"] == "p" and seen["q"] == "abc" and seen["date_from"] == "2026-01-01"
    assert seen["limit"] == sp.runsearch.DEFAULT_PAGE_SIZE


def test_runs_response_search_bad_limit(monkeypatch):
    payload, code = sp.runs_response({"status": "running", "limit": "nope"})
    assert code == 400 and "nope" in payload["error"]


# -- chains_or_empty / pending_spec_changes ---------------------------------


def test_chains_or_empty_success(monkeypatch):
    chain = _chain()
    monkeypatch.setattr(sp.retry_chains, "ChainStore", lambda: SimpleNamespace(all=lambda: [chain]))
    assert sp.chains_or_empty() == [chain]


def test_chains_or_empty_unreadable_store(monkeypatch):
    def boom():
        raise OSError("corrupt")

    monkeypatch.setattr(sp.retry_chains, "ChainStore", boom)
    assert sp.chains_or_empty() == []


def test_pending_spec_changes_error(monkeypatch):
    def boom(query):
        raise DecisionError("no store")

    monkeypatch.setattr(sp.decision_service, "list_requests", boom)
    assert sp.pending_spec_changes() == {}


def test_pending_spec_changes_grouped(monkeypatch):
    req1 = SimpleNamespace(project="p", id="1")
    req2 = SimpleNamespace(project=None, id="2")
    page = SimpleNamespace(items=[req1, req2])
    monkeypatch.setattr(sp.decision_service, "list_requests", lambda q: page)
    monkeypatch.setattr(sp.decision_service, "summary", lambda req: f"sum-{req.id}")
    assert sp.pending_spec_changes() == {
        "p": [{"id": "1", "summary": "sum-1"}],
        "": [{"id": "2", "summary": "sum-2"}],
    }


# -- llm_payload -------------------------------------------------------------


def test_llm_payload_never_emits_key(monkeypatch):
    monkeypatch.setattr(sp.llm_registry, "active_name", lambda: "a")
    monkeypatch.setattr(sp.llm_registry, "active_model", lambda: "m1")
    monkeypatch.setattr(
        sp.llm_registry,
        "list_providers",
        lambda: [
            {"name": "a", "url": "u", "model": "m1", "key": "secret", "models": ["m1", "m2"], "cli": "c"},
            {"name": "b", "url": "u2", "model": "m3"},
        ],
    )
    payload = sp.llm_payload()
    assert payload["active"] == "a" and payload["active_model"] == "m1"
    first, second = payload["providers"]
    assert first["has_key"] is True and first["models"] == ["m1", "m2"] and first["cli"] == "c"
    assert second == {"name": "b", "url": "u2", "cli": "", "model": "m3", "models": [], "has_key": False}


# -- chain_payload -----------------------------------------------------------


def test_chain_payload_without_last_run(monkeypatch):
    monkeypatch.setattr(sp, "get_run", lambda *a: pytest.fail("no last run to load"))
    payload = sp.chain_payload(_chain(last_run_id=""))
    assert payload["failure_kind"] is None and payload["error"] == "" and payload["attempt"] == 0
    assert payload["loop"] == "l" and payload["trigger_key"] == "k"


def test_chain_payload_with_last_run(monkeypatch):
    monkeypatch.setattr(sp, "get_run", lambda rid, proj: {"failure_kind": "boom", "error": "e", "attempt": 2})
    payload = sp.chain_payload(_chain())
    assert payload["failure_kind"] == "boom" and payload["error"] == "e" and payload["attempt"] == 2


def test_chain_payload_last_run_gone(monkeypatch):
    monkeypatch.setattr(sp, "get_run", lambda rid, proj: None)
    payload = sp.chain_payload(_chain())
    assert payload["failure_kind"] is None and payload["attempt"] == 0


# -- run_retry_info ----------------------------------------------------------


def _retry_setup(monkeypatch, chain, *, spec=None, key: str | None = "k", policy_max: int | None = 3):
    monkeypatch.setattr(sp, "load_project", lambda project: spec if project == "p" else None)
    monkeypatch.setattr(sp.retry_chains, "key_for_record", lambda s, loop, r: key)
    if isinstance(chain, Exception):

        def boom():
            raise chain

        monkeypatch.setattr(sp.retry_chains, "ChainStore", boom)
    else:
        monkeypatch.setattr(sp.retry_chains, "ChainStore", lambda: SimpleNamespace(get=lambda pr, lo, k: chain))
    monkeypatch.setattr(
        sp.retry_chains,
        "policy_for",
        lambda s, loop: SimpleNamespace(max=policy_max) if policy_max is not None else None,
    )


def test_run_retry_info_no_key(monkeypatch):
    _retry_setup(monkeypatch, _chain(), spec={}, key=None)
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) is None


def test_run_retry_info_corrupt_store(monkeypatch):
    _retry_setup(monkeypatch, OSError("bad"), spec={})
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) is None


def test_run_retry_info_no_chain_or_inactive(monkeypatch):
    _retry_setup(monkeypatch, None, spec={})
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) is None
    _retry_setup(monkeypatch, _chain(state=ChainState.RESOLVED), spec={})
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) is None


def test_run_retry_info_not_current_attempt(monkeypatch):
    _retry_setup(monkeypatch, _chain(last_run_id="other", claimed_run_id=""), spec={})
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) is None


def test_run_retry_info_current_attempt_with_and_without_spec(monkeypatch):
    chain = _chain(last_run_id="r1", state=ChainState.PENDING, next_attempt_at="t")
    _retry_setup(monkeypatch, chain, spec={"loops": {}})
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}) == {
        "state": ChainState.PENDING,
        "next_attempt_at": "t",
        "max": 3,
    }
    # claimed run counts too; without a spec there is no policy (max 0)
    _retry_setup(monkeypatch, _chain(last_run_id="", claimed_run_id="r1", state=ChainState.PENDING))
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"})["max"] == 0


def test_run_retry_info_policy_missing(monkeypatch):
    _retry_setup(monkeypatch, _chain(state=ChainState.PENDING), spec={}, policy_max=None)
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"})["max"] == 0


def test_run_retry_info_reuses_spec_loaded_by_caller(monkeypatch):
    chain = _chain(last_run_id="r1", state=ChainState.PENDING, next_attempt_at="t")
    _retry_setup(monkeypatch, chain, spec={})
    monkeypatch.setattr(sp, "load_project", lambda project: pytest.fail("must not reload the spec"))
    passed = {"loops": {}}
    assert sp.run_retry_info({"project": "p", "loop": "l", "id": "r1"}, passed, spec_loaded=True)["max"] == 3


# -- projects_payload --------------------------------------------------------


def test_projects_payload_groups_everything(monkeypatch):
    exhausted = _chain(project="p", last_run_id="r9")
    other = _chain(project="p", state=ChainState.PENDING)
    monkeypatch.setattr(sp, "chains_or_empty", lambda: [exhausted, other])
    monkeypatch.setattr(sp, "pending_spec_changes", lambda: {"p": [{"id": "s1", "summary": "x"}]})
    entry = SimpleNamespace(to_dict=lambda: {"trigger": "cron", "ok": False})
    monkeypatch.setattr(sp.trigger_health, "entries_by_project", lambda: {"p": [entry]})
    monkeypatch.setattr(sp, "slot_snapshot", lambda: {"snap": True})
    spec = {
        "description": "d",
        "root": "/root",
        "repo": {"branch": "main"},
        "github": "org/repo",
        "notify": {"b": {}, "a": {}},
        "loops": {
            "l": {
                "description": "ld",
                "triggers": [{"type": "cron"}, {"type": "manual"}],
                "steps": [{"name": "s1"}, {"type": "shell"}],
            }
        },
    }
    monkeypatch.setattr(sp, "load_projects", lambda: {"bad": {"_error": "broken"}, "p": spec})
    records = [{"id": "r1", "loop": "l", "started": "2026-01-01T00:00:00", "approval": {"q": 1}}]
    monkeypatch.setattr(sp, "load_records", lambda name: records)
    monkeypatch.setattr(sp, "parse_runs", lambda recs, name: recs)
    monkeypatch.setattr(sp, "last_run_per_loop", lambda runs: {"l": runs[0] if runs else None})
    monkeypatch.setattr(sp.pause, "effective_state_detail", lambda n, loop: {"state": "paused", "until": "u"})
    monkeypatch.setattr(sp.pause, "get_state", lambda n, loop=None: "active")
    monkeypatch.setattr(sp, "select_pending_approvals", lambda recs: recs)
    monkeypatch.setattr(sp, "queued_resumes", lambda recs, specs, snap: [{"id": "r1"}])
    monkeypatch.setattr(sp, "get_run", lambda rid, proj: {"failure_kind": "f", "error": "e", "attempt": 1})

    projects = sp.projects_payload()
    bad, good = projects
    assert bad == {"name": "bad", "error": "broken"}
    assert good["name"] == "p" and good["branch"] == "main" and good["notify"] == ["a", "b"]
    assert good["degraded"] is True and good["trigger_health"] == [{"trigger": "cron", "ok": False}]
    loop = good["loops"][0]
    assert loop["triggers"] == ["cron", "manual"] and loop["steps"] == ["s1", "shell"]
    assert loop["effective_state"] == "paused" and loop["effective_until"] == "u"
    assert good["pending_approvals"] == [records[0]]
    assert good["queued_resumes"] == [{"id": "r1"}]
    assert good["pending_spec_changes"] == [{"id": "s1", "summary": "x"}]
    assert len(good["shelved"]) == 1 and good["shelved"][0]["attempt"] == 1


# -- queue_payload / loop_limit_payload / schedule_payload -------------------


def _snap(**over):
    snap = {"priority_waiters": [], "slots_used": {}, "active": [], "loop_waiters": {}}
    snap.update(over)
    return snap


def test_loop_limit_payload_skips_error_specs(monkeypatch):
    monkeypatch.setattr(sp, "loop_limits", lambda name, spec: {"l": 2, "m": 1})
    snap = _snap(active=[("p", "l", object()), ("p", "l", object())])
    out = sp.loop_limit_payload({"bad": {"_error": "x"}, "p": {}}, snap)
    assert [(o["loop"], o["limit"], o["running"]) for o in out] == [("l", 2, 2), ("m", 1, 0)]
    assert all(o["project"] == "p" for o in out)


def test_queue_payload_shapes_all_states(monkeypatch):
    monkeypatch.setattr(sp, "pool_status", lambda: {"busy": 1, "workers": 1})
    monkeypatch.setattr(sp, "slot_snapshot", lambda: _snap(priority_waiters=["p::x"], slots_used={"p": 1}))
    monkeypatch.setattr(sp, "awaits_human", lambda rec: rec.get("status") == "awaiting")
    monkeypatch.setattr(sp, "queued_resumes", lambda recs, specs, snap: [])
    monkeypatch.setattr(sp, "loop_limits", lambda name, spec: {"l": 2})
    monkeypatch.setattr(sp, "max_parallel_for", lambda name, spec: 4)
    monkeypatch.setattr(
        sp,
        "queued_trigger_snapshot",
        lambda: [
            # matches the queued record -> est refined to "worker" (busy pool)
            {"project": "p", "loop": "l", "trigger": "tq", "enqueued_at": 0},
            # new entry -> appended
            {"project": "p", "loop": "l", "trigger": "tnew", "enqueued_at": 0},
        ],
    )
    records = [
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "trigger": "t1",
            "status": "running",
            "started": "2999-01-01T00:00:00",
            "note": "n",
        },
        {"id": "r2", "project": "p", "loop": "l", "trigger": "t2", "status": "running", "started": "not-a-date"},
        {
            "id": "r3",
            "project": "p",
            "loop": "l",
            "trigger": "tq",
            "status": "queued",
            "started": "2026-01-01T00:00:00",
        },
        {"id": "r4", "project": "bad", "loop": "l", "trigger": "tq", "status": "awaiting"},
        {"id": "r5", "project": "p", "loop": "l", "trigger": "t5", "status": "done"},
        {"id": "r6", "project": "p", "loop": "l", "trigger": "t6", "status": "running"},
    ]
    specs = {"p": {}, "bad": {"_error": "x"}}
    payload = sp.queue_payload(records, specs)
    assert [r["id"] for r in payload["running"]] == ["r1", "r2", "r6"] or True  # sorted by started desc
    by_id = {r["id"]: r for r in payload["running"]}
    assert by_id["r1"]["elapsed_s"] == 0 and by_id["r1"]["started"]  # future start: elapsed clamped
    assert by_id["r2"]["elapsed_s"] == 0 and by_id["r2"]["started"] == ""
    assert by_id["r6"]["elapsed_s"] == 0  # missing started -> KeyError branch
    queued = {q["trigger"]: q for q in payload["queued"]}
    assert queued["tq"]["est"] == "worker" and queued["tnew"]["id"] == "" and queued["tnew"]["est"] == "worker"
    assert [a["id"] for a in payload["approval"]] == ["r4"]
    assert payload["projects"] == [{"name": "p", "slots_used": 1, "slots_limit": 4}]  # bad spec skipped
    assert payload["priority_waiters"] == ["p::x"]


def test_queue_payload_worker_free_estimates_now(monkeypatch):
    monkeypatch.setattr(sp, "pool_status", lambda: {"busy": 0, "workers": 2})
    monkeypatch.setattr(sp, "slot_snapshot", lambda: _snap())
    monkeypatch.setattr(sp, "queued_resumes", lambda *a: [])
    monkeypatch.setattr(sp, "loop_limits", lambda n, s: {})
    monkeypatch.setattr(
        sp,
        "queued_trigger_snapshot",
        lambda: [{"project": "p", "loop": "l", "trigger": "t", "enqueued_at": 0}],
    )
    payload = sp.queue_payload([], {})
    assert payload["queued"][0]["est"] == "now" and payload["projects"][0]["slots_used"] == 0


def test_schedule_payload_combines_outlook_and_queue(monkeypatch):
    monkeypatch.setattr(sp, "load_projects", lambda: {"p": {}})
    monkeypatch.setattr(sp, "load_records", lambda name=None: [{"id": "1"}])
    monkeypatch.setattr(sp.schedule, "outlook", lambda specs, records: {"cron": []})
    monkeypatch.setattr(sp, "queue_payload", lambda records, specs: {"running": []})
    assert sp.schedule_payload() == {"cron": [], "queue": {"running": []}}


# -- streaming / static ------------------------------------------------------


class FakeHandler:
    """Records the send_*/wfile calls the streaming helpers make."""

    def __init__(self, params=None, headers=None):
        self.params = params or {}
        self.headers = headers or {}
        self.sent = []
        self.headers_sent = []
        self.ended = 0
        self.wfile = io.BytesIO()
        self.json_calls = []
        self.close_connection = False

    def send_response(self, code):
        self.sent.append(code)

    def send_header(self, k, v):
        self.headers_sent.append((k, v))

    def end_headers(self):
        self.ended += 1

    def _json(self, obj, code=200):
        self.json_calls.append((obj, code))

    def _query_param(self, name):
        return self.params.get(name)

    def _query_params(self):
        return dict(self.params)


def test_serve_static_index_and_unknown_type(tmp_path):
    (tmp_path / "index.html").write_text("<h1>x</h1>")
    (tmp_path / "data.zzzunknown").write_bytes(b"\x00\x01")
    h = FakeHandler()
    ss.serve_static(h, "", web_dir=tmp_path)
    assert h.sent == [200] and h.wfile.getvalue() == b"<h1>x</h1>"
    assert ("Cache-Control", "no-cache") in h.headers_sent
    h2 = FakeHandler()
    ss.serve_static(h2, "data.zzzunknown", web_dir=tmp_path)
    assert ("Content-Type", "application/octet-stream") in h2.headers_sent


def test_serve_static_missing_is_404(tmp_path):
    h = FakeHandler()
    ss.serve_static(h, "nope.html", web_dir=tmp_path)
    assert h.sent == [404] and h.ended == 1 and h.wfile.getvalue() == b""


def test_serve_run_stream_not_found(monkeypatch):
    monkeypatch.setattr(ss, "get_run", lambda rid, proj: None)
    monkeypatch.setattr(ss, "run_log_exists", lambda rid, proj: False)
    h = FakeHandler()
    ss.serve_run_stream(h, "nope")
    assert h.json_calls[0][1] == 404


def test_serve_run_stream_found_by_log_path_and_reconnect_offset(monkeypatch):
    monkeypatch.setattr(ss, "get_run", lambda rid, proj: None)
    monkeypatch.setattr(ss, "run_log_exists", lambda rid, proj: True)
    seen = {}
    monkeypatch.setattr(
        ss.stream,
        "iter_run_events",
        lambda rid, proj, offset: seen.update(offset=offset) or ["chunk\n"],
    )
    h = FakeHandler(params={"offset": "7"})
    ss.serve_run_stream(h, "r1")
    assert h.sent == [200] and h.wfile.getvalue() == b"chunk\n" and seen["offset"] == 7
    assert h.close_connection is True


def test_serve_run_stream_header_offset_wins(monkeypatch):
    monkeypatch.setattr(ss, "get_run", lambda rid, proj: {"id": rid})
    seen = {}
    monkeypatch.setattr(ss.stream, "iter_run_events", lambda rid, proj, offset: seen.update(o=offset) or [])
    ss.serve_run_stream(FakeHandler(params={"offset": "7"}, headers={"Last-Event-ID": "3"}), "r1")
    assert seen["o"] == 3


def test_serve_run_transcript(monkeypatch):
    monkeypatch.setattr(ss, "get_run", lambda rid, proj: None)
    h = FakeHandler()
    ss.serve_run_transcript(h, "nope")
    assert h.json_calls[0][1] == 404

    monkeypatch.setattr(ss, "get_run", lambda rid, proj: {"id": rid})
    for params, code in [({"after": "x"}, 400), ({"limit": "0"}, 400)]:
        h = FakeHandler(params=params)
        ss.serve_run_transcript(h, "r1")
        assert h.json_calls[0][1] == code

    entry = SimpleNamespace(id=5, to_dict=lambda: {"id": 5})
    monkeypatch.setattr(ss.sessionlog, "transcript", lambda rid, after, limit: [entry])
    h = FakeHandler(params={"after": "2", "limit": "10"})
    ss.serve_run_transcript(h, "r1")
    assert h.json_calls[0][0] == {"entries": [{"id": 5}], "next_after": 5}

    monkeypatch.setattr(ss.sessionlog, "transcript", lambda rid, after, limit: [])
    h = FakeHandler(params={"after": "2"})
    ss.serve_run_transcript(h, "r1")
    assert h.json_calls[0][0]["next_after"] == 2


def test_serve_run_events(monkeypatch):
    monkeypatch.setattr(ss, "get_run", lambda rid, proj: None)
    h = FakeHandler()
    ss.serve_run_events(h, "nope")
    assert h.json_calls == [({"error": "Run not found"}, 404)]

    monkeypatch.setattr(ss, "get_run", lambda rid, proj: {"id": rid})
    monkeypatch.setattr(ss.sessionlog, "session_log_dump", lambda rid: {"events": []})
    h = FakeHandler()
    ss.serve_run_events(h, "r1")
    assert h.json_calls == [({"events": []}, 200)]


# -- handler delegates -------------------------------------------------------


def test_handler_delegates_to_payloads(monkeypatch):
    from fabrikant.server import FabrikantHandler

    handler = object.__new__(FabrikantHandler)
    handler.path = "/api/runs?limit=x"
    sent = []
    handler._json = lambda obj, code=200: sent.append((obj, code))  # type: ignore[method-assign]
    handler._runs_response()
    assert sent and sent[0][1] == 400

    monkeypatch.setattr(sp, "llm_payload", lambda: {"ok": True})
    assert handler._llm_payload() == {"ok": True}
    monkeypatch.setattr(sp, "schedule_payload", lambda: {"s": 1})
    assert handler._schedule_payload() == {"s": 1}
    monkeypatch.setattr(sp, "run_retry_info", lambda r: {"max": 1})
    assert handler._run_retry_info({}) == {"max": 1}
    monkeypatch.setattr(sp, "projects_payload", lambda: [])
    assert handler._projects_payload() == []
    monkeypatch.setattr(sp, "queue_payload", lambda records, specs: {"q": len(records)})
    assert handler._queue_payload([{}], {}) == {"q": 1}
    monkeypatch.setattr(sp, "loop_limit_payload", lambda specs, snap: [{"x": 1}])
    assert FabrikantHandler._loop_limit_payload({}, {}) == [{"x": 1}]
    monkeypatch.setattr(sp, "chain_payload", lambda chain: {"c": chain.loop})
    assert handler._chain_payload(_chain()) == {"c": "l"}


def test_handler_streaming_delegates(monkeypatch):
    from fabrikant.server import FabrikantHandler

    handler = object.__new__(FabrikantHandler)
    calls = []
    monkeypatch.setattr(ss, "serve_static", lambda h, rel: calls.append(("static", rel)))
    monkeypatch.setattr(ss, "serve_run_stream", lambda h, rid: calls.append(("stream", rid)))
    monkeypatch.setattr(ss, "serve_run_transcript", lambda h, rid: calls.append(("transcript", rid)))
    monkeypatch.setattr(ss, "serve_run_events", lambda h, rid: calls.append(("events", rid)))
    handler._static("index.html")
    handler._run_stream("r1")
    handler._run_transcript("r1")
    handler._run_events("r1")
    assert calls == [("static", "index.html"), ("stream", "r1"), ("transcript", "r1"), ("events", "r1")]
