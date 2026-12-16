"""Konstanten in web/app.js, die Server-Definitionen spiegeln, bleiben mit ihnen im Gleichstand."""

import json
import re

import pytest

from fabrikant import config
from fabrikant.runmodel import FAILED_RUN_STATUSES, FAILED_STEP_STATUSES


def _web_js() -> str:
    """Alle First-Party-Skripte in der Lade-Reihenfolge von index.html (ohne vendor/)."""
    html = (config.WEB_DIR / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script src="/([^"]+)"></script>', html)
    return "\n".join((config.WEB_DIR / s).read_text(encoding="utf-8") for s in srcs if not s.startswith("vendor/"))


def _js_string_array(name: str) -> set[str]:
    src = _web_js()
    m = re.search(rf"^const {name} = (\[[^\]]*\]);", src, re.MULTILINE)
    assert m, f"{name} nicht in den web-Skripten gefunden"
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
    assert m, "GE_TRIGGER_SCHEMAS nicht in den web-Skripten gefunden"
    for trigger_type in config.TRIGGER_TYPES:
        assert re.search(rf"^\s*{re.escape(trigger_type)}:", m.group(1), re.MULTILINE), trigger_type


def test_memory_kinds_and_list_statuses_match_the_server():
    """The memory view's filters (ADR 0079) offer exactly the server's kinds and list statuses."""
    from fabrikant.memory.api import LIST_STATUSES
    from fabrikant.memory.model import KINDS

    assert _js_string_array("MEMORY_KINDS") == set(KINDS)
    assert _js_string_array("MEMORY_STATUSES") == set(LIST_STATUSES)
