"""Step: escalation — the item's waiting run for an escalation to a human (ADR 0059; ADR 0078, "Stage 2:
``human_input``").

The label (`needs human`, spec field `label`) and a marker comment are set by the packaged helper `pr-status.py`
(`escalate` / `escalation-check --escalate`) — the asker is untrusted and has no store access, so the marker is how
it asks. This step turns the marker into a `human_input` decision request and waits on it; the request is the
state, the label and the comment are its notification:

1. First run: reads the item (PR or issue). Without the label: ``done`` — and an open escalation of the item was
   resolved outside fabrikant (the label was removed by hand): it becomes ``withdrawn``. With an open escalation
   whose run still waits on it (same marker): ``done`` too — one waiting run per item. Otherwise a `human_input`
   request is made from the latest `fabrikant-escalate` marker (an older open escalation is replaced: it becomes
   ``stale``), one notification comment with the request link is posted, and the run waits on the request
   (``needs_approval``, ``approval.decision_request``). Only requests this step makes carry the escalation marker
   (``context.escalation``, set by fabrikant) and get label and notice handling; API/MCP questions never do.
2. Woken by the response (the request object under ``DECISION_CTX``, never from comments):
   - **answered** (``applied``): label removed, fresh round budget (``grant_rounds``, ctx ``GRANT_ROUNDS_CTX``),
     a notification that quotes the answer for people without inbox access. The answer reaches later runs on the
     item as a trusted value (engine), never from the comment.
   - **given up** (``rejected``): the label stays, no loop picks the item up; a notification. Closing the PR is
     left to the human.
   - ``stale``/``withdrawn``/``failed``: the label is removed unless another request about the item is open.
3. Compatibility: with the JSON run store (no decision requests) the step pauses on a run approval as before
   (``reason: escalation``; approve = resume, reject = give up), and a run approved that way still resumes.
   Open runs from before stage 2 are migrated at server start (:func:`migrate_waiting_runs`). The server's reconcile
   (:func:`reconcile_open_requests`) ends an open escalation whose item was closed (``stale``) or whose label a human
   removed (``withdrawn``); it never sets the label again.

Step-Def:
    type: escalation
    repo: owner/name
    item: "{pr_number}"   # optional; default: ctx pr_number, else issue_number
    label: needs human    # optional; Default config.HUMAN_LABEL
    grant_rounds: 2       # optional; fresh round budget per answer (ADR 0059)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .. import config
from ..context import _substitute
from ..decisions.model import DecisionRequest
from ..decisions.runlink import DECISION_CTX
from ..failures import ConfigError
from ..hosting import Provider, get_provider
from ..i18n import t
from ..secrets import secret_shapes

COMMENTS_PER_PAGE = 100
MAX_WHY_CHARS = 1500  # keep the reason in the gate short; the link leads to the full comment
RESUME_FLAG = "escalation_acknowledged"
# ADR 0059: an approval grants the run a fresh round budget so that a resumed run does not
# immediately exhaust it and escalate again. The grant is a ctx variable that the
# round-budgeting steps (pr_review and the lapsed `exhausted` path) read and add to their own budget.
GRANT_ROUNDS_CTX = "escalation_granted_rounds"
DEFAULT_GRANT_ROUNDS = 2  # fresh budget per approval (matches the pr_review default)
# Same format as ESCALATE_MARKER_RE in fabrikant/scripts/pr-status.py (tests/test_escalation.py checks this).
# Markers are read with the pre-rename prefix too (`fabrik-…`, written before fabrikant was renamed and still
# on open PRs and issues); they are only ever written as `fabrikant-…`.
ESCALATE_MARKER_RE = re.compile(r"<!-- fabrik(?:ant)?-escalate kind=(\w+)(?: re=([\w,-]+))? -->")
_ANY_MARKER_RE = re.compile(r"<!--\s*fabrik(?:ant)?-[^>]*-->")
MANUAL_KIND = "blocked"  # a label without a marker (set by hand) counts as a block
ACTIONS = (
    "Approve = resume: remove the label, loops continue. Beforehand, leave hints as a "
    "PR comment (e.g. “upstream PR merged, please verify again”) or adjust the ACs/PR body "
    "(re-scope). Reject = give up: the label stays, no loop picks the item up."
)


@dataclass(frozen=True)
class Escalation:
    """Latest escalation of an item, read from the marker comment."""

    kind: str
    why: str
    url: str = ""

    @classmethod
    def from_comments(cls, comments: list[dict]) -> Escalation:
        """Latest comment with a marker; unknown kind or no marker → manual block."""
        for comment in reversed(comments):
            body = str(comment.get("body") or "")
            if m := ESCALATE_MARKER_RE.search(body):
                kind = m.group(1) if m.group(1) in config.ESCALATION_KINDS else MANUAL_KIND
                why = _ANY_MARKER_RE.sub("", body).strip()
                if len(why) > MAX_WHY_CHARS:
                    why = why[:MAX_WHY_CHARS].rstrip() + " …"
                return cls(kind, why, str(comment.get("html_url") or ""))
        return cls(MANUAL_KIND, "Label set by hand (no fabrikant-escalate comment found)")


def _item_number(ctx: dict, step: dict) -> int:
    raw = _substitute(str(step.get("item") or ""), ctx).strip()
    raw = raw or str(ctx.get("pr_number") or ctx.get("issue_number") or "").strip()
    if not raw.isdigit():
        raise ConfigError(f"escalation: item number not resolvable (item: {raw!r}, no pr_number/issue_number)")
    return int(raw)


def _is_pull_request(ctx: dict, number: int) -> bool:
    """Is the item the run's pull/merge request? On GitLab its number belongs to a different sequence than issues."""
    return str(ctx.get("pr_number") or "") == str(number)


