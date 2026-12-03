"""Alert outcome log line: delivered and failed channels are reported separately."""

import pytest

from fabrikant import config, engine
from fabrikant.i18n import t
from fabrikant.steps import notify
from fabrikant.steps.notify import ChannelResult, alert_summary

DELIVERED = ChannelResult("slack:200", ok=True)
FAILED = ChannelResult("dd:500", ok=False)


def _mixed_summary() -> str:
    return (
        t("steps.notify.alerts_delivered", channels="slack:200")
        + " | "
        + t("steps.notify.alerts_failed", channels="dd:500")
    )


@pytest.mark.parametrize(
    ("code", "ok"),
    [(0, False), (199, False), (200, True), (204, True), (299, True), (300, False), (404, False), (500, False)],
)
def test_from_http_counts_only_2xx_as_delivered(code, ok):
    assert ChannelResult.from_http("hook", code) == ChannelResult(f"hook:{code}", ok=ok)


@pytest.mark.parametrize("name", ["error(prod)", "dd:500", "team:2"])
@pytest.mark.parametrize(("code", "ok"), [(200, True), (500, False)])
def test_webhook_name_does_not_affect_outcome(monkeypatch, name, code, ok):
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (code, ""))
    spec = {"notify": {"webhooks": [{"name": name, "url": "https://x"}]}}
    record = {"project": "p", "loop": "l", "status": "fail", "id": "r1"}
    assert notify._notify(spec, record) == [ChannelResult(f"{name}:{code}", ok=ok)]


def test_summary_only_delivered():
    assert alert_summary([DELIVERED]) == t("steps.notify.alerts_delivered", channels="slack:200")


def test_summary_only_failed_does_not_claim_delivery():
    assert alert_summary([FAILED]) == t("steps.notify.alerts_failed", channels="dd:500")


def test_summary_mixed_and_empty():
    assert alert_summary([FAILED, DELIVERED]) == _mixed_summary()
    assert alert_summary([]) == ""


def test_summary_keeps_duplicate_channels():
    assert alert_summary([FAILED, FAILED]) == t("steps.notify.alerts_failed", channels="dd:500, dd:500")


def test_run_log_reports_delivered_and_failed_channels(runs_dir, projects_dir, monkeypatch):
    (projects_dir / "alerted.fabrikant.yaml").write_text(
        "name: alerted\nroot: /tmp\nloops:\n  t:\n    steps:\n      - {type: shell, cmd: 'false'}\n"
    )
    monkeypatch.setattr(engine, "_notify", lambda *a, **k: [DELIVERED, FAILED])

    record = engine.run_loop("alerted", "t")

    assert _mixed_summary() in (config.RUNS_DIR / "alerted" / f"{record['id']}.log").read_text(encoding="utf-8")
