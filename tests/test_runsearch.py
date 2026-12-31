"""Tests: run history (`runsearch`) — filters, free text, date bounds, cursor pagination, API, performance.

The contract tests run against the SQL store (fixture `idx`; the JSON backend is gone, #62)."""

import base64
import json
import statistics
import time
import urllib.error
import urllib.request

import pytest
from helpers import not_none, put_run

from fabrikant import runsearch
from fabrikant.runquery import RunQuery
from fabrikant.runstore import parse_run, sql_store

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


@pytest.fixture
def idx(store_backend, runs_dir):
    """Run directory (SQL store, #62)."""
    return runs_dir


def _rec(i, project="p", loop="lint", status="pass", day=1, **kw):
    return {
        "id": f"2026010{day}T{i:06d}Z-{loop}",
        "project": project,
        "loop": loop,
        "trigger": kw.pop("trigger", "manual"),
        "status": status,
        "started": f"2026-01-0{day}T00:{i // 60:02d}:{i % 60:02d}+00:00",
        **kw,
    }


def _save(runs_dir, rec):
    """Store the record via the store (no transition check — test data sets the status directly)."""
    put_run(rec["project"], rec)


def _save_all(recs):
    for rec in recs:
        _save(None, rec)


def _ids(res):
    return [r["id"] for r in res["runs"]]


def test_written_run_record_is_found(idx):
    rec = _rec(1, note="Hello world")
    _save(idx, rec)
    assert _ids(runsearch.search_runs("p")) == [rec["id"]]


def test_search_row_carries_the_run_verdict(idx):
    step = {"name": "audit-publish", "type": "shell", "status": "pass", "verdict": "fail"}
    _save(idx, _rec(1, status="pass", steps=[step]))
    _save(idx, _rec(2, status="pass"))
    rows = {r["id"]: r for r in runsearch.search_runs("p")["runs"]}
    assert sorted(r["verdict"] for r in rows.values()) == ["", "fail"]


def test_updated_run_record_is_reflected_in_search(idx):
    rec = _rec(1, status="running")
    _save(idx, rec)
    _save(idx, {**rec, "status": "needs_approval"})
    res = runsearch.search_runs("p")
    assert [r["status"] for r in res["runs"]] == ["needs_approval"]
    assert _ids(runsearch.search_runs("p", q="running")) == []
    assert _ids(runsearch.search_runs("p", q="needs_approval")) == [rec["id"]]


def test_filters_status_loop_project(idx):
    _save(idx, _rec(1, status="fail"))
    _save(idx, _rec(2, status="pass", loop="test"))
    _save(idx, _rec(3, status="needs_approval", loop="test"))
    _save(idx, _rec(4, project="other"))
    assert len(runsearch.search_runs("p")["runs"]) == 3
    assert len(runsearch.search_runs()["runs"]) == 4
    assert [r["status"] for r in runsearch.search_runs("p", status="fail,needs_approval")["runs"]] == [
        "needs_approval",
        "fail",
    ]
    assert len(runsearch.search_runs("p", loop="test")["runs"]) == 2
    assert len(runsearch.search_runs("p", loop="test", status="pass")["runs"]) == 1


def test_text_search_covers_note_trigger_step_summaries(idx):
    _save(idx, _rec(1, note="Hotfix for Login"))
    _save(idx, _rec(2, trigger="cron"))
    rec3 = _rec(
        3,
        steps=[
            {
                "name": "check",
                "type": "shell",
                "status": "fail",
                "summary": "boom: ConnectionRefusedError in the step",
            }
        ],
    )
    _save(idx, rec3)
    assert _ids(runsearch.search_runs("p", q="login")) == [_rec(1)["id"]]
    assert _ids(runsearch.search_runs("p", q="cron")) == [_rec(2)["id"]]
    assert _ids(runsearch.search_runs("p", q="ConnectionRefused")) == [rec3["id"]]  # substring
    assert _ids(runsearch.search_runs("p", q="boom Step")) == [rec3["id"]]  # AND
    assert _ids(runsearch.search_runs("p", q="refused")) == [rec3["id"]]  # case-insensitive
    assert runsearch.search_runs("p", q="notpresent")["runs"] == []