def _comments(provider: Provider, repo: str, number: int, *, pull_request: bool = False) -> list[dict]:
    """All issue/PR comments (chronological, paginated) as raw dicts."""
    list_comments = provider.list_pr_comments if pull_request else provider.list_comments
    out: list[dict] = []
    page = 1
    while True:
        batch = list_comments(repo, number, page=page, per_page=COMMENTS_PER_PAGE)
        if not batch:
            return out
        out.extend(c.raw for c in batch)
        if len(batch) < COMMENTS_PER_PAGE:
            return out
        page += 1


def _remove_label(provider: Provider, repo: str, number: int, label: str, *, pull_request: bool = False) -> bool:
    """Remove the label; already gone (404) → False instead of an error (provider is idempotent)."""
    remove = provider.remove_pr_label if pull_request else provider.remove_label
    return remove(repo, number, label)


def _post(provider: Provider, repo: str, number: int, body: str, *, pull_request: bool = False) -> None:
    post = provider.create_pr_comment if pull_request else provider.create_comment
    post(repo, number, body)


# ── human_input notifications (ADR 0078, "Stage 2: human_input") ─────────────

#: Marker of fabrikant's notification comments about a request: kept out of the builder's new comments
#: (pr-status.py).
NOTICE_MARKER = "<!-- fabrikant-human-input id={id} event={event} -->"
NOTICE_EVENTS = ("asked", "answered", "given-up")


def _notice_marker(request_id: str, event: str) -> str:
    return NOTICE_MARKER.format(id=request_id, event=event)


def _where(request_id: str, *, open_request: bool = True) -> str:
    """Where the request is: its page when a public base URL is configured, otherwise its id. For an open request
    the text says where to answer it (inbox or CLI); once it is answered or given up only where to find it, so the
    notice invites no second answer (#375)."""
    from ..decisions.runlink import public_request_link

    link = public_request_link(request_id)
    if open_request:
        return t("escalation.where_link", link=link) if link else t("escalation.where_id", id=request_id)
    return t("escalation.closed_where_link", link=link) if link else t("escalation.closed_where_id", id=request_id)


