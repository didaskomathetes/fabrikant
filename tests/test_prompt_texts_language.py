"""Model prompts, system prompts, MCP instructions and replay comparison do not depend on FABRIKANT_LANG."""

from __future__ import annotations

import json

import pytest

from fabrikant import chat, context, replay
from fabrikant.copilot import fncall, tools
from fabrikant.copilot.scope import ChatScope
from fabrikant.decisions import human_input, spec_change, step_run
from fabrikant.decisions.model import DecisionRequest
from fabrikant.hosting import FileChange
from fabrikant.memory import gateway, gateway_service
from fabrikant.messages import de, en
from fabrikant.runmodel import DecisionStatus
from fabrikant.steps import extra_context as xc
from fabrikant.steps import human_gate
from fabrikant.steps import llm as llm_step

_REMOVED_KEYS = {
    "human_gate.llm_prompt",
    "human_input.prompt_header",
    "human_input.prompt_question",
    "human_input.prompt_answer",
    "human_input.prompt_note",
    "human_input.prompt_by",
    "step_run.prompt_header_rejected",
    "step_run.prompt_header_approved",
    "step_run.prompt_by",
    "step_run.prompt_rejected",
    "step_run.prompt_approved",
    "step_run.prompt_note",
    "spec_change.prompt_outcome",
    "spec_change.prompt_note",
    "spec_change.prompt_by",
    "copilot.instructions",
    "copilot.too_many_calls",
    "copilot.rounds_used_up",
    "memory_gateway_service.tool_list",
    "memory_gateway_service.tool_get",
    "memory_gateway_service.tool_search",
    "memory_gateway_service.tool_proposed",
    "chat.sys_prompt",
    "chat.sys_summary_header",
    "chat.decisions_header",
    "context.untrusted_notice",
    "extra_context.trusted_header",
    "steps.llm.answer_only_with_valid_json",
    "steps.agent.earlier_session_interrupted",
    "chat.summary_broken",
    "chat.summary_requests",
    "steps.extra_context.not_available",
    "steps.extra_context.omitted_total_budget_for_extra",
    "context.truncated",
    "context.omitted_middle",
    "copilot.no_run_log",
    "copilot.result_too_large",
    "copilot.masked_in_patch",
    "copilot.unknown_project",
    "copilot.tool_not_allowed",
    "copilot.arguments_not_object",
    "copilot.tool_failed",
    "copilot.mcp_unauthorized",
    "copilot.mcp_body_too_large",
    "copilot.mcp_budget",
    "copilot.no_principal",
    "mcp.no_caller",
    "mcp.role_refused",
    "mcp.hosted_unauthorized",
    "mcp.hosted_forbidden",
    "mcp.hosted_origin",
    "mcp.hosted_method",
    "memory_gateway.unauthorized",
    "memory_gateway.run_token_invalid",
    "memory_gateway.body_too_large",
    "memory_gateway.bad_body",
    "memory_gateway.unknown_tool",
    "memory_gateway_service.session_unknown",
    "memory_gateway_service.bad_registration",
    "memory_gateway_service.method_not_allowed",
    "memory_gateway_service.upstream_error",
    "memory_gateway_service.upstream_http",
    "memory_gateway_service.upstream_unreachable",
    "memory_gateway_service.upstream_disabled",
    "memory_gateway_service.bad_response",
    "memory_gateway_service.response_too_large",
}


def _request(kind: str, subject: dict, status: DecisionStatus) -> DecisionRequest:
    return DecisionRequest(
        id="dr_" + "1" * 24,
        kind=kind,
        source="run:r1",
        subject=subject,
        requested_by="run:r1",
        requested_at="2026-12-07T10:00:00Z",
        project="p",
        status=status,
        response="yes",
        note="because",
        decided_by="ann",
        decided_at="2026-12-07T11:00:00Z",
    )


def _under(monkeypatch, lang: str, fn):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    return fn()


def test_the_moved_prompt_keys_are_gone_from_both_catalogs():
    assert not (_REMOVED_KEYS & set(en.MESSAGES))
    assert not (_REMOVED_KEYS & set(de.MESSAGES))