def test_search_finds_and_returns_who_started_a_run(idx):
    """started_by (ADR 0030) is searchable and part of the row; a trigger run has "" (stored as NULL)."""
    by_mcp, by_ui, by_trigger = _rec(1, started_by="mcp:dom"), _rec(2, started_by="sameer"), _rec(3, trigger="cron")
    _save_all([by_mcp, by_ui, by_trigger])
    rows = {r["id"]: r["started_by"] for r in runsearch.search_runs("p")["runs"]}
    assert rows == {by_mcp["id"]: "mcp:dom", by_ui["id"]: "sameer", by_trigger["id"]: ""}
    assert _ids(runsearch.search_runs("p", q="mcp")) == [by_mcp["id"]]
    assert _ids(runsearch.search_runs("p", q="dom")) == [by_mcp["id"]]
    assert _ids(runsearch.search_runs("p", q="SAMEER")) == [by_ui["id"]]


def test_reference_matcher_searches_started_by():
    """RunQuery.matches (reference semantics for every backend) agrees with the SQL filter on started_by."""
    run = parse_run(_rec(1, started_by="cli:alice"))
    assert RunQuery(words=("alice",)).matches(run)
    assert RunQuery(words=("cli",)).matches(run)
    assert not RunQuery(words=("bob",)).matches(parse_run(_rec(2)))


def test_log_text_is_not_searched(idx):
    rec = _rec(1)
    _save(idx, rec)
    (idx / "p").mkdir(exist_ok=True)
    (idx / "p" / f"{rec['id']}.log").write_text("only-in-log\n")
    assert runsearch.search_runs("p", q="only-in-log")["runs"] == []


def test_search_query_syntax_is_neutralised(idx):
    _save(idx, _rec(1))
    assert runsearch.search_runs("p", q='" OR * NEAR(')["runs"] == []
    assert len(runsearch.search_runs("p", q="   ")["runs"]) == 1  # whitespace only = no filter


def test_date_range(idx):
    for day in (1, 2, 3):
        _save(idx, _rec(day, day=day))
    assert len(runsearch.search_runs("p", date_from="2026-01-02")["runs"]) == 2
    assert len(runsearch.search_runs("p", date_to="2026-01-02")["runs"]) == 2  # inclusive
    assert len(runsearch.search_runs("p", date_from="2026-01-02", date_to="2026-01-02")["runs"]) == 1
    assert len(runsearch.search_runs("p", date_to="2026-01-02T00:00:00")["runs"]) == 1


def test_date_filter_respects_offsets(idx):
    # 23:30+02:00 = 21:30 UTC, i.e. before 22:00 UTC (lexicographically it would come after)
    _save(idx, _rec(1, started="2026-01-01T23:30:00+02:00"))
    assert len(runsearch.search_runs("p", date_to="2026-01-01T22:00:00+00:00")["runs"]) == 1
    assert runsearch.search_runs("p", date_from="2026-01-01T22:00:00+00:00")["runs"] == []
    assert len(runsearch.search_runs("p", date_from="2026-01-01T21:00:00+00:00")["runs"]) == 1
    assert runsearch.search_runs("p", date_to="2026-01-01T23:00:00+03:00")["runs"] == []  # = 20:00 UTC


def test_pure_date_bounds_use_utc_consistently(idx):
    # 2026-01-01T23:30-05:00 = 2026-01-02T04:30 UTC → falls on Jan 2, not Jan 1.
    _save(idx, _rec(1, started="2026-01-01T23:30:00-05:00"))
    assert runsearch.search_runs("p", date_from="2026-01-02", date_to="2026-01-01")["runs"] == []
    assert len(runsearch.search_runs("p", date_from="2026-01-02", date_to="2026-01-02")["runs"]) == 1
    assert runsearch.search_runs("p", date_to="2026-01-01")["runs"] == []


def _b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()