#: Most characters of quoted request text (question, why, options; or the answer) in a notification; the rest is in
#: the inbox.
NOTICE_QUOTE_MAX_CHARS = 3000
_ZWSP = "\u200b"
# What the code host would turn into a side effect or active content, and how it is made inert. A zero-width space
# breaks a token without changing what people read; it is inserted inside code spans too (a code span cannot be told
# apart reliably from an unclosed backtick, and a missed one would ping or link).
_NEUTRALIZERS: tuple[tuple[re.Pattern[str], str], ...] = (
    # `@name` / `@org/team` would ping people (not an e-mail address: a word character before `@`).
    (re.compile(r"(?<!\w)@(?=[A-Za-z0-9])"), "@" + _ZWSP),
    # `#123`, `org/repo#123` and `GH-123` would cross-reference the item: a backlink on it.
    (re.compile(r"#(?=\d)"), "#" + _ZWSP),
    (re.compile(r"\b(GH-)(?=\d)", re.IGNORECASE), r"\g<1>" + _ZWSP),
    # `[text](url)`, `[text][ref]` and `![alt](src)` (an image is fetched by every reader) render no link or image.
    (re.compile(r"!(?=\[)"), r"\\!"),
    (re.compile(r"\["), r"\\["),
    # `https://…` and `www.…` would be autolinked.
    (re.compile(r"(?<=://)|(?<=\bwww\.)", re.IGNORECASE), _ZWSP),
    # `<` that starts an HTML tag, comment or `<url>` autolink: a forged marker, `<!--` hiding text,
    # `</blockquote>`, `<details>`, and the `<human_decision>` prompt tag (builders read PR comments; same `&lt;` as
    # fabrikant.context.neutralize_prompt_tags).
    (re.compile(r"<(?=[!/?A-Za-z])"), "&lt;"),
)


def _neutralize(text: str) -> str:
    """Quoted request text made inert: no mention pings, cross-references, links, images, HTML tags or comments
    (markers, prompt tags)."""
    for pattern, replacement in _NEUTRALIZERS:
        text = pattern.sub(replacement, text)
    return text


def _quoted(heading: str, text: str) -> str:
    """``text`` (agent- or human-written) as a quote under ``heading``: neutralized, truncated, every line quoted
    (so nothing in it can end the quote)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    cut = len(text) > NOTICE_QUOTE_MAX_CHARS
    if cut:
        text = text[:NOTICE_QUOTE_MAX_CHARS].rstrip()
    lines = [f"> {line}" if line.strip() else ">" for line in _neutralize(text).split("\n")]
    out = f"#### {heading}\n\n" + "\n".join(lines)
    return out + ("\n\n" + t("escalation.notice_truncated") if cut else "")


def _question_text(subject: Mapping[str, Any]) -> str:
    """The question as the inbox shows it: the question, why it is asked, the options (``what``, numbered
    ``choices``)."""
    parts = [str(subject.get("question") or "").strip()]
    if why := str(subject.get("why") or "").strip():
        parts.append(f"**{t('escalation.notice_why')}**\n{why}")
    choices = [str(c) for c in subject.get("choices") or []]
    what = str(subject.get("what") or "").strip()
    if what or choices:
        numbered = "\n".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
        parts.append("\n".join([f"**{t('escalation.notice_options')}**", *(p for p in (what, numbered) if p)]))
    return "\n\n".join(p for p in parts if p)


def notice(req: DecisionRequest, event: str) -> str:
    """Text of a notification comment about ``req``. The asked notice quotes the question (with why and the
    options) and links the marker comment it was made from, so people without inbox access see what is asked;
    the answered notice quotes the answer (trusted human text; it reaches the work from the store, never from this
    comment) unless it looks like a secret (the comment may be public). Quoted text is neutralized; the marker keeps the comment out of the builder's new comments."""
    where = _where(req.id, open_request=event == "asked")
    if event == "asked":
        quoted = _quoted(t("escalation.notice_question"), _question_text(req.subject))
        if marker := _marker(req):
            quoted += "\n\n" + t("escalation.notice_source", link=marker)
        text = t("escalation.notice_asked", kind=req.subject.get("kind", ""), question=quoted, where=where)
    elif event == "answered":
        text = t("escalation.notice_answered", where=where)
        if answer := str(req.response or "").strip():
            # The comment is public on a public repository: a secret-shaped answer stays in the inbox.
            withheld = bool(secret_shapes(answer))
            text += "\n\n" + (
                t("escalation.notice_answer_withheld") if withheld else _quoted(t("escalation.notice_answer"), answer)
            )
    elif event == "given-up":
        text = t("escalation.notice_given_up", where=where)
    else:
        raise ValueError(f"unknown notice event {event!r}")
    return f"{text}\n\n{_notice_marker(req.id, event)}"


