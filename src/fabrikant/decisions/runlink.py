"""How a run waits on a decision request and what it gets back (ADR proposal 0078, decisions 5 and 6).

A step that needs a human decision makes a request and returns ``needs_approval`` with the request id; the engine
parks the run (``needs_approval``, ``approval.decision_request``). Only the response wakes it: the engine then
re-executes the waiting step with the decided request under :data:`DECISION_CTX` (an object, never persisted, so
trigger input or step output cannot forge it) and sets the run variables :data:`DECISION_VARS`, so that later steps
and agent prompts can read the decision as data — e.g. ``{decision_note}`` in a develop prompt after a rejection.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..approval import ApprovalRequest
from ..runmodel import RunStatus
from .model import DecisionRequest

#: Hash route of a request's page in the web UI (the link used in chat replies and notifications).
REQUEST_ROUTE = "#/requests/"
#: ctx key of the decided request handed to the resumed step (only ever a DecisionRequest).
DECISION_CTX = "_decision_request"
#: ctx key of the answered ``human_input`` request of the run's item (ADR 0078, "Stage 2: ``human_input``"): set by
#: the engine at run start and resume, from the store; only ever a :class:`HumanAnswer`, never persisted.
HUMAN_ANSWER_CTX = "_human_answer"
#: ctx key of the ``step_run`` decisions that reach a run's prompts (ADR 0078, "Stage 2: ``step_run``", 4): the
#: rejection of an earlier attempt at the same work and the note of the approval the run resumed from. Set by the
#: engine from the store; only ever a tuple of :class:`HumanAnswer`, never persisted.
GATE_DECISIONS_CTX = "_gate_decisions"
#: Prompt tag of a trusted human decision (neutralized in every other prompt text, :mod:`fabrikant.context`).
PROMPT_TAG = "human_decision"
#: Run variables a resumed run gets: the request id, its status, the response, the human's note, the effect result.
DECISION_VARS = ("decision_request", "decision_status", "decision_response", "decision_note", "decision_result")
#: Prefix of the decision run variables: only the engine sets them (start variables with it are dropped).
DECISION_VAR_PREFIX = "decision_"


@dataclass(frozen=True)
class HumanAnswer:
    """The item's answered request as the engine hands it to a run, with the run's ``nonce``: a random value made at
    each start and resume and put on the prompt's ``<human_decision>`` block, so that a copy of a block from another
    run (in a file, in tool output) does not carry it. An object: run variables cannot forge it."""

    request: DecisionRequest
    nonce: str


def human_decision_block(request_id: str, nonce: str, text: str) -> str:
    """``<human_decision nonce="…" name="<request id>">text</human_decision>``: the frame of what a human decided and
    wrote, with the run's nonce (tag break-outs in ``text`` are neutralized)."""
    import html

    from ..context import prompt_block

    return prompt_block(PROMPT_TAG, request_id, text).replace(
        f'<{PROMPT_TAG} name="', f'<{PROMPT_TAG} nonce="{html.escape(nonce, quote=True)}" name="', 1
    )


def run_vars(req: DecisionRequest) -> dict[str, str]:
    """The decision as run variables (strings; empty when unset)."""
    values = (req.id, str(req.status), req.response, req.note, req.result)
    return {name: value or "" for name, value in zip(DECISION_VARS, values, strict=True)}


def waiting_on(record: Mapping[str, object]) -> str:
    """Id of the request a ``needs_approval`` run waits on ("" if it waits on none)."""
    if record.get("status") != RunStatus.NEEDS_APPROVAL.value:
        return ""
    return ApprovalRequest.from_dict(record.get("approval")).decision_request


def request_link(request_id: str) -> str:
    """Link to a request's page in the approvals inbox (``FABRIKANT_URL`` as base)."""
    from ..relay.config import fabrikant_url  # the one place that reads FABRIKANT_URL

    return f"{fabrikant_url()}/{REQUEST_ROUTE}{request_id}"


def public_request_link(request_id: str) -> str:
    """Link to a request's page for places outside fabrikant (a PR comment): only when a base URL is configured
    (``FABRIKANT_URL``), since the loopback default would lead nowhere there; "" otherwise."""
    import os

    from ..relay.config import FABRIKANT_URL_ENV

    return request_link(request_id) if os.environ.get(FABRIKANT_URL_ENV, "").strip() else ""
