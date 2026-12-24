"""on_alert with source datadog: transitions, dedup, first poll, pause, errors, validation (ADR 0045)."""

from __future__ import annotations

import http.client
import io
import json
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import fabrikant
from fabrikant import alerts, config, datadog, engine_worker, httpsafe, jsonstate, scheduler, specs, trigger_health
from fabrikant.specschema import load_schema, validate_spec

ENV = "DD_TEST_ENV"
VALUE = "not-a-real-value"  # what the env variable holds in these tests
T0 = 1_800_000_000  # first poll


def _group(name, triggered, *, status="OK", resolved=None, notified=None, nodata=None):
    """A group as `group_states=all` returns it (field names and types recorded from the real API)."""
    return {
        "name": name,
        "status": status,
        "last_triggered_ts": triggered,
        "last_notified_ts": notified or resolved or triggered,
        "last_nodata_ts": nodata,
        "last_resolved_ts": resolved,
    }


def _monitor(*groups, mid=101, mtype="log alert", **kw):
    return {
        "id": mid,
        "name": "Synthetic monitor",
        "type": mtype,
        "message": "Something is wrong",
        "tags": ["team:example", "service:shop"],
        "overall_state": "OK",
        "state": {"groups": {g["name"]: g for g in groups}},
        **kw,
    }