def question(kind: str) -> str:
    """The question an escalation of ``kind`` asks (a ``human_input`` kind)."""
    texts = {
        "blocked": lambda: t("escalation.question_blocked"),
        "stalled": lambda: t("escalation.question_stalled"),
        "exhausted": lambda: t("escalation.question_exhausted"),
        "scope": lambda: t("escalation.question_scope"),
    }
    return texts[kind]()


def _item_type(pull_request: bool) -> str:
    return "pr" if pull_request else "issue"


def _subject(esc: Escalation, *, repo: str, number: int, pull_request: bool, item) -> dict:
    from ..decisions import human_input

    kind = esc.kind if esc.kind in human_input.KINDS else MANUAL_KIND
    links = [u for u in dict.fromkeys([esc.url, item.url]) if u]
    return {
        "question": question(kind),
        "why": esc.why,
        "what": t("escalation.what"),
        "kind": kind,
        "item": {"type": _item_type(pull_request), "number": number, "url": item.url or "", "title": item.title or ""},
        "repo": repo,
        "links": links,
    }


def _waits_on(req) -> bool:
    """Whether ``req``'s run still waits on it (so it is that run's question, not an orphan)."""
    from ..decisions.runlink import waiting_on
    from ..runs import get_run

    run = get_run(req.run_id, req.project) if req.run_id and req.project else None
    return bool(run) and waiting_on(run) == req.id


def _wait_on(req, approval: dict, emit) -> dict:
    emit(t("escalation.waits", id=req.id))
    return {
        "ok": True,
        "needs_approval": True,
        "approval": {**approval, "decision_request": req.id},
        "summary": t("escalation.waits_summary", id=req.id, kind=req.subject["kind"]),
    }


def _replace(old, new_id: str, actor) -> None:
    """An older open request about the item becomes ``stale`` (its subject is immutable: a new question is a new
    request); the run that waited on it is woken and ends without touching the label."""
    from ..decisions import store
    from ..decisions.model import DecisionError
    from ..runmodel import DecisionStatus

    try:
        req = store.decision_store().transition(
            old.id,
            DecisionStatus.STALE,
            expect=[DecisionStatus.PENDING],
            decided_by=actor.name,
            decided_at=store.utc_now(),
            result=t("escalation.replaced", id=new_id),
        )
    except DecisionError:
        return  # decided meanwhile
    _wake(req)


def _wake(req) -> None:
    """Best effort: resume the run waiting on ``req`` in the server (a CLI process leaves it to the next start,
    which resumes runs whose request is decided)."""
    try:
        from ..chat import wake_waiting_run

        wake_waiting_run(req)
    except Exception as e:  # noqa: BLE001 — the run is resumed at the next server start
        print(t("escalation.wake_failed", id=req.id, error=e))


