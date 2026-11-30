"""Alert outcome log line: delivered and failed channels are reported separately."""

from fabrikant.i18n import t
from fabrikant.steps.notify import alert_summary, split_delivery


def test_split_delivery():
    sent = [
        "slack:200",
        "dd:500",
        "hook:0",
        "issue#7",
        "issue#7(+)",
        "issue:error(GITHUB_TOKEN missing)",
        "issue:7(+):error(x)",
    ]
    delivered, failed = split_delivery(sent)
    assert delivered == ["slack:200", "issue#7", "issue#7(+)"]
    assert failed == ["dd:500", "hook:0", "issue:error(GITHUB_TOKEN missing)", "issue:7(+):error(x)"]


def test_summary_only_failed_does_not_claim_delivery():
    out = alert_summary(["issue:error(GITHUB_TOKEN x)"])
    assert out == t("notify.alerts_failed", channels="issue:error(GITHUB_TOKEN x)")


def test_summary_mixed_and_empty():
    out = alert_summary(["slack:200", "dd:500"])
    assert out == t("notify.alerts_delivered", channels="slack:200") + " | " + t(
        "notify.alerts_failed", channels="dd:500"
    )
    assert alert_summary([]) == ""