class FakeDatadog:
    """Answers from `data` (id → monitor or exception) and records what was asked."""

    def __init__(self, **data):
        self.data = {k.lstrip("m"): v for k, v in data.items()}
        self.asked: list[str] = []

    def monitor(self, monitor_id):
        self.asked.append(monitor_id)
        answer = self.data[monitor_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _trig(**kw):
    return {"type": "on_alert", "source": "datadog", "token_env": ENV, "monitors": [101], "poll": 0, **kw}


@pytest.fixture
def path():
    return datadog.state_path("p", "l")


def _poll(client, path, now=T0, trig=None):
    return datadog.poll(client, trig or _trig(), path, now).transitions


# ------------------------------------------------------------- transitions
@pytest.mark.parametrize(
    ("group", "mtype"),
    [("total", "log alert"), ("*", "composite"), ("service:shop,env:test", "query alert")],
    ids=["ungrouped", "composite", "multi-group"],
)
def test_alert_that_recovered_between_two_polls_starts_one_run(path, group, mtype):
    client = FakeDatadog(m101=_monitor(_group(group, T0 - 9000, resolved=T0 - 8700), mtype=mtype))
    assert _poll(client, path) == []
    client.data["101"] = _monitor(_group(group, T0 + 10, resolved=T0 + 40), mtype=mtype)
    [tr] = _poll(client, path, T0 + 60)
    assert (tr.monitor_id, tr.group, tr.triggered_at) == ("101", group, T0 + 10)
    datadog.mark_started(path, tr)
    assert _poll(client, path, T0 + 120) == []


def test_variables(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("service:cart,env:test", T0 + 10, status="Alert"), name=" A\x00 {evil} ")
    [tr] = _poll(client, path, T0 + 60, _trig(site="datadoghq.eu"))
    fingerprint = tr.variables.pop("alert_fingerprint")
    assert len(fingerprint) == alerts.FINGERPRINT_LEN
    assert tr.variables == {
        "alert_source": "datadog",
        "alert_title": "A {evil}",
        "alert_message": "Something is wrong",
        "alert_level": "Alert",
        "alert_service": "cart",
        "alert_url": "https://app.datadoghq.eu/monitors/101",
        "alert_monitor_id": "101",
        "alert_group": "service:cart,env:test",
        "alert_triggered_at": str(T0 + 10),
    }


@pytest.mark.parametrize(
    ("site", "web_host"),
    [
        ("datadoghq.com", "app.datadoghq.com"),
        ("us3.datadoghq.com", "us3.datadoghq.com"),
        ("us5.datadoghq.com", "us5.datadoghq.com"),
        ("datadoghq.eu", "app.datadoghq.eu"),
        ("ap1.datadoghq.com", "ap1.datadoghq.com"),
        ("ap2.datadoghq.com", "ap2.datadoghq.com"),
        ("uk1.datadoghq.com", "uk1.datadoghq.com"),
        ("ddog-gov.com", "app.ddog-gov.com"),
        ("us2.ddog-gov.com", "us2.ddog-gov.com"),
    ],
)
def test_every_site_maps_explicitly_to_its_web_host(site, web_host):
    assert datadog.WEB_HOSTS[site] == web_host
    assert datadog._monitor_url(site, "101") == f"https://{web_host}/monitors/101"


def test_web_hosts_cover_all_sites():
    assert set(datadog.WEB_HOSTS) == set(datadog.SITES)


def test_monitor_url_and_service_fallback(path):
    client = FakeDatadog(m101=_monitor())
    trig = _trig(site="us3.datadoghq.com")
    _poll(client, path, trig=trig)
    client.data["101"] = _monitor(_group("total", T0 + 1))
    [tr] = _poll(client, path, T0 + 60, trig)
    assert tr.variables["alert_url"] == "https://us3.datadoghq.com/monitors/101"
    assert tr.variables["alert_service"] == "shop"  # the monitor's tag


def test_text_is_capped_and_group_stays_out_of_the_trigger_string(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    group = "x:" + "$(evil)" * 1000
    client.data["101"] = _monitor(_group(group, T0 + 1), message="m" * 9000)
    [tr] = _poll(client, path, T0 + 60)
    assert max(len(v) for v in tr.variables.values()) == alerts.MAX_FIELD
    assert re.fullmatch(rf"on_alert:datadog:101:{T0 + 1}:[0-9a-f]{{12}}", tr.trigger)


def test_every_group_has_its_own_transition(path):
    client = FakeDatadog(m101=_monitor(_group("host:a", T0 - 50), _group("host:b", None)))
    _poll(client, path)
    client.data["101"] = _monitor(_group("host:a", T0 + 20), _group("host:b", T0 + 20), _group("host:c", T0 + 5))
    found = _poll(client, path, T0 + 60)
    assert [(tr.group, tr.triggered_at) for tr in found] == [
        ("host:c", T0 + 5),
        ("host:a", T0 + 20),
        ("host:b", T0 + 20),
    ]
    assert len({tr.trigger for tr in found}) == 3


def test_recovery_renotify_and_no_data_start_nothing(path):
    client = FakeDatadog(m101=_monitor(_group("total", T0 - 50, status="Alert")))
    _poll(client, path)
    for later in (
        _group("total", T0 - 50, resolved=T0 + 10),
        _group("total", T0 - 50, status="Alert", notified=T0 + 20),
        _group("total", T0 - 50, status="No Data", nodata=T0 + 30),
    ):
        client.data["101"] = _monitor(later)
        assert _poll(client, path, T0 + 60) == []


def test_warn_transition_counts(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("total", T0 + 10, status="Warn"))
    assert [tr.variables["alert_level"] for tr in _poll(client, path, T0 + 60)] == ["Warn"]


def test_second_trigger_while_the_first_waits_replaces_the_older_pending(path):
    """A rejected start is repeated, but a newer trigger of the same group replaces the older waiting one (no burst)."""
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("total", T0 + 10))
    _poll(client, path, T0 + 60)
    client.data["101"] = _monitor(_group("total", T0 + 70))
    assert [tr.triggered_at for tr in _poll(client, path, T0 + 120)] == [T0 + 70]


def test_loaded_pending_keeps_the_newest_transition_per_group(path):
    pending = [
        datadog.Transition("101", "g", T0 + 10, {"alert_group": "g"}).to_state(),
        datadog.Transition("101", "g", T0 + 20, {"alert_group": "g"}).to_state(),
        datadog.Transition("101", "h", T0 + 15, {"alert_group": "h"}).to_state(),
    ]
    jsonstate.save(
        path,
        {"monitors": {"101": {"since": T0, "groups": {"g": T0 + 20, "h": T0 + 15}, "pending": pending}}},
    )
    found = _poll(FakeDatadog(m101=_monitor()), path, T0 + 60)
    assert [(tr.group, tr.triggered_at) for tr in found] == [("h", T0 + 15), ("g", T0 + 20)]
    assert jsonstate.load(path)["monitors"]["101"]["pending"] == [
        found[0].to_state(),
        found[1].to_state(),
    ]


def test_pending_remains_per_group(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("host:a", T0 + 10), _group("host:b", T0 + 20))
    _poll(client, path, T0 + 60)
    client.data["101"] = _monitor(_group("host:a", T0 + 70), _group("host:b", T0 + 20))
    assert [(tr.group, tr.triggered_at) for tr in _poll(client, path, T0 + 120)] == [
        ("host:b", T0 + 20),
        ("host:a", T0 + 70),
    ]


# ------------------------------------------------------ first poll, state
def test_first_poll_starts_nothing_even_for_a_firing_alert(path):
    client = FakeDatadog(m101=_monitor(_group("total", T0 - 5, status="Alert")))
    assert _poll(client, path) == []
    assert _poll(client, path, T0 + 60) == []


def test_unknown_group_with_an_old_trigger_is_ignored(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("host:late", T0 - 100))
    assert _poll(client, path, T0 + 60) == []


def test_monitor_added_later_gets_its_own_baseline(path):
    client = FakeDatadog(m101=_monitor(), m102=_monitor(_group("*", T0 + 5), mid=102))
    _poll(client, path)
    assert _poll(client, path, T0 + 60, _trig(monitors=[101, "102"])) == []
    assert _poll(client, path, T0 + 90) == []  # removed again: its state is dropped
    assert list(jsonstate.load(path)["monitors"]) == ["101"]


def test_group_that_vanishes_and_returns_is_not_repeated(path):
    client = FakeDatadog(m101=_monitor(_group("host:a", T0 - 50)))
    _poll(client, path)
    seen = _monitor(_group("host:a", T0 + 10))
    client.data["101"] = seen
    [tr] = _poll(client, path, T0 + 60)
    datadog.mark_started(path, tr)
    client.data["101"] = _monitor()
    assert _poll(client, path, T0 + 120) == []
    client.data["101"] = seen
    assert _poll(client, path, T0 + 180) == []


def test_remembered_groups_are_bounded_without_repeats(path, monkeypatch):
    monkeypatch.setattr(datadog, "GROUPS_MAX", 2)
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(*(_group(f"host:{i}", T0 + i) for i in range(1, 5)))
    for tr in (found := _poll(client, path, T0 + 60)):
        datadog.mark_started(path, tr)
    assert len(found) == 4
    assert len(jsonstate.load(path)["monitors"]["101"]["groups"]) == 2
    assert _poll(client, path, T0 + 120) == []


@pytest.mark.parametrize(
    "stored",
    [
        "{",
        "[]",
        '{"monitors": []}',
        '{"monitors": {"101": 1}}',
        '{"monitors": {"101": {"since": true}}}',
    ],
)
def test_broken_state_is_a_first_poll(path, stored):
    path.parent.mkdir(parents=True)
    path.write_text(stored)
    assert _poll(FakeDatadog(m101=_monitor(_group("total", T0 - 5))), path) == []
    assert jsonstate.load(path)["monitors"]["101"]["groups"] == {"total": T0 - 5}


def test_broken_pending_entries_are_dropped(path):
    entry = {"since": T0, "groups": [], "pending": [1, {"group": 1}, {"group": "g", "triggered_at": 5}]}
    jsonstate.save(path, {"monitors": {"101": entry}})
    assert _poll(FakeDatadog(m101=_monitor()), path, T0 + 60) == []


@pytest.mark.parametrize("payload", [{}, {"state": None}, {"state": {"groups": [1]}}, {"state": {"groups": {"a": 1}}}])
def test_monitor_without_usable_groups(path, payload):
    client = FakeDatadog(m101=payload)
    assert _poll(client, path) == [] and _poll(client, path, T0 + 60) == []


@pytest.mark.parametrize("value", [None, True, "1800000100", -1, 0, float("inf"), float("nan")])
def test_invalid_timestamps_are_ignored(path, value):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("total", value))
    assert _poll(client, path, T0 + 60) == []