def _ask(ctx: dict, step: dict, emit, *, provider: Provider, repo: str, number: int, label: str, pull_request: bool):
    """First run with decision requests: make the item's `human_input` request (or find it) and wait on it.

    Returns the step result, or ``None`` when the run store has no decision requests (legacy run approval)."""
    from ..decisions import human_input, service
    from ..decisions.model import Actor, DecisionError, DecisionsUnsupported

    project = str(ctx.get("project") or "")
    try:
        open_reqs = _open_escalations(project, repo, pull_request, number)
    except DecisionsUnsupported:
        return None
    item = provider.get_pr(repo, number) if pull_request else provider.get_issue(repo, number)
    if label not in item.labels:  # removed by hand while a question was open: resolved outside fabrikant
        for req in open_reqs:
            withdraw_by_hand(req, label, by=f"run:{ctx.get('run_id') or ''}")
        return {"ok": True, "done": True, "summary": t("escalation.no_label", number=number, label=label)}
    esc = Escalation.from_comments(_comments(provider, repo, number, pull_request=pull_request))
    if decided := _decided_with_marker(project, repo, pull_request, number, esc.url):
        # The latest marker was already asked and decided: a re-label without a new marker is the human's own block,
        # a fresh manual question. The old builder question is not asked again; its answer stays as it is.
        esc = Escalation(MANUAL_KIND, t("escalation.relabeled", id=decided.id))
    run_id = str(ctx.get("run_id") or "")
    actor = Actor.agent(f"run:{run_id}")
    approval = _legacy_approval(esc, item, pull_request)
    for req in open_reqs:
        if req.run_id == run_id:  # this run's own request (a re-executed step): keep waiting on it
            return _wait_on(req, approval, emit)
        if _marker(req) == esc.url and _waits_on(req):  # the same question (a manual one has no marker)
            return {"ok": True, "done": True, "summary": t("escalation.already_waiting", id=req.id, run=req.run_id)}
    try:
        req = service.create(
            human_input.KIND,
            _subject(esc, repo=repo, number=number, pull_request=pull_request, item=item),
            actor=actor,
            source=actor.name,
            project=project or None,
            run_id=run_id or None,
            blocks=True,
            server_context={human_input.ESCALATION_CONTEXT: {"marker": esc.url}},
        )
    except DecisionError as e:
        raise ConfigError(t("escalation.request_refused", error=e)) from e
    for old in open_reqs:
        _replace(old, req.id, actor)
    _post(
        provider,
        repo,
        number,
        notice(req, "asked"),
        pull_request=pull_request,
    )
    emit(f"  ⚠ escalated ({esc.kind}): {esc.url or item.url}")
    return _wait_on(req, approval, emit)


def _legacy_approval(esc: Escalation, item, pull_request: bool) -> dict:
    approval = {"reason": "escalation", "kind": esc.kind, "why": esc.why, "what": ACTIONS}
    approval["pr" if pull_request or getattr(item, "is_pr", False) else "issue"] = item.url
    if pull_request or getattr(item, "is_pr", False):
        approval["pr_title"] = item.title
    return approval


def _marker(req) -> str:
    """URL of the marker comment an escalation request was made from ("" for a manual block or a migrated run)."""
    from ..decisions import human_input

    return str((req.context.get(human_input.ESCALATION_CONTEXT) or {}).get("marker") or "")


def _decided_with_marker(project: str, repo: str, pull_request: bool, number: int, marker: str):
    """The item's decided escalation that was made from ``marker`` (``None`` for no marker or none)."""
    from ..decisions import human_input

    if not marker:
        return None
    found = human_input.item_requests(project, repo, _item_type(pull_request), number)
    return next((r for r in found if human_input.is_escalation(r) and not r.is_open and _marker(r) == marker), None)


def _open_escalations(project: str, repo: str, pull_request: bool, number: int) -> list:
    """The item's open `human_input` requests that fabrikant's escalation made (newest first); a question asked over
    the API or MCP is someone else's and has nothing to do with the label."""
    from ..decisions import human_input

    found = human_input.open_requests(project, repo, _item_type(pull_request), number)
    return [r for r in found if human_input.is_escalation(r)]


def _other_open(ctx: dict, repo: str, number: int, pull_request: bool, decided_id: str) -> bool:
    """Whether another escalation of the item is still open (then its label stays: it belongs to that question)."""
    try:
        reqs = _open_escalations(str(ctx.get("project") or ""), repo, pull_request, number)
    except Exception:  # noqa: BLE001 — unknown: keep the label
        return True
    return any(r.id != decided_id for r in reqs)