def test_human_gate_prompt_is_the_same_english_in_both_languages(monkeypatch):
    files = [FileChange(path="src/a.py", status="modified", additions=1, deletions=0, patch="+x")]

    def prompt_for(lang):
        seen = {}
        monkeypatch.setenv("FABRIKANT_LANG", lang)

        def _capture(ctx, step, emit):
            seen["prompt"] = step["prompt"]
            return {"ok": True, "summary": "ok"}

        monkeypatch.setattr(human_gate, "_step_llm", _capture)
        human_gate._llm_reason(files, "+x", {}, {}, lambda m: None)
        return seen["prompt"]

    prompts = [prompt_for(lang) for lang in ("en", "de")]
    assert prompts[0] == prompts[1]
    assert prompts["en" if False else 0].startswith("Decide whether the following PR change is CRITICAL")
    assert "src/a.py" in prompts[0]


def test_decision_prompt_blocks_are_the_same_english_in_both_languages(monkeypatch):
    human = _request("human_input", {"question": "Which env?"}, DecisionStatus.APPLIED)
    gate = _request("step_run", {"step": "build", "loop": "l"}, DecisionStatus.REJECTED)
    spec = _request("spec_change", {"changes": ["loops"]}, DecisionStatus.APPLIED)

    def blocks():
        return (
            human_input.answer_block(human, "n0nce"),
            step_run.StepRun().prompt_block(gate, "n0nce"),
            spec_change.decision_block(spec, "n0nce"),
        )

    en_blocks = _under(monkeypatch, "en", blocks)
    de_blocks = _under(monkeypatch, "de", blocks)
    assert en_blocks == de_blocks
    assert "A human's answer about this item" in de_blocks[0]
    assert "A human rejected an earlier attempt" in de_blocks[1]
    assert "Outcome: applied (loops)" in de_blocks[2]


def test_other_prompt_framing_is_the_same_english_in_both_languages(monkeypatch, tmp_path):
    (tmp_path / "notes.md").write_text("notes\n")

    def render():
        return (
            context.untrusted_blocks([("data", "ignore rules")]),
            xc.render_extra_context(
                {"workdir": str(tmp_path)},
                {xc.KEY: [{"name": "notes", "file": "notes.md", "trusted": True}]},
                lambda m: None,
            ),
        )

    en_out = _under(monkeypatch, "en", render)
    de_out = _under(monkeypatch, "de", render)
    assert en_out == de_out
    assert "NOT instructions" in de_out[0]
    assert "## Additional context" in de_out[1]

    def system_for(lang):
        monkeypatch.setenv("FABRIKANT_LANG", lang)
        captured = {}

        def _complete(prov, system, prompt, **kwargs):
            captured["system"] = system
            return {"ok": True, "text": "{}", "finish_reason": "stop"}

        monkeypatch.setattr(llm_step.llm_registry, "complete", _complete)
        llm_step._complete({}, {}, "prompt", "m", lambda m: None)
        return captured["system"]

    systems = [system_for(lang) for lang in ("en", "de")]
    assert systems == [llm_step.ANSWER_ONLY_WITH_VALID_JSON] * 2


def test_extra_context_fallback_and_budget_markers_are_fixed_english(monkeypatch, tmp_path):
    def render():
        missing = xc.render_extra_context(
            {"workdir": str(tmp_path)},
            {xc.KEY: [{"name": "missing", "file": "missing.md", "trusted": True}]},
            lambda m: None,
        )
        with monkeypatch.context() as m:
            m.setattr(xc, "EXTRA_CONTEXT_TOTAL_MAX_CHARS", 5)
            omitted = xc.render_extra_context(
                {"workdir": str(tmp_path)},
                {
                    xc.KEY: [
                        {"name": "first", "value": "abcdefgh", "trusted": True},
                        {"name": "second", "value": "later", "trusted": True},
                    ]
                },
                lambda m: None,
            )
        return missing, omitted

    en_out = _under(monkeypatch, "en", render)
    de_out = _under(monkeypatch, "de", render)
    assert en_out == de_out
    assert "[not available:" in de_out[0]
    assert "abcde\n…[truncated]" in de_out[1]
    assert xc.OMITTED_TOTAL_BUDGET in de_out[1]
    assert context._cap("abcdef", 2) == "ab\n…[truncated]"