def test_mark_started_during_the_requests_is_not_lost(path):
    client = FakeDatadog(m101=_monitor())
    _poll(client, path)
    client.data["101"] = _monitor(_group("total", T0 + 10))
    [tr] = _poll(client, path, T0 + 60)

    class Racing(FakeDatadog):
        def monitor(self, monitor_id):
            datadog.mark_started(path, tr)
            return super().monitor(monitor_id)

    assert _poll(Racing(m101=client.data["101"]), path, T0 + 120) == []


# ----------------------------------------------------------------- errors
@pytest.mark.parametrize("error", [datadog.DatadogError("HTTP 429", 429), datadog.DatadogError("IncompleteRead")])
def test_failed_poll_is_caught_up_and_does_not_stop_other_monitors(path, error):
    trig = _trig(monitors=[101, 102])
    client = FakeDatadog(m101=_monitor(), m102=_monitor(mid=102))
    _poll(client, path, trig=trig)
    client.data = {"101": error, "102": _monitor(_group("total", T0 + 20), mid=102)}
    result = datadog.poll(client, trig, path, T0 + 60)
    assert [tr.monitor_id for tr in result.transitions] == ["102"]
    assert result.refused is None and result.succeeded
    client.data["101"] = _monitor(_group("total", T0 + 10, resolved=T0 + 30))
    assert {tr.monitor_id for tr in _poll(client, path, T0 + 120, trig)} == {"101", "102"}