def _after_decision(
    ctx: dict, step: dict, decided, *, provider: Provider, repo: str, number: int, label: str, pull_request: bool
) -> dict:
    """Woken by the response to the item's `human_input` request: the follow-up of the answer."""
    from ..runmodel import DecisionStatus

    status = decided.status
    if status is DecisionStatus.APPLIED:
        granted = max(0, int(step.get("grant_rounds", DEFAULT_GRANT_ROUNDS)))
        ctx[GRANT_ROUNDS_CTX] = granted
        removed = False
        if not _other_open(ctx, repo, number, pull_request, decided.id):
            removed = _remove_label(provider, repo, number, label, pull_request=pull_request)
        _post(provider, repo, number, notice(decided, "answered"), pull_request=pull_request)
        state = t("escalation.label_removed", label=label) if removed else t("escalation.label_kept", label=label)
        return {"ok": True, "summary": t("escalation.answered", number=number, id=decided.id, state=state, n=granted)}
    if status is DecisionStatus.REJECTED:
        _post(provider, repo, number, notice(decided, "given-up"), pull_request=pull_request)
        return {"ok": True, "summary": t("escalation.given_up", number=number, id=decided.id, label=label)}
    if not _other_open(ctx, repo, number, pull_request, decided.id):
        _remove_label(provider, repo, number, label, pull_request=pull_request)
    return {"ok": True, "summary": t("escalation.ended", number=number, id=decided.id, status=status)}


def _step_escalation(ctx: dict, step: dict, emit) -> dict:
    repo = str(step.get("repo") or "").strip()
    if not repo:
        raise ConfigError("escalation: 'repo: owner/name' is missing")
    label = str(step.get("label") or config.HUMAN_LABEL)
    number = _item_number(ctx, step)
    pull_request = _is_pull_request(ctx, number)
    provider = get_provider(repo)
    where = {"provider": provider, "repo": repo, "number": number, "label": label, "pull_request": pull_request}

    decided = ctx.get(DECISION_CTX)
    if isinstance(decided, DecisionRequest):
        return _after_decision(ctx, step, decided, **where)

    if str(ctx.get(RESUME_FLAG, "")) == "true":
        # A run approval (JSON run store, or a run approved before the stage-2 migration): resume as before.
        # ADR 0059: approval = fresh round budget (hook for pr_review and the lapsed
        # `exhausted` path), not just a resume with the old budget.
        granted = max(0, int(step.get("grant_rounds", DEFAULT_GRANT_ROUNDS)))
        ctx[GRANT_ROUNDS_CTX] = granted
        removed = _remove_label(provider, repo, number, label, pull_request=pull_request)
        state = "removed" if removed else "was already removed"
        return {
            "ok": True,
            "summary": f"escalation: #{number} resumed — label '{label}' {state}, +{granted} rounds",
        }

    asked = _ask(ctx, step, emit, **where)
    if asked is not None:
        return asked

    # No decision requests (JSON run store): the run approval of ADR 0059.
    item = provider.get_pr(repo, number) if pull_request else provider.get_issue(repo, number)
    if label not in item.labels:
        return {
            "ok": True,
            "done": True,
            "summary": f"escalation: #{number} does not (or no longer) carry '{label}' — nothing to do",
        }

    esc = Escalation.from_comments(_comments(provider, repo, number, pull_request=pull_request))
    ctx[RESUME_FLAG] = "true"  # set before the pause: persisted with record["vars"]
    emit(f"  ⚠ eskaliert ({esc.kind}): {esc.url or item.url}")
    return {
        "ok": True,
        "needs_approval": True,
        "approval": _legacy_approval(esc, item, pull_request),
        "summary": f"escalation: #{number} ({esc.kind}) is waiting for a human",
    }


# ── server: migration of open escalation runs, reconcile of open requests ────


def _waiting_step(spec: dict, record: dict) -> dict:
    loop = (spec.get("loops") or {}).get(str(record.get("loop") or "")) or {}
    name = record.get("waiting_step")
    for i, step in enumerate(loop.get("steps") or [], 1):
        if step.get("name", f"step-{i}") == name and step.get("type") == "escalation":
            return step
    return {}


