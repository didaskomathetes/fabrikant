"""Shared CLI constants and output/presentation helpers."""

from __future__ import annotations

import getpass
import os

from .. import api_tokens, config, pause
from ..decisions import api as decision_api
from ..i18n import t
from ..memory import api as memory_api
from ..runmodel import RunStatus
from ..runs import STEP_MARKS

EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_ERROR = 2
EXIT_CODES_HELP = (
    "Exit codes: 0 = ok / no regression, 1 = regression, 2 = error or inconclusive (usage, infra, waiting)."
)
# Non-terminal eval outcomes: the run has not finished, so it proves nothing either way.
INCONCLUSIVE_RUN_STATUSES = frozenset({RunStatus.NEEDS_APPROVAL, RunStatus.QUEUED, RunStatus.RUNNING})
#: ``approve|reject --wait`` poll cadence (seconds): how often the CLI re-reads the run it follows.
WAIT_POLL_S = 1.0
#: Seconds between ``--wait`` progress notices ("still waiting — is a server running?").
WAIT_NOTICE_S = 60.0

# Repeated message keys (SonarQube python:S1192): referenced as module constants.
MSG_CLI_ERROR = "cli.error"
MSG_RUN_LIMIT = "cli.run_limit"
MSG_RUN_NOT_FOUND = "chat.run_not_found"
MSG_RUN_NOT_FOUND_SHORT = "cli.run_not_found_short"
MSG_REPLAY_SIDE_EFFECTS = "cli.replay.side_effects"
MSG_APPROVE_RECORDED = "cli.approve_recorded"
MSG_MEMORY_GLOBAL = "memory.global"


def _state_note(state: str, until: str | None) -> str:
    """Marker for paused/disabled projects and loops, with the resume time of `pause --until`."""
    if state == pause.ACTIVE:
        return ""
    return f"  ⏸ {state}" + (f" (until {until})" if until else "")


def _loop_state_note(loop: dict) -> str:
    """Effective state marker; when a paused/disabled project hides the loop's own
    state or resume time, both are shown (project beats loop, ADR 0019)."""
    note = _state_note(loop["state"], loop["until"])
    own_differs = (loop["own_state"], loop["own_until"]) != (loop["state"], loop["until"])
    if own_differs and loop["own_state"] != pause.ACTIVE:
        note += f"  (own: {loop['own_state']}" + (f" until {loop['own_until']})" if loop["own_until"] else ")")
    return note


def _degraded_note(entries: list[dict]) -> str:
    """Marker for a project whose polling triggers reject their credentials.

    ``entries`` is the serialized ``trigger_health`` list of a project entry
    (``DegradedTrigger.to_dict()``), as exposed by ``_list_entries`` and JSON."""
    if not entries:
        return ""
    parts = [f"{e['trigger']} {e['repo']} HTTP {e['status']}" for e in entries]
    return "  ⚠ degraded: " + ", ".join(parts)


def _cli_actor() -> str:
    """Audit name of the local CLI caller (``started_by``/``approved_by``).

    Containerized/sandboxed callers can have no resolvable username (no
    ``USER``/``LOGNAME`` env and no passwd entry for the uid — then
    ``getpass.getuser()`` raises ``OSError``); fall back to the numeric uid so
    the audit name stays usable instead of crashing every CLI command.
    """
    try:
        return f"cli:{getpass.getuser()}"
    except (OSError, KeyError):
        uid = f"uid{os.getuid()}" if hasattr(os, "getuid") else "unknown"
        return f"cli:{uid}"


def _print_steps(rec: dict) -> None:
    """Print the step list of a run record with status mark."""
    for s in rec["steps"]:
        print(f"  {STEP_MARKS.get(s['status'], '?')} {s['name']} [{s['type']}] {s.get('summary', '')}")


def _check_state_label(state: object) -> str:
    if state == "green":
        return t("cli.check_state.green")
    if state == "red":
        return t("cli.check_state.red")
    if state == "pending":
        return t("cli.check_state.pending")
    if state == "not_started":
        return t("cli.check_state.not_started")
    if state == "neutral":
        return t("cli.check_state.neutral")
    return str(state or "")


def _print_head_checks(snapshot: dict, change: dict | None = None) -> None:
    """Show the check snapshot stored with a merge gate (or that the check state is unavailable), and optionally
    the display-only change marker against the current code-host state (#924)."""
    head = str(snapshot.get("head_sha") or "-")
    if snapshot.get("unavailable"):
        print(t("cli.head_checks_unavailable", head=head))
        return
    print(t("cli.head_checks_title", head=head))
    for check in snapshot.get("checks") or []:
        print(t("cli.head_check", name=check.get("name", ""), state=_check_state_label(check.get("state"))))
    if not change:
        return
    print(t("cli.head_checks_changed"))
    if head_change := change.get("head"):
        print(
            t(
                "cli.head_checks_changed_head",
                snapshot=head_change.get("snapshot", ""),
                current=head_change.get("current", ""),
            )
        )
    for check in change.get("checks") or []:
        name = check.get("name", "")
        before, after = check.get("snapshot"), check.get("current")
        if before is None:
            print(t("cli.head_checks_changed_appeared", name=name, current=_check_state_label(after)))
        elif after is None:
            print(t("cli.head_checks_changed_disappeared", name=name, snapshot=_check_state_label(before)))
        else:
            print(
                t(
                    "cli.head_checks_changed_check",
                    name=name,
                    snapshot=_check_state_label(before),
                    current=_check_state_label(after),
                )
            )