def test_poll_budget_continues_with_the_next_monitor(path, monkeypatch):
    trig = _trig(monitors=[101, 102, 103])
    clock = iter([0, 0, 5, 30, 40, 41, 42, 43])
    monkeypatch.setattr(datadog.time, "monotonic", lambda: next(clock))
    client = FakeDatadog(m101=_monitor(), m102=_monitor(), m103=_monitor())
    _poll(client, path, trig=trig)
    assert client.asked == ["101", "102"]
    _poll(client, path, trig=trig)
    assert client.asked[2:] == ["103", "101", "102"]


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_api_client_request(monkeypatch):
    seen = []

    def fake_open(req, timeout):
        seen.append(req)
        return _Resp(b'{"id": 101}')

    monkeypatch.setattr(httpsafe, "urlopen_no_redirect", fake_open)
    assert datadog.ApiClient(VALUE, "datadoghq.eu").monitor("101") == {"id": 101}
    assert seen[0].full_url == "https://api.datadoghq.eu/api/v1/monitor/101?group_states=all"
    assert seen[0].get_header("Authorization") == f"Bearer {VALUE}"


def _http_error(code):
    return urllib.error.HTTPError("https://x", code, "m", Message(), io.BytesIO(b"response body"))


@pytest.mark.parametrize(
    ("error", "text", "refused"),
    [
        (_http_error(401), "HTTP 401", True),
        (_http_error(403), "HTTP 403", True),
        (_http_error(429), "HTTP 429", False),
        (_http_error(503), "HTTP 503", False),
        (urllib.error.URLError("detail"), "URLError", False),
        (TimeoutError("detail"), "TimeoutError", False),
        (http.client.IncompleteRead(b"response body"), "IncompleteRead", False),
    ],
)
def test_api_client_errors_name_no_details(monkeypatch, error, text, refused):
    def fail(req, timeout):
        raise error

    monkeypatch.setattr(httpsafe, "urlopen_no_redirect", fail)
    with pytest.raises(datadog.DatadogError) as e:
        datadog.ApiClient(VALUE, "datadoghq.com").monitor("101")
    assert str(e.value) == text and e.value.refused is refused


@pytest.mark.parametrize("body", [b"{", b"[]", b"\xff"])
def test_api_client_rejects_other_bodies(monkeypatch, body):
    monkeypatch.setattr(httpsafe, "urlopen_no_redirect", lambda req, timeout: _Resp(body))
    with pytest.raises(datadog.DatadogError):
        datadog.ApiClient(VALUE, "datadoghq.com").monitor("101")