def _migrated_subject(approval, step: dict, run_vars: dict) -> tuple[dict, str, bool] | None:
    """The `human_input` subject of a pre-stage-2 escalation run, from its run approval (kind, reason and links were
    read from the latest marker when the run paused); ``(subject, repo, pull_request)`` or ``None``."""
    from ..decisions import human_input

    repo = _substitute(str(step.get("repo") or ""), run_vars).strip()
    try:
        number = _item_number(run_vars, step)
    except ConfigError:
        return None
    if not repo:
        return None
    pull_request = _is_pull_request(run_vars, number) or bool(approval.pr)
    kind = approval.kind if approval.kind in human_input.KINDS else MANUAL_KIND
    url = approval.pr if pull_request else approval.issue
    subject = {
        "question": question(kind),
        "why": approval.why[: human_input.WHY_MAX_CHARS],
        "what": t("escalation.what"),
        "kind": kind,
        "item": {"type": _item_type(pull_request), "number": number, "url": url, "title": approval.pr_title},
        "repo": repo,
        "links": [url] if url else [],
    }
    return subject, repo, pull_request


def migrate_waiting_runs() -> list[str]:
    """Server start (ADR 0078, "Stage 2: ``human_input``", 6): an escalation run paused on a run approval — made
    before stage 2, no decision request — gets a `human_input` request built from its approval, and waits on it from
    now on (nothing is resumed). Idempotent: a run that already waits on a request, or whose approval was already
    given (its resume is pending), is left alone. Returns the migrated run ids; without the SQL store, none."""
    from ..approval import ApprovalRequest
    from ..decisions import human_input, service
    from ..decisions.model import Actor, DecisionError, DecisionsUnsupported
    from ..gitops import project_github
    from ..hosting import spec_context
    from ..runmodel import RunStatus
    from ..runstore import STORE, PreconditionError, RunStoreError
    from ..specs import load_projects

    if config.run_store_backend() != config.RUN_STORE_SQL:
        return []
    projects = load_projects()
    migrated: list[str] = []
    for record in STORE.load_records(status=RunStatus.NEEDS_APPROVAL):
        approval = ApprovalRequest.from_dict(record.get("approval"))
        if approval.reason != "escalation" or approval.decision_request:
            continue
        if record.get("approved_by") or record.get("approval_queued"):
            continue
        project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
        spec = projects.get(project) or {}
        step = _waiting_step(spec, record)
        found = _migrated_subject(approval, step, {k: str(v) for k, v in (record.get("vars") or {}).items()})
        if not step or found is None:
            print(t("escalation.migrate_skipped", run_id=run_id))
            continue
        subject, repo, pull_request = found
        actor = Actor.agent(f"run:{run_id}")
        try:
            req = service.create(
                human_input.KIND,
                subject,
                actor=actor,
                source=actor.name,
                project=project,
                run_id=run_id,
                blocks=True,
                server_context={human_input.ESCALATION_CONTEXT: {"marker": "", "migrated": True}},
            )
        except DecisionsUnsupported:
            return migrated
        except DecisionError as e:
            print(t("escalation.migrate_failed", run_id=run_id, error=e))
            continue
        try:
            STORE.attach_decision_request(project, run_id, req.id)
        except (PreconditionError, RunStoreError) as e:  # approved or rejected meanwhile: no orphan request
            service.withdraw(req.id, actor=actor, reason=str(e))
            continue
        migrated.append(run_id)
        try:
            with project_github(spec), spec_context(spec):
                provider = get_provider(repo, spec)
                body = notice(req, "asked")
                _post(provider, repo, int(subject["item"]["number"]), body, pull_request=pull_request)
        except Exception as e:  # noqa: BLE001 — the notification is best effort, the request is what counts
            print(t("escalation.notify_failed", id=req.id, error=e))
    return migrated


def escalation_label(spec: dict, repo: str) -> str:
    """The label of the project's escalation step for ``repo`` (its ``label``, else the default): the label comes
    from the project's configuration, never from a request."""
    from ..specs import with_default_repo

    for loop in (spec.get("loops") or {}).values():
        for step in (loop or {}).get("steps") or []:
            is_step = isinstance(step, dict) and step.get("type") == "escalation"
            if is_step and str(with_default_repo(spec, step).get("repo") or "") == repo:
                return str(step.get("label") or config.HUMAN_LABEL)
    return config.HUMAN_LABEL