_REQUEST_FIELDS = (
    "id",
    "kind",
    "project",
    "status",
    "source",
    "run_id",
    "requested_at",
    "decided_by",
    "note",
    "result",
)


def _print_request_fields(detail: dict) -> None:
    """Print the scalar fields and summary of a decision request."""
    for key in _REQUEST_FIELDS:
        if detail.get(key):
            print(f"{key}: {detail[key]}")
    print(detail.get("summary", ""))
    if detail.get("stale_reason"):
        print(t("cli.request_stale", reason=detail["stale_reason"]))


def _print_review_files(review: dict) -> None:
    """Print the reviewed files and their patches."""
    for f in review.get("files") or []:
        mark = t("cli.request_protected") if f.get("protected") else ""
        print(f"=== {f['path']} {mark} (+{f['additions']} -{f['deletions']})")
        print(f["patch"])


def _print_request_review(detail: dict) -> None:
    """Print the review section of a decision request."""
    review = detail.get("review") or {}
    if isinstance(review.get("head_checks"), dict):
        _print_head_checks(review["head_checks"], review.get("head_checks_change"))
    if review.get("message"):
        print("\n" + review["message"] + "\n")
    _print_review_files(review)
    if detail.get("kind") == "memory_change":
        _print_memory_review(review)
    if review.get("diff") is not None:  # spec_change: the whole diff of the spec file (secret values masked)
        if detail.get("response_refused"):
            print(t("cli.request_decided_elsewhere", reason=detail["response_refused"]))
        spec = review.get("spec") or {}
        print(f"=== {spec.get('path', '')} ({spec.get('source', '')})")
        print("\n".join(review["diff"]))


def _print_request(detail: dict) -> None:
    """``requests show``: the request, its decision and the review — for git_push the whole patch."""
    _print_request_fields(detail)
    _print_request_review(detail)


def _print_memory_review(review: dict) -> None:
    """``requests show`` of a ``memory_change``: the entry old and new, the body diff and similar entries."""
    shown = review.get("new") or review.get("base") or {}
    print(f"=== {review.get('op')} {review.get('memory_id')} ({review.get('project') or t('memory.global')})")
    print(f"{shown.get('kind', '')}: {shown.get('title', '')}")
    if review.get("changes"):
        print(t("cli.memory_changes", fields=", ".join(review["changes"])))
    if review.get("body_diff"):
        print("\n".join(review["body_diff"]))
    for entry in review.get("similar") or []:
        print(t("cli.memory_similar", id=entry["memory_id"], title=entry["title"]))


def _print_memory_list(args) -> None:
    """``memory list``: print the filtered current memories."""
    params = {"status": args.status or "", "project": args.project or "", "kind": args.kind or ""}
    for item in memory_api.list_payload(params)["items"]:
        where = item["project"] or t(MSG_MEMORY_GLOBAL)
        print(f"{item['memory_id']}  v{item['version']}  {item['status']}  {item['kind']}  {where}  {item['title']}")


def _print_memory_detail(memory_id: str) -> None:
    """``memory show ID``: print every version and open change request of a memory."""
    detail = memory_api.detail_payload(memory_id)
    for version in detail["history"]:
        print(
            f"--- v{version['version']} {version['status']} {version['created_at']} "
            f"({version['created_by']}, {t('cli.memory_approved_by', by=version['approved_by'])})"
        )
        print(f"{version['kind']}: {version['title']}\n{version['body']}")
    for req in detail["open_requests"]:
        print(t("cli.memory_open_request", id=req["id"], summary=req["summary"]))


def _print_request_list(args) -> None:
    """``requests list``: print the filtered decision requests."""
    params = {"status": args.status or "", "project": args.project or "", "kind": args.kind or ""}
    for item in decision_api.list_payload(params)["items"]:
        where = item["project"] or "-"
        print(f"{item['id']}  {item['status']}  {item['kind']}  {where}  {item['requested_at']}  {item['summary']}")


def _print_tokens(tokens: list[api_tokens.ApiToken]) -> None:
    if not tokens:
        print(t("cli.no_tokens"))
        return
    now = config.utcnow()
    for token in tokens:
        expires = token.expires_at.date().isoformat() if token.expires_at else "-"
        used = token.last_used_at.isoformat(timespec="seconds") if token.last_used_at else "-"
        print(f"{token.id}  {token.user:<16} {token.status(now):<8} expires {expires:<10} used {used}  {token.name}")


def _fetch_json_payload(res) -> dict:
    """Serialize a fetch result for ``fetch --json``."""
    return {
        "url": res.url,
        "status": res.status,
        "reason": res.reason,
        "content_type": res.content_type,
        "fetched_at": res.fetched_at,
        "source_path": str(res.source_path) if res.source_path else None,
        "findings": [{"rule": f.rule, "severity": f.severity, "snippet": f.snippet} for f in res.findings],
    }


def _print_fetch_result(res, loop_note: str | None) -> None:
    """Print the human-readable fetch outcome."""
    print(f"{res.status.upper():<14} {res.url}")
    if loop_note:
        print(f"  {loop_note}")
    if res.reason:
        print(f"  reason: {res.reason}")
    if res.findings:
        print(f"  findings: {len(res.findings)}")
        for f in res.findings:
            print(f"    {f.severity:<11} {f.rule}: {f.snippet}")
    if res.source_path:
        print(f"  -> {res.source_path}")