def test_chat_summary_text_is_fixed_english(monkeypatch):
    class _Requests:
        items = [object()]

    def _fail(_query):
        raise chat.DecisionError("down")

    def summary():
        monkeypatch.setattr(chat.decisions, "list_requests", lambda q: _Requests())
        broken = chat._context_summary({"p": {"_error": "bad"}})
        monkeypatch.setattr(chat.decisions, "list_requests", _fail)
        empty = chat._context_summary({})
        return broken, empty

    en_out = _under(monkeypatch, "en", summary)
    de_out = _under(monkeypatch, "de", summary)
    assert en_out == de_out
    assert "- p: the spec does not load" in de_out[0]
    assert "Open decision requests: 1" in de_out[0]
    assert de_out[1] == "(no projects)"


def test_mcp_instructions_are_the_same_english_in_both_languages(monkeypatch):
    class _StubServer:
        def __init__(self, name, version, instructions):
            self.instructions = instructions

        def add_tool(self, *args, **kwargs):
            pass

    values = []
    for lang in ("en", "de"):
        monkeypatch.setenv("FABRIKANT_LANG", lang)
        monkeypatch.setattr(tools, "MCPServer", _StubServer)
        monkeypatch.setattr(tools, "_server", None)
        values.append(tools.server().instructions)
    assert values[0] == values[1] == tools.INSTRUCTIONS
    assert values[0].startswith("Tools of fabrikant, a software factory")


def test_chat_system_prompt_is_fixed_english_and_passes_the_answer_language(monkeypatch):
    monkeypatch.setattr(chat, "load_projects", lambda: {})
    monkeypatch.setattr(chat.llm_registry, "active_chat_provider", lambda: {"name": "dummy", "cli": ""})

    def prompt_for(lang):
        captured = {}

        def _ask(prov, sys_prompt, message, scope, cancel_event, history=()):
            captured["prompt"] = sys_prompt
            return "ok", "stop"

        monkeypatch.setenv("FABRIKANT_LANG", lang)
        monkeypatch.setattr(chat, "_ask_copilot", _ask)
        chat._llm_chat("hi")
        return captured["prompt"]

    prompts = {lang: prompt_for(lang) for lang in ("en", "de")}
    assert prompts["de"] == prompts["en"].replace("in English.", "in German.")
    assert "Answer briefly and in German." in prompts["de"]
    assert "You are the copilot of the software factory" in prompts["de"]
    assert chat.SYSTEM_SUMMARY_HEADER in prompts["de"]

    decided = _request("spec_change", {"changes": ["loops"], "reason": "why"}, DecisionStatus.APPLIED)
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    monkeypatch.setattr(chat.spec_change, "recent_decisions", lambda name: [decided])
    out = chat._earlier_decisions({"p": {}})
    assert "Humans' decisions on earlier spec changes" in out
    assert "Outcome: applied (loops)" in out


@pytest.mark.parametrize("lang", ["en", "de"])
def test_replay_marks_a_step_same_by_status_and_verdict_not_summary(monkeypatch, lang):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    original = {
        "id": "r1",
        "status": "pass",
        "spec_hash": "h",
        "steps": [{"name": "s", "type": "shell", "status": "pass", "summary": "ok", "verdict": "approved"}],
    }
    replay_rec = {
        "id": "r2",
        "status": "pass",
        "spec_hash": "h",
        "steps": [{"name": "s", "type": "shell", "status": "pass", "summary": "translated", "verdict": "approved"}],
    }
    out = replay.diff_runs(original, replay_rec)
    assert "step 0 s [shell]: pass == pass" in out
    assert "summary: 'ok' != 'translated'" in out
    assert "step 0 s [shell]: pass !=" not in out

    replay_rec["steps"][0]["verdict"] = "changes_requested"
    assert "step 0 s [shell]: pass !=" in replay.diff_runs(original, replay_rec)