def _pending_human_input() -> list:
    from ..decisions import human_input, store
    from ..runmodel import DecisionStatus

    ds = store.decision_store()
    out, cursor = [], None
    while True:
        page = ds.list(
            store.Query(statuses=[DecisionStatus.PENDING], kind=human_input.KIND, limit=store.MAX_PAGE, cursor=cursor)
        )
        out += page.items
        if not (cursor := page.next_cursor):
            return out


def withdraw_by_hand(req, label: str, *, by: str):
    """A human removed the item's label while ``req`` was open (ADR 0078, "Stage 2: ``human_input``", 5; ADR 0059 §5):
    the question was resolved outside fabrikant. ``req`` becomes ``withdrawn`` and its waiting run is woken, which
    ends it; no answer exists for later work. The status is read again first and the transition is a compare-and-set
    from ``pending``: an answer that won the race stays, and nothing ever sets the label again. Returns the withdrawn
    request, or ``None`` if it was decided meanwhile."""
    from ..decisions import store
    from ..decisions.model import DecisionError
    from ..runmodel import DecisionStatus

    ds = store.decision_store()
    current = ds.get(req.id)
    if current is None or current.status is not DecisionStatus.PENDING:
        return None
    try:
        done = ds.transition(
            req.id,
            DecisionStatus.WITHDRAWN,
            expect=[DecisionStatus.PENDING],
            decided_by=by,
            decided_at=store.utc_now(),
            result=t("escalation.withdrawn_by_hand", label=label),
        )
    except DecisionError:
        return None  # answered (or replaced) meanwhile
    print(t("escalation.withdrawn", id=req.id, number=req.subject["item"]["number"], label=label))
    _wake(done)
    return done


def reconcile_open_requests(projects: dict) -> list[str]:
    """Check the items of fabrikant's open escalations (ADR 0078, "Stage 2: ``human_input``", 5): the server calls it
    every few minutes. Requests made over the API or MCP are not looked at (no host side effects).

    - The item was closed or merged: the request becomes ``stale`` (its subject no longer applies) and its waiting
      run is woken, which ends it.
    - The label is gone (a human removed it without answering): the question was resolved outside fabrikant — the
      request becomes ``withdrawn`` (:func:`withdraw_by_hand`) and its waiting run ends. The label is never set
      again.

    Returns the ids of the requests it acted on. Errors are logged per request."""
    from ..decisions import human_input, store
    from ..decisions.model import DecisionError, DecisionsUnsupported
    from ..gitops import project_github
    from ..hosting import spec_context
    from ..runmodel import DecisionStatus

    try:
        pending = _pending_human_input()
    except DecisionsUnsupported:
        return []
    acted: list[str] = []
    for req in pending:
        spec = projects.get(req.project or "")
        if not spec or spec.get("_error") or not human_input.is_escalation(req):
            continue  # a question asked over the API or MCP: no host side effects
        s = req.subject
        repo, number, pull_request = str(s["repo"]), int(s["item"]["number"]), s["item"]["type"] == "pr"
        label = escalation_label(spec, repo)
        try:
            with project_github(spec), spec_context(spec):
                provider = get_provider(repo, spec)
                item = provider.get_pr(repo, number) if pull_request else provider.get_issue(repo, number)
            if str(item.state or "").lower() in ("closed", "merged"):
                try:
                    done = store.decision_store().transition(
                        req.id,
                        DecisionStatus.STALE,
                        expect=[DecisionStatus.PENDING],
                        decided_by="system:reconcile",
                        decided_at=store.utc_now(),
                        result=t("escalation.item_closed"),
                    )
                except DecisionError:
                    continue
                acted.append(req.id)
                _wake(done)
            elif label not in item.labels and withdraw_by_hand(req, label, by="system:reconcile") is not None:
                acted.append(req.id)
        except Exception as e:  # noqa: BLE001 — one unreachable item must not stop the others
            print(t("escalation.reconcile_failed", id=req.id, error=e))
    return acted