def test_api_client_refuses_other_hosts():
    with pytest.raises(ValueError, match="site"):
        datadog.ApiClient(VALUE, "datadoghq.com.example.org")


class _Handler(BaseHTTPRequestHandler):
    """`/cut` closes the connection mid-body."""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "1000")
        self.end_headers()
        self.wfile.write(b'{"id": ')

    def log_message(self, format, *args):
        """Quiet."""


@pytest.fixture
def local_server(monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_response_cut_off_mid_body(local_server, monkeypatch):
    real = httpsafe.urlopen_no_redirect
    cut = urllib.request.Request(f"{local_server}/cut")
    monkeypatch.setattr(httpsafe, "urlopen_no_redirect", lambda req, timeout: real(cut, timeout))
    with pytest.raises(datadog.DatadogError, match="IncompleteRead"):
        datadog.ApiClient(VALUE, "datadoghq.com").monitor("101")


# -------------------------------------------------------------- scheduler
class _Sched(scheduler.Scheduler):
    """Real scheduler (not started) with a short call for `_check_datadog`."""

    def check(self, client=None, spec=None, **kw):
        self._check_datadog("p", "l", spec or {}, _trig(**kw), client)


@pytest.fixture
def runs(monkeypatch):
    """Records run starts; the clock starts at T0."""
    fired: list[tuple[str, dict]] = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw)))
    monkeypatch.setattr(scheduler.time, "time", lambda: float(T0))
    return fired


def _fired_client():
    """A client whose baseline is polled and whose monitor then triggered."""
    client = FakeDatadog(m101=_monitor(_group("total", T0 - 50)))
    _Sched().check(client)
    client.data["101"] = _monitor(_group("total", T0 + 10, resolved=T0 + 20))
    return client


def test_scheduler_starts_one_run_per_transition(runs):
    client = _fired_client()
    _Sched().check(client)
    [(trigger, kw)] = runs
    assert trigger.startswith(f"on_alert:datadog:101:{T0 + 10}:")
    assert kw["initial_vars"]["alert_triggered_at"] == str(T0 + 10)
    kw["on_claimed"]()
    _Sched().check(client)  # new scheduler = restart
    assert len(runs) == 1


def test_scheduler_repeats_a_rejected_start(runs):
    client = _fired_client()
    _Sched().check(client)
    _Sched().check(client)  # never claimed, e.g. over max_parallel or a restart
    assert len(runs) == 2 and runs[0][0] == runs[1][0]


def test_scheduler_skips_queued_and_running_transitions(runs, monkeypatch):
    client = _fired_client()
    monkeypatch.setattr(scheduler, "inflight_trigger_event", lambda *a: threading.Event())
    _Sched().check(client)
    assert runs == []
    monkeypatch.setattr(scheduler, "inflight_trigger_event", lambda *a: None)
    _Sched().check(client)
    assert len(runs) == 1


@pytest.mark.parametrize("dispatcher", [False, True])
def test_transition_with_a_run_record_is_marked_started(runs, monkeypatch, dispatcher):
    """A crash between the claim and the state file leaves the transition pending: the record decides."""
    client = _fired_client()
    _Sched().check(client)
    asked = []
    monkeypatch.setattr(config, "execution_is_dispatcher", lambda: dispatcher)
    monkeypatch.setattr(scheduler, "loop_run_triggers", lambda n, ln, st: asked.append(st) or {runs[0][0]})
    _Sched().check(client)
    assert len(runs) == 1
    assert jsonstate.load(datadog.state_path("p", "l"))["monitors"]["101"]["pending"] == []
    assert asked[0] is None if dispatcher else "queued" not in asked[0]


def test_scheduler_poll_interval(runs):
    client = FakeDatadog(m101=_monitor())
    sched = _Sched()
    sched.check(client, poll=60)
    sched.check(client, poll=60)
    assert client.asked == ["101"]


