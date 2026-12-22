"""Constants in web/app.js that mirror server definitions stay in step with them."""

import json
import re

import pytest

from fabrikant import config
from fabrikant.runmodel import FAILED_RUN_STATUSES, FAILED_STEP_STATUSES


def _web_js() -> str:
    """All first-party scripts in the load order of index.html (without vendor/)."""
    html = (config.WEB_DIR / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script src="/([^"]+)"></script>', html)
    return "\n".join((config.WEB_DIR / s).read_text(encoding="utf-8") for s in srcs if not s.startswith("vendor/"))


def _js_string_array(name: str) -> set[str]:
    src = _web_js()
    m = re.search(rf"^const {name} = (\[[^\]]*\]);", src, re.MULTILINE)
    assert m, f"{name} not found in the web scripts"
    return set(json.loads(m.group(1)))


@pytest.mark.parametrize(
    ("js_name", "server"),
    [("FAILED_RUN_STATUSES", FAILED_RUN_STATUSES), ("FAILED_STEP_STATUSES", FAILED_STEP_STATUSES)],
)
def test_failed_statuses_match_runmodel(js_name, server):
    assert _js_string_array(js_name) == {s.value for s in server}


def test_graph_editor_trigger_types_match_the_server():
    """The graph edit card offers every server trigger type, each with a field schema."""
    assert _js_string_array("GE_TRIGGER_TYPES") == set(config.TRIGGER_TYPES)
    src = _web_js()
    m = re.search(r"^const GE_TRIGGER_SCHEMAS = \{(.*?)^\};", src, re.MULTILINE | re.DOTALL)
    assert m, "GE_TRIGGER_SCHEMAS not found in the web scripts"
    for trigger_type in config.TRIGGER_TYPES:
        assert re.search(rf"^\s*{re.escape(trigger_type)}:", m.group(1), re.MULTILINE), trigger_type


def test_on_alert_secret_env_is_conditionally_required():
    """Graph editor: secret_env is required for push sources, optional for polled datadog."""
    src = (config.WEB_DIR / "editor-forms.js").read_text(encoding="utf-8")
    block = re.search(r"^\s*on_alert:\s*\[(.*?)^\s*\],", src, re.MULTILINE | re.DOTALL)
    assert block, "on_alert trigger schema not found"
    line = next((ln for ln in block.group(1).splitlines() if '["secret_env"' in ln), "")
    assert "requiredWhen" in line
    assert '"sentry"' in line and '"cloudwatch"' in line


def test_memory_kinds_and_list_statuses_match_the_server():
    """The memory view's filters (ADR 0079) offer exactly the server's kinds and list statuses."""
    from fabrikant.memory.api import LIST_STATUSES
    from fabrikant.memory.model import KINDS

    assert _js_string_array("MEMORY_KINDS") == set(KINDS)
    assert _js_string_array("MEMORY_STATUSES") == set(LIST_STATUSES)
