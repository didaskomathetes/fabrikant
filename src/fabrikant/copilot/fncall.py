"""The copilot's tools as OpenAI function calling, for HTTP providers (ADR 0078, "Chat copilot", 3).

The model only returns text or tool calls; the server runs the calls in-process (:func:`~.tools.call`) as the chat
request's principal and sends the results back. Limits: :data:`MAX_ROUNDS` rounds of calls,
:data:`MAX_CALLS_PER_ROUND` calls per round (the rest are answered with an error), one deadline for the whole
request, and the cancel event checked before every completion and every call. When the rounds are used up, one
last completion without tools asks for the answer. A provider that refuses the ``tools`` parameter on the first
round is asked again without tools (it answers from the summary in the prompt).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import llm
from ..i18n import t
from . import tools
from .scope import ChatScope

log = logging.getLogger("fabrikant.copilot")

MAX_ROUNDS = 8
MAX_CALLS_PER_ROUND = 8
#: HTTP statuses with which a provider refuses the ``tools`` parameter (it has no function calling).
_NO_TOOLS_STATUSES = frozenset({400, 404, 422, 501})

# Fixed English model-facing messages (never depend on FABRIKANT_LANG).
_TOO_MANY_CALLS = "not run: at most {limit} tool calls per round"
_ROUNDS_USED_UP = "The tool-call limit ({limit} rounds) is reached. Answer now with what you have read."

Clock = Callable[[], float]


class Cancelled(Exception):
    """The user cancelled the chat request."""


class DeadlineExceeded(TimeoutError):
    """The chat request's time is used up."""


@dataclass
class Answer:
    """The copilot's answer: the text, why the last completion stopped, and the tool calls made (names)."""

    text: str | None
    finish_reason: str
    calls: list[str] = field(default_factory=list)


def openai_tools(scope: ChatScope) -> list[dict[str, Any]]:
    """The registry's tools ``scope`` may call, in the OpenAI ``tools`` format."""
    return [{"type": "function", "function": spec} for spec in tools.specs(scope)]


@dataclass
class _Loop:
    prov: dict
    scope: ChatScope
    max_tokens: int
    deadline: float
    cancel_event: threading.Event | None
    clock: Clock
    calls: list[str] = field(default_factory=list)

    def check(self) -> float:
        """Raise if cancelled or out of time; else the seconds left."""
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise Cancelled
        left = self.deadline - self.clock()
        if left <= 0:
            raise DeadlineExceeded(t("copilot.deadline"))
        return left

    def turn(self, messages: list[dict], specs: list[dict] | None, tool_choice: str | None = None) -> dict:
        left = self.check()
        return llm.chat_turn(
            self.prov, messages, tools=specs, tool_choice=tool_choice, max_tokens=self.max_tokens, timeout=left
        )

    def run_calls(self, calls: list[dict]) -> list[dict]:
        """The ``tool`` messages that answer ``calls`` (over the per-round cap: an error each)."""
        out = []
        for i, item in enumerate(calls):
            fn = item.get("function") or {}
            name = str(fn.get("name", ""))
            if i >= MAX_CALLS_PER_ROUND:
                result = tools.CallResult(_TOO_MANY_CALLS.format(limit=MAX_CALLS_PER_ROUND), error=True)
            else:
                self.check()
                result = tools.call(name, _arguments(fn.get("arguments")), self.scope)
                self.calls.append(name)
            content = json.dumps({"error": result.text}) if result.error else result.text
            out.append({"role": "tool", "tool_call_id": str(item.get("id", "")), "content": content})
        return out


def _arguments(raw: object) -> object:
    """A call's ``arguments`` (a JSON string by the API; some servers send the object)."""
    if isinstance(raw, str):
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            return raw
    return raw if raw is not None else {}


def answer(
    prov: dict,
    system: str,
    user: str,
    *,
    scope: ChatScope,
    timeout: float,
    max_tokens: int,
    history: Sequence[dict] = (),
    cancel_event: threading.Event | None = None,
    clock: Clock = time.monotonic,
) -> Answer:
    """Answer ``user`` on HTTP provider ``prov`` with the copilot's tools; ``history``: the conversation's earlier
    messages, sent before it.

    Raises :class:`Cancelled`, :class:`DeadlineExceeded`, or the provider's transport error."""
    loop = _Loop(prov, scope, max_tokens, clock() + timeout, cancel_event, clock)
    messages: list[dict] = [{"role": "system", "content": system}, *history, {"role": "user", "content": user}]
    specs: list[dict] | None = openai_tools(scope)
    for round_no in range(MAX_ROUNDS):
        try:
            res = loop.turn(messages, specs)
        except urllib.error.HTTPError as e:
            if round_no or specs is None or e.code not in _NO_TOOLS_STATUSES:
                raise
            log.warning(t("copilot.no_function_calling", name=prov.get("name", "?"), status=e.code))
            specs = None
            res = loop.turn(messages, None)
        if not res["tool_calls"]:
            return Answer(res["text"], res["finish_reason"], loop.calls)
        messages.append(res["message"])
        messages += loop.run_calls(res["tool_calls"])
    messages.append({"role": "user", "content": _ROUNDS_USED_UP.format(limit=MAX_ROUNDS)})
    res = loop.turn(messages, specs, tool_choice="none")
    return Answer(res["text"], res["finish_reason"], loop.calls)