def test_missing_token_degrades(runs, monkeypatch, logs):
    monkeypatch.delenv(ENV, raising=False)
    _Sched().check()
    [entry] = trigger_health.entries("p")
    assert (entry.trigger, entry.repo, entry.status) == ("on_alert", f"datadoghq.com ({ENV})", 401)


def test_refused_token_degrades_until_a_poll_succeeds(runs, monkeypatch, logs):
    monkeypatch.setenv(ENV, VALUE)
    answers = iter([_http_error(403), _http_error(503), None])

    def fake_open(req, timeout):
        if error := next(answers):
            raise error
        return _Resp(json.dumps(_monitor()).encode())

    monkeypatch.setattr(httpsafe, "urlopen_no_redirect", fake_open)
    sched = _Sched()
    sched.check()
    assert trigger_health.entries("p")[0].status == 403
    sched.check()  # a transient error neither clears nor sets the outage
    assert trigger_health.is_degraded("p")
    sched.check()
    assert not trigger_health.is_degraded("p")
    assert VALUE not in logs() and "response body" not in logs()


def test_unexpected_poll_error_is_logged_without_details(runs, monkeypatch, logs):
    monkeypatch.setattr(datadog, "poll", lambda *a: (_ for _ in ()).throw(RuntimeError(VALUE)))
    _Sched().check(FakeDatadog())
    assert "RuntimeError" in logs() and VALUE not in logs() and runs == []


def _spec(trig=None):
    return {"loops": {"l": {"triggers": [trig or _trig()]}}}


@pytest.mark.parametrize("state", ["paused", "disabled"])
def test_resume_after_a_pause_starts_no_burst(runs, monkeypatch, state):
    client = _fired_client()
    _Sched().check(client)  # pending, its run never started
    sched = _Sched()
    monkeypatch.setattr(scheduler.pause, "effective_state", lambda *a: state)
    assert sched._active_loops("p", _spec()) == []
    assert not datadog.state_path("p", "l").exists()
    client.data["101"] = _monitor(_group("total", T0 + 500), _group("host:b", T0 + 510))
    monkeypatch.setattr(scheduler.pause, "effective_state", lambda *a: "active")
    monkeypatch.setattr(scheduler.time, "time", lambda: T0 + 600.0)
    sched.check(client)
    runs[0][1]["on_claimed"]()  # late claim of a run queued before the pause
    client.data["101"] = _monitor(_group("total", T0 + 700), _group("host:b", T0 + 510))
    sched.check(client)
    assert [t.split(":")[3] for t, _ in runs] == [str(T0 + 10), str(T0 + 700)]


def test_mark_started_without_state_is_harmless(runs, path):
    client = _fired_client()
    _Sched().check(client)
    datadog.forget(path)
    runs[0][1]["on_claimed"]()
    assert not path.exists()


def test_process_wide_pause_keeps_the_state(runs, monkeypatch):
    client = _fired_client()
    monkeypatch.setattr(config, "triggers_paused", lambda: True)
    assert _Sched()._active_loops("p", _spec()) == []
    monkeypatch.setattr(config, "triggers_paused", lambda: False)
    _Sched().check(client)
    assert len(runs) == 1


def test_failed_reset_does_not_stop_the_tick(monkeypatch, logs):
    def fail(path):
        raise PermissionError("details")

    monkeypatch.setattr(datadog, "forget", fail)
    monkeypatch.setattr(scheduler.pause, "effective_state", lambda *a: "paused")
    assert _Sched()._active_loops("p", _spec()) == []
    assert "PermissionError" in logs()


def test_poll_dispatch_only_takes_datadog(monkeypatch):
    seen = []
    monkeypatch.setattr(scheduler.Scheduler, "_check_datadog", lambda self, n, ln, spec, trig: seen.append(trig))
    push = {"type": "on_alert", "source": "sentry", "secret_env": "S"}
    for trig in (_trig(), push):
        _Sched()._poll(scheduler._PollJob("p", {}, "l", 0, trig), datetime.now())
    assert seen == [_trig()]