@pytest.mark.parametrize(
    "kw",
    [
        {"date_from": "yesterday"},
        {"date_to": "2026-13"},
        {"cursor": "%%%"},
        {"date_from": "2026-01-01T99:99"},
        {"date_from": "2026-01-01T25:00:00"},
        {"cursor": _b64([1, 2, 3])},
        {"cursor": _b64([None, None, None])},
        {"cursor": _b64(["a", "b"])},
        {"cursor": _b64({"a": "b"})},
    ],
)
def test_invalid_params_raise(idx, kw):
    with pytest.raises(ValueError):
        runsearch.search_runs("p", **kw)


def test_cursor_pagination_covers_all_runs_once(idx):
    recs = [_rec(i, day=1 + i % 3) for i in range(25)]
    _save_all(recs)
    seen, cursor = [], ""
    while True:
        res = runsearch.search_runs("p", cursor=cursor, limit=7)
        seen += _ids(res)
        cursor = res["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 25
    expected = [r["id"] for r in sorted(recs, key=lambda r: (r["started"], r["id"]), reverse=True)]
    assert seen == expected


def test_same_started_ties_are_stable(idx):
    recs = [{**_rec(i), "started": "2026-01-01T00:00:00+00:00", "id": f"r{i}"} for i in range(5)]
    _save_all(recs)
    first = runsearch.search_runs("p", limit=2)
    second = runsearch.search_runs("p", limit=2, cursor=not_none(first["next_cursor"]))
    third = runsearch.search_runs("p", limit=2, cursor=not_none(second["next_cursor"]))
    assert _ids(first) + _ids(second) + _ids(third) == ["r4", "r3", "r2", "r1", "r0"]
    assert third["next_cursor"] is None


def test_limit_is_clamped(idx):
    _save_all([_rec(i) for i in range(3)])
    assert len(runsearch.search_runs("p", limit=0)["runs"]) == 1
    assert len(runsearch.search_runs("p", limit=10_000)["runs"]) == 3


# ---------------------------------------------------------------- API
@pytest.fixture
def api(runs_dir, live_server):
    base = live_server()

    def get(path):
        try:
            with urllib.request.urlopen(base + path) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    return get


def test_api_search_mode_and_pagination(idx, api):
    for i in range(5):
        _save(idx, _rec(i, status="needs_approval" if i == 0 else "pass"))
    code, body = api("/api/runs?project=p&q=&limit=2")
    assert code == 200 and len(body["runs"]) == 2 and body["next_cursor"]
    code, body2 = api(f"/api/runs?project=p&limit=10&cursor={body['next_cursor']}")
    assert len(body2["runs"]) == 3 and body2["next_cursor"] is None
    code, body = api("/api/runs?project=p&status=needs_approval")
    assert [r["status"] for r in body["runs"]] == ["needs_approval"]
    code, body = api("/api/runs?project=p&from=2026-01-01&to=2026-01-01&loop=lint&q=manual")
    assert len(body["runs"]) == 5


def test_api_legacy_list_without_search_params(idx, api):
    _save(idx, _rec(1))
    code, body = api("/api/runs?project=p&limit=5")
    assert code == 200 and isinstance(body, list) and len(body) == 1


def test_api_legacy_bad_limit_400(api):
    code, body = api("/api/runs?project=p&limit=abc")
    assert code == 400 and "error" in body


@pytest.mark.parametrize("qs", ["limit=abc", "from=bogus", "cursor=%25%25", "to=2026-99"])
def test_api_bad_params_400(api, qs):
    code, body = api(f"/api/runs?project=p&{qs}")
    assert code == 400 and "error" in body


# ---------------------------------------------------------------- Performance
# File-based search reads all records (O(n)): what is checked is today's order of magnitude
# (~2,300 runs). The 10k target applies to search on the run tables (ADR 0034, #277).
PERF_RUNS_SQL = 10_000
PERF_BUDGET_S = 0.2
PERF_STEPS_PER_RUN = 3
# Median over several runs: a single scheduler/IO outlier of the runner is no regression signal.
PERF_REPEATS = 5
_PERF_QUERIES = (
    {},
    {"q": "deploy"},
    {"q": "routine", "status": "pass", "loop": "lint", "date_from": "2026-01-02", "date_to": "2026-01-05"},
    {"status": "needs_approval"},
    {"q": "summary-7"},  # matches only step summaries
    {"status": "fail", "failure_kind": "transient"},
)


def _perf_records(n):
    loops = ["lint", "test", "develop", "review"]
    return [
        {
            **_rec(i % 3600, loop=loops[i % 4], status=("needs_approval" if i % 500 == 0 else "pass"), day=1 + i % 9),
            "id": f"run-{i:05d}",
            "note": f"Note {i} {'deploy' if i % 97 == 0 else 'routine'}",
            "steps": [
                {"name": f"s{j}", "type": "shell", "status": "pass", "summary": f"summary-{(i * 3 + j) % 1000}"}
                for j in range(PERF_STEPS_PER_RUN)
            ],
            **({"status": "fail", "failure_kind": "transient"} if i % 250 == 1 else {}),
        }
        for i in range(n)
    ]


def _timed_search(kw) -> float:
    t = time.perf_counter()
    res = runsearch.search_runs("p", **kw)
    dt = time.perf_counter() - t
    assert res["runs"], kw
    return dt


def _assert_queries_within_budget():
    """Budget applies to the running server (warm): the first scan after startup parses all
    JSON records (O(n), once) and is therefore run unmeasured beforehand."""
    runsearch.search_runs("p")
    for kw in _PERF_QUERIES:
        dt = statistics.median(_timed_search(kw) for _ in range(PERF_REPEATS))
        assert dt < PERF_BUDGET_S, (kw, dt)


@pytest.mark.perf
def test_sql_search_under_200ms_with_10k_runs(runs_dir, monkeypatch):
    """Indexed SELECT on the run tables: < 200 ms with 10,000 runs (ADR 0034, #277)."""
    from fabrikant.runstore_sql import encode_record

    store = sql_store()
    with store.write_tx() as conn:  # bulk seed in one transaction
        for rec in _perf_records(PERF_RUNS_SQL):
            store._save(conn, encode_record(rec, "p", rec["id"]), exists=False)
    assert len(store.load_records("p")) == PERF_RUNS_SQL
    _assert_queries_within_budget()


def test_cursor_roundtrip():
    cur = runsearch.encode_cursor("2026-01-02T03:04:05+00:00", "proj", "run-1")
    assert runsearch.decode_cursor(cur) == ("2026-01-02T03:04:05+00:00", "proj", "run-1")


def test_rows_name_the_work_item_and_the_failed_step():
    """The row carries the issue or PR (variables, else the trigger) and the failed step, never other variables."""
    failed = [
        {"name": "lint", "type": "shell", "status": "pass"},
        {"name": "test", "type": "shell", "status": "timeout"},
    ]
    both = {"issue_number": 7, "issue_title": "Fix it", "pr_number": "9", "api_token": "s3cret"}
    recs = [
        _rec(1, vars=both, status="fail", steps=failed),
        _rec(2, vars={"pr_number": "9"}, steps=failed),
        _rec(3, trigger="on_pr:#12"),
        _rec(4, trigger="cron"),
    ]
    for rec in recs:
        put_run("p", rec)
    page = runsearch.search_runs("p")
    rows = {r["id"]: (r["item"], r["failed_step"]) for r in page["runs"]}
    assert [rows[r["id"]] for r in recs] == [
        ({"kind": "issue", "number": "7", "title": "Fix it"}, "test"),
        ({"kind": "pr", "number": "9", "title": ""}, ""),  # a passed run has no failed step
        ({"kind": "pr", "number": "12", "title": ""}, ""),
        (None, ""),
    ]
    assert "s3cret" not in str(page)


def test_the_failed_step_is_the_aborting_one_not_a_tolerated_failure():
    """A `gate: false` step fails and the run goes on; the row names the later step that ended it."""
    steps = [
        {"name": "soft", "type": "shell", "status": "fail"},
        {"name": "build", "type": "shell", "status": "pass"},
        {"name": "deploy", "type": "shell", "status": "fail"},
    ]
    put_run("p", _rec(1, status="fail", steps=steps))
    assert [r["failed_step"] for r in runsearch.search_runs("p")["runs"]] == ["deploy"]
