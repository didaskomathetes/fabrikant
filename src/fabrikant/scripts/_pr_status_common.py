"""Shared marker formats, labels and reason codes for the pr-status modules.

The helpers scripts run without the `fabrikant` package; this module has no sibling dependencies.
"""

from __future__ import annotations

import re
from enum import StrEnum

# Markers are read with the pre-rename prefix too (`fabrik-…`, written before fabrikant was renamed and still
# on open PRs and issues); they are only ever written as `fabrikant-…`.
REVIEW_MARKER_RE = re.compile(
    r"<!-- fabrik(?:ant)?-review verdict=(approved|changes_requested) sha=([0-9a-f]{40})(?: run=([\w.-]+))? -->"
)
RUN_ID_ENV = "FABRIKANT_RUN_ID"  # env a shell/one-shot agent step (or the operator) carries the current run id in
REPLY_MARKER = "<!-- fabrikant-reply -->"  # old form without keys (still recognized)
REPLY_MARKER_RE = re.compile(r"<!-- fabrik(?:ant)?-reply(?: re=([\w,-]+))? -->")
_ANY_FABRIKANT_MARKER_RE = re.compile(r"<!--\s*fabrik(?:ant)?-(?:reply|review|escalate|followup|human-input)\b[^>]*-->")


def _strip_markers(text: str) -> str:
    """Remove every fabrikant marker from agent-controlled text (marker forgery): the only
    marker in a posted comment is the host's own. Repeated until nothing changes, because removing
    a marker nested inside another can leave a valid one behind."""
    while (stripped := _ANY_FABRIKANT_MARKER_RE.sub("", text)) != text:
        text = stripped
    return text


# Escalation to a human (ADR 0059): the label stops review-pr/pr-reply/develop and merge.
HUMAN_LABEL = "needs human"
ESCALATION_KINDS = ("blocked", "stalled", "exhausted", "scope", "access")
BUILDER_ESCALATION_KINDS = ("blocked", "scope")  # only these may be set by the builder via draft
ESCALATE_MARKER_RE = re.compile(r"<!-- fabrik(?:ant)?-escalate kind=(\w+)(?: re=([\w,-]+))? -->")
# fabrikant's notification about a human_input request (ADR 0078 stage 2; same format as
# NOTICE_MARKER in fabrikant/steps/escalation.py): a notice, never review input — the answer is in fabrikant.
HUMAN_INPUT_NOTICE_RE = re.compile(r"<!-- fabrikant-human-input id=dr_[0-9a-f]+ event=[\w-]+ -->")
DEFAULT_STALL_ROUNDS = 2


# ── Machine-readable reason codes ──
# `reason` is prose for humans (and the agent quoting it back); callers and prompts decide on `code`,
# never on the wording of `reason`.


class ReasonCode(StrEnum):
    NO_NEW_COMMENTS = "no_new_comments"
    ADR_COLLISION = "adr_collision"
    ADR_CHECK_FAILED = "adr_check_failed"


def has_label(item: dict, label: str) -> bool:
    """Does the PR/issue (gh JSON or REST, `labels: [{name}]`) carry the label?"""
    return label in {str(lbl.get("name", "")) for lbl in item.get("labels") or []}