def test_trigger_string_is_a_one_off_scheduler_trigger():
    trigger = datadog.Transition("101", "total", T0, {}).trigger
    assert engine_worker._is_once_trigger(trigger) and engine_worker._is_trigger_origin(trigger)
    assert not engine_worker._is_trigger_origin("on_alert")  # push alerts keep their path


# ------------------------------------------------------------- validation
def test_valid_triggers():
    assert datadog.validate_trigger(_trig(site="datadoghq.eu", monitors=[101, "102"]), "w") == []


@pytest.mark.parametrize(
    ("change", "n"),
    [
        ({"token_env": ""}, 1),
        ({"token": "x"}, 1),
        ({"monitors": []}, 1),
        ({"monitors": "101"}, 1),
        ({"monitors": [True]}, 1),
        ({"monitors": [0]}, 1),
        ({"monitors": ["1/../2"]}, 1),
        ({"site": "example.org"}, 1),
        ({"secret_env": "S", "replay_protection": True}, 1),
    ],
)
def test_invalid_triggers(change, n):
    assert len(datadog.validate_trigger(_trig(**change), "w")) == n


def _load(projects_dir, tmp_path, *triggers):
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "loops": {"l": {"triggers": list(triggers), "steps": [{"type": "shell", "cmd": "true"}]}},
    }
    (projects_dir / "p.fabrikant.yaml").write_text(json.dumps(spec))
    return str(specs.load_projects()["p"].get("_error") or "")


def test_spec_accepts_the_trigger(projects_dir, tmp_path):
    assert not _load(projects_dir, tmp_path, _trig(site="datadoghq.eu", poll="60"))


def test_spec_rejects_two_datadog_triggers_in_a_loop(projects_dir, tmp_path):
    assert "source datadog" in _load(projects_dir, tmp_path, _trig(), _trig(monitors=[102]))


def test_spec_rejects_a_bad_poll(projects_dir, tmp_path):
    assert "poll" in _load(projects_dir, tmp_path, _trig(poll=-1))


def test_spec_dispatches_to_the_datadog_validator(projects_dir, tmp_path):
    assert "site" in _load(projects_dir, tmp_path, _trig(site="example.org"))


@pytest.mark.parametrize(
    "extra",
    [{"poll": 60}, {"token_env": "T"}, {"monitors": [1]}, {"site": "datadoghq.com"}],
)
def test_spec_rejects_polling_keys_on_push_sources(projects_dir, tmp_path, extra):
    trig = {"type": "on_alert", "source": "sentry", "secret_env": "S", **extra}
    assert next(iter(extra)) in _load(projects_dir, tmp_path, trig)


@pytest.mark.parametrize(
    ("trig", "missing"),
    [
        ({"source": "datadog", "monitors": [1]}, "token_env"),
        ({"source": "datadog", "token_env": "T"}, "monitors"),
        ({"source": "sentry"}, "secret_env"),
        ({"source": "cloudwatch", "token_env": "T", "monitors": [1]}, "secret_env"),
    ],
)
def test_schema_requires_the_keys_of_the_source(trig, missing):
    spec = {"name": "p", "root": "/x", "loops": {"l": {"steps": [{"type": "shell", "cmd": "true"}]}}}
    spec["loops"]["l"]["triggers"] = [{"type": "on_alert", **trig}]
    [error] = validate_spec(spec)
    assert missing in error


def test_sites_agree_in_schema_and_editor():
    assert tuple(load_schema()["$defs"]["trigger"]["properties"]["site"]["enum"]) == datadog.SITES
    editor = (Path(fabrikant.__file__).parent / "web" / "editor-forms.js").read_text()
    assert ", ".join(f'"{site}"' for site in datadog.SITES) in editor


def test_alert_route_ignores_the_polled_source():
    push = {"type": "on_alert", "source": "sentry", "secret_env": "S"}
    assert alerts.find_trigger({"loops": {"l": {"triggers": [_trig()]}}}, "l") is None
    assert alerts.find_trigger({"loops": {"l": {"triggers": [_trig(), push]}}}, "l") is push