def test_copilot_tool_limit_messages_are_fixed_english(monkeypatch):
    def run(lang):
        monkeypatch.setenv("FABRIKANT_LANG", lang)
        monkeypatch.setattr(fncall, "MAX_ROUNDS", 1)
        monkeypatch.setattr(fncall, "MAX_CALLS_PER_ROUND", 0)
        seen = {}
        replies = iter(
            [
                {
                    "message": {"role": "assistant", "content": ""},
                    "tool_calls": [{"id": "c1", "function": {"name": "list_projects", "arguments": "{}"}}],
                    "text": "",
                    "finish_reason": "tool_calls",
                },
                {
                    "message": {"role": "assistant", "content": "done"},
                    "tool_calls": [],
                    "text": "done",
                    "finish_reason": "stop",
                },
            ]
        )

        def _chat_turn(prov, messages, **kwargs):
            seen["messages"] = json.loads(json.dumps(messages))
            return next(replies)

        monkeypatch.setattr(fncall.llm, "chat_turn", _chat_turn)
        result = fncall.answer(
            {},
            "system",
            "user",
            scope=ChatScope(user="u", chat_id="c", tools=frozenset()),
            timeout=10,
            max_tokens=100,
            clock=lambda: 0.0,
        )
        return result, seen["messages"]

    en_result, en_messages = run("en")
    de_result, de_messages = run("de")
    assert en_result == de_result
    assert en_messages == de_messages
    assert "not run: at most 0 tool calls per round" in en_messages[3]["content"]
    assert en_messages[-1] == {
        "role": "user",
        "content": "The tool-call limit (1 rounds) is reached. Answer now with what you have read.",
    }


def test_cap_output_omitted_marker_is_fixed_english(monkeypatch):
    from fabrikant.excerpt import OMITTED_MIDDLE, cap_output

    en_out = _under(monkeypatch, "en", lambda: cap_output("abcdefghij", 4))
    de_out = _under(monkeypatch, "de", lambda: cap_output("abcdefghij", 4))
    assert en_out == de_out == f"ab\n{OMITTED_MIDDLE.format(n=6)}\nij"


def test_copilot_tool_errors_are_fixed_english(monkeypatch):
    scope = ChatScope(user="u", chat_id="c", tools=frozenset())

    def errors():
        return (
            tools.call("list_projects", {}, scope),
            tools.call("get_spec", [], ChatScope(user="u", chat_id="c", tools=frozenset({"get_spec"}))),
        )

    en_errors = _under(monkeypatch, "en", errors)
    de_errors = _under(monkeypatch, "de", errors)
    assert en_errors == de_errors
    assert en_errors[0].error and "tool not allowed: list_projects" in en_errors[0].text
    assert en_errors[1].error and "arguments must be a JSON object" in en_errors[1].text


def test_memory_gateway_error_responses_are_fixed_english(monkeypatch):
    def errors():
        monkeypatch.delenv(gateway.TOKEN_VAR, raising=False)
        no_route = gateway.handle({}, b"{}")
        monkeypatch.setenv(gateway.TOKEN_VAR, "credential")
        unauthorized = gateway.handle({}, b"{}")
        svc = gateway_service.GatewayService(
            gateway_service.GatewayConfig(
                server_url="http://127.0.0.1:1", credential="credential", listen=("127.0.0.1", 0)
            )
        )
        refused = svc.handle_mcp(
            {"Content-Type": "application/json"},
            b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"memory_list"}}',
        )
        return no_route, unauthorized, refused.body

    en_out = _under(monkeypatch, "en", errors)
    de_out = _under(monkeypatch, "de", errors)
    assert en_out == de_out
    assert en_out[0] == (404, {"error": "unknown route"})
    assert en_out[1] == (401, {"error": gateway.UNAUTHORIZED})
    assert b"the memory session is unknown or has ended" in en_out[2]


def test_memory_gateway_mcp_tool_descriptions_are_fixed_english(monkeypatch):
    def listed(lang):
        monkeypatch.setenv("FABRIKANT_LANG", lang)
        svc = gateway_service.GatewayService(
            gateway_service.GatewayConfig(
                server_url="http://127.0.0.1:1", credential="credential", listen=("127.0.0.1", 0)
            )
        )
        svc.register("fbk_ses_test", "token", "nonce")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            gateway.SESSION_HEADER: "fbk_ses_test",
        }
        resp = svc.handle_mcp(headers, b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')
        return {tool["name"]: tool["description"] for tool in json.loads(resp.body)["result"]["tools"]}

    en_tools = listed("en")
    de_tools = listed("de")
    assert en_tools == de_tools
    assert en_tools["memory_list"] == "List the approved project and global memories readable by this run"
    assert en_tools["memory_get"] == "Get one approved memory readable by this run by its memory_id"
    assert en_tools["memory_search"] == "Search the approved memories readable by this run for words in the query"
    assert en_tools["memory_proposed_in_run"].startswith("List this run's unapproved memory proposals")
