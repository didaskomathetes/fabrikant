"""Chat (UI + API): Befehle + optionaler LLM-Copilot."""

from __future__ import annotations

import contextlib
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import auth, config, llm_cli, pause
from . import llm as llm_registry
from .approval import ApprovalRequest
from .auth import Principal
from .decisions import service as decisions
from .decisions.model import Actor, DecisionError, DecisionRequest, DecisionsUnsupported, valid_request_id
from .decisions.runlink import request_link, waiting_on
from .decisions.store import MAX_PAGE, Query
from .engine import reject_run, run_loop, spawn_priority_worker, start_priority_run
from .i18n import t
from .runmodel import DecisionStatus
from .runs import RunClaim, get_run, list_runs
from .runstore import STORE, PreconditionError
from .secrets import contains_masked_value
from .specs import _validate_spec, load_projects, load_spec, spec_path
from .steps import _notify
from .steps.notify import ChannelResult, alert_summary

if TYPE_CHECKING:  # pragma: no cover
    from .copilot.scope import ChatScope

_CHAT_MAX_TOKENS = 8000
# Config hint for the copilot (details: docstring of `llm`). CLI providers
# need their name in FABRIKANT_LLM_PROVIDERS — `_CLI` alone is not enough.
_CHAT_TIMEOUT_S = 180

_pending_specs: dict[str, tuple[str, Path]] = {}  # projekt -> (yaml-text, pfad)
_pending_guard = threading.Lock()

# In-flight chat requests: req_id -> {"cancel": Event}
# Makes it possible to cancel a running chat request (UI button / POST /api/chat/cancel).
# The cancel takes effect via the server handler's wait loop (the worker thread is
# no longer awaited); the LLM call runs to completion in the background (daemon).
_inflight: dict[str, dict] = {}
_inflight_guard = threading.Lock()


def _register_chat(req_id: str) -> threading.Event:
    """Idempotent: if the req_id already exists, the existing event is returned."""
    with _inflight_guard:
        slot = _inflight.get(req_id)
        if slot is None:
            slot = {"cancel": threading.Event()}
            _inflight[req_id] = slot
        return slot["cancel"]


def _cancel_chat(req_id: str) -> bool:
    """Sets the cancel flag. True if the req_id was known."""
    with _inflight_guard:
        slot = _inflight.get(req_id)
    if not slot:
        return False
    slot["cancel"].set()
    return True


def _finish_chat(req_id: str) -> None:
    with _inflight_guard:
        _inflight.pop(req_id, None)


def _chat_start_run(name: str, lname: str, note: str, actor: str | None = None) -> str:
    """Start a chat run; queue it if the project is busy (priority over trigger runs, ADR 0015)."""
    blocked = pause.manual_block_reason(name, lname)
    if blocked:
        return f"⊘ {blocked}"
    run_id = f"{config.now_id()}-{lname}"
    try:
        queued = start_priority_run(name, lname, "chat", run_id=run_id, note=note, actor=actor)
    except RuntimeError as e:
        return t("chat.worker_start_failed", name=name, loop=lname, error=e)
    if queued:
        return t("chat.queued", name=name, loop=lname, run_id=run_id)
    return t("chat.started", name=name, loop=lname, run_id=run_id)


_STATE_VERBS = ("pause ", "pausiere ", "resume ", "fortsetzen ", "disable ", "deaktiviere ")
_VERB_STATE = {
    "pause": pause.PAUSED,
    "pausiere": pause.PAUSED,
    "resume": pause.ACTIVE,
    "fortsetzen": pause.ACTIVE,
    "disable": pause.DISABLED,
    "deaktiviere": pause.DISABLED,
}


def _chat_set_state(parts: list[str], actor: str | None = None) -> str:
    """Chat-Befehl `pause|resume|disable <projekt> [loop]` (ADR 0019)."""
    if len(parts) < 2:
        return t("chat.state_format")
    loop = parts[2] if len(parts) > 2 else None
    try:
        pause.set_state(parts[1], loop, _VERB_STATE[parts[0].lower()], actor=f"chat:{actor}" if actor else "chat")
    except ValueError as e:
        return f"✖ {e}"
    scope = f"{parts[1]}/{loop}" if loop else parts[1]
    return f"✔ {scope}: {_VERB_STATE[parts[0].lower()]}"


def _approval_detail(ctx: dict | None) -> str:
    """Approval context as chat line(s): what happens, which permissions, which issue.

    Empty if the run has no structured context (older runs)."""
    lines = ApprovalRequest.from_dict(ctx).lines()
    return ("\n" + "\n".join(lines)) if lines else ""


# Run ids whose resume worker has already been started in this process (running
# or waiting for a run slot) — prevents duplicate workers on
# repeated approve and on requeue after restart (ADR 0015).
_resume_workers: set[str] = set()
_resume_guard = threading.Lock()


def _append_run_log(project: str, run_id: str, message: str) -> None:
    """Append a message to a run's file log."""
    line = f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {message}"
    with config._log_lock, open(config.RUNS_DIR / project / f"{run_id}.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _revoke_approval(project: str, run_id: str) -> None:
    """Revoke the approval of a run that was not resumed (best effort): if the run
    has meanwhile been decided (resumed/rejected), it stays unchanged."""
    with contextlib.suppress(PreconditionError):
        STORE.revoke_approval(project, run_id)


def _start_resume_worker(project: str, run: dict) -> bool:
    """Starts the resume worker for an approved run.

    The worker blocks as needed (with priority over new
    trigger runs, ADR 0015) until a slot is free or an active run for
    loop + issue/PR (dedup) ends, then checks again whether the run is still
    needs_approval (a reject while waiting wins) and the loop has not
    been disabled in the meantime (ADR 0019 — the run then stays
    needs_approval and can be approved again after resume). False
    if a worker for the run already exists or the thread start
    fails."""
    run_id = run["id"]
    with _resume_guard:
        if run_id in _resume_workers:
            return False
        _resume_workers.add(run_id)

    def discard() -> None:
        with _resume_guard:
            _resume_workers.discard(run_id)

    def work(held: RunClaim) -> None:
        try:
            # Disabled while waiting (ADR 0019) → do not resume;
            # the run stays needs_approval, the approval is revoked
            # (otherwise requeue_approved_runs would schedule it again on every start)
            # and discard() allows approving again.
            if blocked := pause.manual_block_reason(project, run["loop"]):
                print(f"[fabrikant] Resume {run_id} verworfen: {blocked}")
                _revoke_approval(project, run_id)
                return
            current = get_run(run_id, project)
            if current and current["status"] == "needs_approval":
                run_loop(project, run["loop"], trigger="approve", resume_id=run_id, held_scope=held.scope)
        except Exception as e:
            print(f"[fabrikant] Resume {run_id} fehlgeschlagen: {e}")
        finally:
            discard()

    def on_queued() -> None:
        if run.get("project"):
            STORE.mark_approval_queued(run["project"], run["id"], run, run.get("approved_by"))

    try:
        spawn_priority_worker(
            project,
            run["loop"],
            run.get("vars"),
            work=work,
            on_queued=on_queued,
            on_start_error=discard,
            exclude_run_id=run_id,
        )
    except RuntimeError:
        return False
    return True


def _chat_resume(project: str, run_id: str, approve: bool, actor: str | None = None) -> tuple[str, bool]:
    """Approve/reject a needs_approval run.

    Returns (reply, resumed): resumed=True if a resume worker for the
    run exists — NOT that it has already written "running" to disk.
    If the project is at its limit (max_parallel), the approval is persisted as
    `approval_queued` and the worker waits for a slot (ADR 0015);
    the run stays needs_approval until then. False = thread start error.
    actor: user name for the audit (``approved_by``/``rejected_by`` in the run record)."""
    run = get_run(run_id, project)
    if not run:
        return t("chat.run_not_found", run_id=run_id), False
    if run["status"] != "needs_approval":
        return t("chat.not_needs_approval", run_id=run["id"], status=run["status"]), False
    run.setdefault("started_by", None)
    run.setdefault("approved_by", None)
    run.setdefault("rejected_by", None)
    detail = _approval_detail(run.get("approval") or {})
    request_id = waiting_on(run)
    if not approve:
        # Atomic rejection (rules out a concurrent resume, ADR 0034) incl. cleanup
        # and retry-chain booking.
        try:
            run = reject_run(project, run, actor, lambda msg: _append_run_log(project, run_id, msg))
        except PreconditionError as e:
            return t("chat.cannot_reject", run_id=run["id"], error=e), False
        if request_id:
            _withdraw_for_run(request_id, run_id)
        return t("chat.rejected", run_id=run["id"], detail=detail), False
    if request_id and not _decided_request(request_id):
        # The run waits on a decision request (ADR proposal 0078): only the request's response wakes it, given on
        # the request's page (or `fabrikant requests approve`), where what is decided is shown.
        return t("chat.run_waits_on_request", run_id=run["id"], link=request_link(request_id)), False
    if request_id:
        # Decided, but the waker's resume worker was dropped (loop paused or disabled meanwhile, thread start
        # failed): resume into the decision. No run approval is recorded — the request's response is the decision.
        return _resume_decided(project, run, request_id)
    with _resume_guard:
        already = run_id in _resume_workers
    if already:
        return t("chat.already_approved", run_id=run["id"], project=project), True
    if actor:
        # Also with a waiting approval: it is accepted (approval_queued) — do not lose the audit.
        try:
            STORE.approve(project, run_id, run, actor)
        except PreconditionError as e:
            return t("chat.cannot_approve", run_id=run["id"], error=e), False
    try:
        started = _start_resume_worker(project, run)
    except PreconditionError as e:
        # mark_approval_queued failed (e.g. reject while waiting) — the run is
        # already decided, nothing to do.
        return t("chat.resume_error", run_id=run["id"], error=e), False
    if not started:
        if run.get("approval_queued") or actor:
            # No worker started: revoke approval audit/queue marker (run stays subject to approval).
            _revoke_approval(project, run_id)
        return t("chat.thread_start_failed", run_id=run["id"]), False
    if run.get("approval_queued"):
        return t("chat.approval_saved", run_id=run["id"], project=project, detail=detail), True
    return t("chat.approval_resuming", run_id=run["id"], step=run.get("waiting_step", "?"), detail=detail), True


def _resume_decided(project: str, run: dict, request_id: str) -> tuple[str, bool]:
    """Resume a run whose decision request is decided (its step reads the outcome); ``(reply, resumed)``."""
    with _resume_guard:
        if run["id"] in _resume_workers:
            return t("chat.already_approved", run_id=run["id"], project=project), True
    if not _start_resume_worker(project, run):
        return t("chat.thread_start_failed", run_id=run["id"]), False
    return t("chat.request_decided_resuming", run_id=run["id"], id=request_id), True


def _arg(parts: list[str]) -> str:
    """The first argument of a chat command ("" without one)."""
    return parts[1] if len(parts) > 1 else ""


def _withdraw_for_run(request_id: str, run_id: str) -> None:
    """The run that asked was rejected: its pending request is withdrawn (best effort, it may be decided)."""
    with contextlib.suppress(DecisionError):
        decisions.withdraw(request_id, actor=Actor.agent(f"run:{run_id}"), reason=t("chat.run_rejected_reason"))


def wake_waiting_run(req: DecisionRequest) -> None:
    """Waker of the server (ADR proposal 0078, decision 6): resume the run that waits on the decided ``req``.

    No-op when no run waits on it any more (rejected meanwhile, or never paused). A worker that does not start
    (one already runs, or the thread failed) is logged; the run stays ``needs_approval`` and approving it resumes it
    (:func:`_chat_resume`)."""
    if not req.run_id or not req.project or req.is_open:
        return
    run = get_run(req.run_id, req.project)
    if run and waiting_on(run) == req.id and not _start_resume_worker(req.project, run):
        print(t("chat.wake_not_started", run_id=req.run_id, id=req.id))


def _decided_request(request_id: str) -> bool:
    """Whether the request has its final outcome (an ``approved`` one is still being applied or reconciled)."""
    try:
        req = decisions.get(request_id)
    except DecisionError:
        return False
    return not req.is_open and req.status is not DecisionStatus.APPROVED


def recover_decisions() -> list[str]:
    """Reconcile decision requests whose effect a crash interrupted, waking each waiting run once and logging each
    settled request. Blocks until every request it found is settled (an unreachable host is retried, see
    :func:`fabrikant.decisions.service.recover`). Returns the request ids."""

    def settled(req: DecisionRequest) -> None:
        print(t("server.decision_recovered", id=req.id))

    try:
        return [req.id for req in decisions.recover(wake=wake_waiting_run, on_settled=settled)]
    except DecisionsUnsupported:
        return []
    except Exception as e:  # noqa: BLE001 — a background thread: report, the next start tries again
        print(t("server.decision_recovery_failed", error=e))
        return []


def start_decision_recovery() -> threading.Thread:
    """Run :func:`recover_decisions` in a background thread (server start): HTTP serves at once, while a request
    whose host is unreachable stays ``approved`` and is retried."""
    thread = threading.Thread(target=recover_decisions, daemon=True, name="fabrikant-decision-recovery")
    thread.start()
    return thread


def requeue_approved_runs() -> list[str]:
    """Starts resume workers for approved runs that are still waiting (server start).

    Without this, an approval that was still waiting for a run slot at restart
    would be lost (the run would hang in needs_approval). The same holds for a run whose decision request reached
    its outcome just before a restart; a request still ``approved`` is left to :func:`recover_decisions`, which
    settles it first (resuming into it would report a failure while the push may have happened). Returns the run
    ids."""
    started = []
    for run in list_runs(limit=None):
        queued = run.get("status") == "needs_approval" and run.get("approval_queued")
        request_id = waiting_on(run)
        decided = bool(request_id) and _decided_request(request_id)
        if (queued or decided) and _start_resume_worker(run["project"], run):
            started.append(run["id"])
    return started


def _chat_alert_test(project: str | None) -> str:
    projects = load_projects()
    sent_all: list[ChannelResult] = []
    for name, spec in projects.items():
        if spec.get("_error"):
            continue
        if project and name != project:
            continue
        if not (spec.get("notify") or {}):
            continue
        rec = {
            "project": name,
            "loop": "alert-test",
            "status": "fail",
            "id": f"test-{config.now_id()}",
            "trigger": "chat-test",
        }
        sent_all += [replace(r, label=f"{name}:{r.label}") for r in _notify(spec, rec)]
    if not sent_all:
        return t("chat.alert_no_notify")
    return alert_summary(sent_all)


#: Runs per project the context summary looks at for the latest status of each loop.
_SUMMARY_RUNS = 30


def _context_summary(specs: dict[str, dict]) -> str:
    """What the copilot's prompt says about the factory (ADR 0078, "Chat copilot", 5): projects, loops and the
    latest status of each loop, the number of open decision requests. Specs, logs and requests themselves are
    read through the tools — nothing here is spec text."""
    lines = []
    for name, spec in specs.items():
        if spec.get("_error"):
            lines.append(t("chat.summary_broken", name=name))
            continue
        latest: dict[str, str] = {}
        for r in list_runs(name, _SUMMARY_RUNS):
            latest.setdefault(str(r.get("loop")), str(r.get("status")))
        loops = ", ".join(f"{loop} ({latest.get(loop, '-')})" for loop in spec.get("loops") or {})
        lines.append(f"- {name}: {loops or '-'}")
    try:
        open_requests = len(decisions.list_requests(Query(statuses=[DecisionStatus.PENDING], limit=MAX_PAGE)).items)
        lines.append(t("chat.summary_requests", count=open_requests))
    except DecisionError:
        pass  # the JSON run store holds no requests
    return "\n".join(lines) or t("chat.no_projects")


def _cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _ask_copilot(
    prov: dict, sys_prompt: str, message: str, scope: ChatScope | None, cancel_event: threading.Event | None
) -> tuple[str | None, str]:
    """The copilot's answer → ``(text, finish_reason)``; with ``scope`` (a logged-in user) with its tools.

    A CLI provider runs only in the sandbox, behind the chat egress proxy; with tools it reaches them over MCP with a
    token for this request. An HTTP provider gets them as function calling, run in-process as the same principal
    (ADR 0078, "Chat copilot"). Without ``scope`` there are no tools at all (ADR 0064 "Profiles")."""
    from .copilot import fncall, mcp_http  # local: the tools read through mcp_server, which imports this module

    if prov.get("cli"):
        if reason := mcp_http.cli_unavailable_reason(with_tools=scope is not None):
            raise CopilotRefused(t("chat.cli_refused", name=prov["name"], reason=reason))
        with _cli_slot(scope.user if scope else ""):
            return _ask_cli(prov, sys_prompt, message, scope, cancel_event)
    if scope is None:
        res = llm_registry.complete(
            prov, sys_prompt, message, max_tokens=_CHAT_MAX_TOKENS, timeout=_CHAT_TIMEOUT_S, cancel_event=cancel_event
        )
        return res["text"], res["finish_reason"]
    try:
        ans = fncall.answer(
            prov,
            sys_prompt,
            message,
            scope=scope,
            timeout=_CHAT_TIMEOUT_S,
            max_tokens=_CHAT_MAX_TOKENS,
            cancel_event=cancel_event,
        )
    except fncall.Cancelled:
        raise CopilotRefused(t("chat.cancelled")) from None
    return ans.text, ans.finish_reason


#: Chat CLI executions (containers or pods) one user may have at once; more are refused, so one session cannot
#: churn the sandbox runtime.
CLI_CHATS_PER_USER = 2
_cli_chats: dict[str, int] = {}
_cli_chats_guard = threading.Lock()


@contextlib.contextmanager
def _cli_slot(user: str) -> Iterator[None]:
    """A slot for one chat CLI execution of ``user`` (``""``: chats without a login share one budget)."""
    with _cli_chats_guard:
        if _cli_chats.get(user, 0) >= CLI_CHATS_PER_USER:
            raise CopilotRefused(t("chat.cli_busy", limit=CLI_CHATS_PER_USER))
        _cli_chats[user] = _cli_chats.get(user, 0) + 1
    try:
        yield
    finally:
        with _cli_chats_guard:
            _cli_chats[user] -= 1


def _ask_cli(
    prov: dict, sys_prompt: str, message: str, scope: ChatScope | None, cancel_event: threading.Event | None
) -> tuple[str | None, str]:
    """A CLI provider in the chat sandbox; with ``scope`` it reaches the tools over MCP with a token for this
    request, revoked when it ends."""
    from .copilot import mcp_http
    from .copilot import scope as copilot_scope

    common = {"max_tokens": _CHAT_MAX_TOKENS, "timeout": _CHAT_TIMEOUT_S, "cancel_event": cancel_event}
    if scope is None:
        res = llm_registry.complete(prov, sys_prompt, message, chat_sandbox=True, **common)
        return res["text"], res["finish_reason"]
    with copilot_scope.minted(scope) as token:
        access = llm_cli.McpAccess(mcp_http.endpoint_url(), token)
        res = llm_registry.complete(prov, sys_prompt, message, mcp=access, **common)
    return res["text"], res["finish_reason"]


class CopilotRefused(Exception):
    """The copilot does not answer (a CLI provider without the sandbox, a cancelled request): the message says why."""


def _llm_chat(
    message: str, cancel_event: threading.Event | None = None, req_id: str = "", tool_user: Principal | None = None
) -> str | None:
    """The copilot (active provider) answers ``message``. Without a provider → None.

    ``tool_user``: the logged-in user of a session (never auth mode ``none``, never the API token). Only then does the
    copilot get its tools, narrowed to the user's role (ADR 0030) and acting as ``chat:<user>``; otherwise it answers
    from the summary and the reply says that tools need a login.
    ``cancel_event``: if set → '⊘ cancelled' is returned (an HTTP call ends in the background, a CLI is killed)."""
    from .copilot import scope as copilot_scope
    from .copilot import tools as copilot_tools

    prov = llm_registry.active_provider()
    if not prov:
        return None
    sys_prompt = f"{t('chat.sys_prompt')}\n\n{t('chat.sys_summary_header')}\n{_context_summary(load_projects())}"
    if _cancelled(cancel_event):
        return t("chat.cancelled")
    scope = None
    if tool_user is not None and auth.mode() != auth.MODE_NONE and tool_user.role in auth.ROLES:
        scope = copilot_scope.for_user(
            tool_user,
            req_id,
            copilot_tools.tools_for(tool_user.role),
            time.monotonic() + _CHAT_TIMEOUT_S + copilot_scope.TTL_MARGIN_S,
        )
    try:
        text, finish_reason = _ask_copilot(prov, sys_prompt, message, scope, cancel_event)
    except CopilotRefused as e:
        return str(e)
    except Exception as e:
        if _cancelled(cancel_event):
            return t("chat.cancelled")
        return t("chat.llm_failed", error=e)
    if not text:
        return t("chat.llm_empty", reason=finish_reason)
    text = text.strip() + ("" if scope is not None else t("chat.tools_need_login"))
    # Spec-Vorschlag? → validieren + pfeilen. A closed fence wins; an open fence
    # at the end is a truncation that can still yield a complete, usable YAML.
    m = re.search(r"```ya?ml\n(.*?)```", text, re.S)
    truncated = False
    if not m:
        m = re.search(r"```ya?ml\n(.*)", text, re.S)
        truncated = m is not None
    if m:
        try:
            import yaml

            data2 = yaml.safe_load(m.group(1))
            if isinstance(data2, dict) and data2.get("name") and contains_masked_value(data2):
                # The tools show specs masked: applying this would write the mask over the real secret.
                text += t("chat.proposal_masked", name=data2["name"])
            elif isinstance(data2, dict) and data2.get("name"):
                name = data2["name"]
                p = spec_path(name)
                if not Path(data2.get("root", "")).is_dir():
                    return t("chat.proposal_missing_root", name=name, root=data2.get("root"), text=text)
                _validate_spec(data2)
                with _pending_guard:
                    _pending_specs[name] = (m.group(1).strip(), p)
                text += t("chat.proposal_valid", name=name, path=p)
                if truncated:
                    text += t("chat.proposal_truncated_recovered", name=name)
            elif truncated:
                text += t("chat.proposal_truncated")
        except Exception as e:
            # An unterminated fence that does not parse is still just truncated;
            # keep the actionable retry hint instead of a parse error.
            text += t("chat.proposal_truncated") if truncated else t("chat.proposal_invalid", error=e)
    return text


def _chat(
    message: str,
    project_hint: str = "",
    req_id: str = "",
    who: Principal | None = None,
    tool_user: Principal | None = None,
) -> str:
    """A chat message: a command, or the copilot. ``who`` audits commands; ``tool_user`` is the logged-in user whose
    session gives the copilot its tools (see :func:`_llm_chat`)."""
    m = message.strip()
    low = m.lower()
    parts = m.split()
    actor = who.name if who else None
    projects = load_projects()

    if low in ("help", "hilfe", "?"):
        return t("chat.help")
    if low in ("list", "liste", "projekte"):
        lines = []
        for name, spec in projects.items():
            if spec.get("_error"):
                lines.append(f"✖ {name}: {spec['_error']}")
                continue
            loops = ", ".join(spec["loops"])
            lines.append(f"● {name} — {loops}")
        return "\n".join(lines) or t("chat.no_projects")
    if low.startswith(("show ", "spec ")):
        name = parts[1] if len(parts) > 1 else project_hint
        p = spec_path(name, projects)
        if not p.is_file():
            return t("chat.no_project", name=name, available=", ".join(projects))
        return f"```yaml\n{p.read_text()}\n```"
    if low.startswith(("lauf ", "run ")):
        if len(parts) < 3:
            return t("chat.run_format")
        name, lname = parts[1], parts[2]
        if name not in projects:
            return t("chat.unknown_project", name=name)
        if lname not in (projects[name].get("loops") or {}):
            return t("chat.unknown_loop", loop=lname, available=", ".join(projects[name]["loops"]))
        return _chat_start_run(name, lname, " ".join(parts[3:]), actor=actor)
    if low in ("runs",) or low.startswith("runs "):
        proj = parts[1] if len(parts) > 1 else None
        lines = [f"{r['id']}  {r['project']}/{r['loop']}  {r['status']}" for r in list_runs(proj, 10)]
        return "\n".join(lines) or t("chat.no_runs")
    if low.startswith(("log ", "logs ")):
        if len(parts) < 2:
            return t("chat.log_format")
        rid = parts[1]
        f = None
        if config.RUNS_DIR.is_dir():
            for d in config.RUNS_DIR.iterdir():
                if (d / f"{rid}.log").is_file():
                    f = d / f"{rid}.log"
                    break
        if not f:
            return t("chat.log_not_found", run_id=rid)
        return "```\n" + "\n".join(f.read_text(encoding="utf-8").splitlines()[-40:]) + "\n```"
    if low.startswith(("approve ", "freigeben ", "reject ", "ablehnen ")) and valid_request_id(rid := _arg(parts)):
        # A decision request is never decided by a chat message (ADR proposal 0078, decision 5): link it.
        return t("chat.request_needs_page", id=rid, link=request_link(rid))
    if low.startswith(("approve ", "freigeben ")):
        rid = parts[1] if len(parts) > 1 else ""
        run_rec = get_run(rid, None)
        reply, _ = _chat_resume(run_rec["project"] if run_rec else project_hint, rid, True, actor=actor)
        return reply
    if low.startswith(("reject ", "ablehnen ")):
        rid = parts[1] if len(parts) > 1 else ""
        run_rec = get_run(rid, None)
        reply, _ = _chat_resume(run_rec["project"] if run_rec else project_hint, rid, False, actor=actor)
        return reply
    if low.startswith(_STATE_VERBS):
        return _chat_set_state(parts, actor=actor)
    if low.startswith("alert test"):
        return _chat_alert_test(parts[2] if len(parts) > 2 else None)
    if low.startswith("apply "):
        if who and not who.allows(auth.ADMIN):
            return t("chat.admin_required")
        name = parts[1]
        with _pending_guard:
            pend = _pending_specs.get(name)
        if not pend:
            return t("chat.no_proposal", name=name)
        text, p = pend
        p.write_text(text + "\n")
        _validate_spec(load_spec(p))
        with _pending_guard:
            _pending_specs.pop(name, None)
        return t("chat.spec_updated", path=p)
    # otherwise: LLM (cancellable via the in-flight registry)
    if not req_id:
        req_id = config.now_id()
    cancel_event = _register_chat(req_id)
    try:
        ans = _llm_chat(message, cancel_event, req_id, tool_user)
    finally:
        _finish_chat(req_id)
    if ans is None:
        return t("chat.no_llm", hint=t("chat.no_llm_hint"))
    return ans
