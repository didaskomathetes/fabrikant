"""CLI: list, validate, project add, run, replay, runs, serve, approve, reject, pause/resume/disable, chat, alert."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path
from typing import NoReturn

from . import (
    api_tokens,
    auth,
    cancellation,
    config,
    pause,
    profiles,
    retry_chains,
    sandbox,
    scaffold,
    secrets,
    spec_env,
    spec_snapshot,
    spec_sources,
    specschema,
    templates,
    trigger_health,
)
from .chat import (
    _append_run_log,
    _approval_detail,
    _chat,
    _chat_alert_test,
    decide_run_gate,
    pending_request,
    runs_waiting_on_decided,
)
from .decisions import api as decision_api
from .decisions import human_input, step_run
from .decisions import service as decision_service
from .decisions.model import Actor, DecisionError, DecisionRequest
from .decisions.runlink import external_request_link, waiting_on
from .engine import EnqueueError, end_rejected_gate, reject_run, run_loop, set_decision_waker, start_priority_run
from .failures import parse_kind
from .golden import (
    GoldenError,
    capture_golden,
    current_mark,
    eval_report,
    get_golden,
    golden_for_run,
    load_goldens,
    run_eval,
    save_golden,
)
from .i18n import t
from .launcher.inprocess import run_request
from .logsetup import CLI_DEFAULT_LEVEL, configure_logging
from .memory import api as memory_api
from .replay import ReplayEnvironmentError, ReplayError, diff_runs, replay_run
from .runmodel import FAILED_RUN_STATUSES, DecisionStatus, RunStatus
from .runrequest import RUN_REQUEST_ENV, RunRequest
from .runs import STEP_MARKS, claim_run, display_status, export_run, get_run, list_runs, show_run
from .runstore import STORE, PreconditionError, RunStoreError
from .server import serve
from .specs import collect_projects, identity_warnings, load_projects, load_spec, run_var_conflict

# Exit codes of `golden` / `eval`: a real regression must be distinguishable from infrastructure errors.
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


def cmd_init(args):
    """Scaffold a user project directory (ADR 0069)."""
    dest = Path(args.dir)
    created = scaffold.init_project(dest)
    for path in created:
        print(t("cli.init_created", path=path))
    if not created:
        print(t("cli.init_nothing", dir=dest.resolve()))
    print(t("cli.init_next", dir=dest.resolve()))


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


def _loop_entry(name: str, lname: str, ldef: dict) -> dict:
    """One list row for a loop: effective state plus the loop's own state (ADR 0019)."""
    own = pause.get_state(name, lname)
    return {
        "name": lname,
        "description": ldef.get("description", ""),
        "triggers": [t.get("type", "?") for t in ldef.get("triggers") or []],
        **pause.effective_state_detail(name, lname),
        "own_state": own["state"],
        "own_until": own["until"],
    }


def _degraded_note(entries: list[dict]) -> str:
    """Marker for a project whose polling triggers reject their credentials.

    ``entries`` is the serialized ``trigger_health`` list of a project entry
    (``DegradedTrigger.to_dict()``), as exposed by ``_list_entries`` and JSON."""
    if not entries:
        return ""
    parts = [f"{e['trigger']} {e['repo']} HTTP {e['status']}" for e in entries]
    return "  ⚠ degraded: " + ", ".join(parts)


def _list_entries() -> list[dict]:
    """Projects with their loops and effective run states (pause.py, ADR 0019).

    ``degraded``/``trigger_health`` come from persisted trigger polls
    (``trigger_health.py``); a rejected token is visible here even when the
    scheduler log is not being watched."""
    entries = []
    degraded_by_project = trigger_health.entries_by_project()  # one read, not one per project
    for name, spec in load_projects().items():
        repo = spec.get("repo") or {}
        degraded = degraded_by_project.get(name, [])
        entries.append(
            {
                "name": name,
                "error": spec.get("_error"),
                "description": spec.get("description", ""),
                "branch": repo.get("branch"),
                "degraded": bool(degraded),
                "trigger_health": [e.to_dict() for e in degraded],
                "loops": [_loop_entry(name, lname, ldef) for lname, ldef in spec.get("loops", {}).items()],
                **pause.effective_state_detail(name),
            }
        )
    return entries


def cmd_list(args):
    """Lists projects and loops, with paused/disabled state and resume time (ADR 0019).

    ``--json`` prints the same data as JSON (state per project and loop, plus
    whether polling triggers are degraded).
    """
    if getattr(args, "json", False):
        print(json.dumps({"projects": _list_entries()}, indent=2, ensure_ascii=False))
        return
    for e in _list_entries():
        if e["error"]:
            print(f"✖ {e['name']}: {e['error']}")
            continue
        branch = f"  @ {e['branch']}" if e["branch"] else ""
        print(
            f"● {e['name']}  {e['description']}{branch}{_state_note(e['state'], e['until'])}"
            f"{_degraded_note(e['trigger_health'])}"
        )
        for loop in e["loops"]:
            trigs = ", ".join(loop["triggers"])
            print(f"    - {loop['name']}  [{trigs}]  {loop['description']}{_loop_state_note(loop)}")


def _validate_project(name: str, spec: dict, *, offline: bool) -> bool:
    """Print the validation result of one loaded project; return whether it is valid."""
    if spec.get("_error"):
        print(f"✖ {name}:\n   {spec['_error']}")
        return False
    ok = True
    for error in spec_snapshot.snapshot_errors(spec):
        print(f"✖ {name}: {error}")
        ok = False
    print(t("cli.validate_loops", name=name, n=len(spec["loops"])))
    for key in specschema.unknown_keys(spec):
        print(t("cli.unknown_spec_key", name=name, key=key))
    for warning in identity_warnings(spec, check_push=not offline):
        print(f"  ⚠ {name}: {warning}")
    _warn_missing_env(name, spec)
    if not offline:
        _warn_connection_refs(name, spec)
    return ok


def _warn_missing_env(name: str, spec: dict) -> None:
    """Warn about spec-referenced env variables the run environment will not provide."""
    missing = spec_env.missing_env_references(spec, spec_env.configured_run_env_names(spec=spec))
    if missing:
        print(f"  ⚠ {name}: {spec_env.missing_env_message(missing, hint=False)}")


def cmd_validate(args):
    """Validate specs; exit 1 on errors. ``specs``: only these files instead of all sources,
    ``--offline``: without host-dependent checks (project ``root`` need not exist — CI)."""
    files = [Path(f) for f in args.specs] or None
    projects, conflicts = collect_projects(files, check_root=not args.offline)
    ok = not conflicts
    for msg in conflicts:
        print(f"✖ {msg}")
    for name, spec in projects.items():
        ok = _validate_project(name, spec, offline=args.offline) and ok
    sys.exit(0 if ok else 1)


def _warn_connection_refs(name: str, spec: dict) -> None:
    """Unknown ``connection:`` names as a warning (connections are host state, ADR 0052)."""
    from . import connections

    try:
        problems = connections.unknown_references(spec)
    except Exception as e:  # DB not reachable or similar: validate should not fail because of that
        print(t("cli.connections_unchecked", name=name, error=e))
        return
    for msg in problems:
        print(f"  ⚠ {name}: {msg}")


def cmd_project(args):
    """project add <repo-path> [--paused] — register a target repo with `.fabrikant/fabrikant.yaml` (ADR 0047)."""
    try:
        spec = spec_sources.register_target(args.path, paused=args.paused, actor=_cli_actor())
    except ValueError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(t("cli.registered", spec=spec))
    if args.paused:
        print(t("cli.project_paused", project=load_spec(spec)["name"]))


def _print_template_list() -> None:
    """``template list``: print every template, exiting non-zero if one is broken."""
    broken = False
    for tpl in templates.list_templates():
        if tpl.error:
            broken = True
            print(t("templates.list_error", name=tpl.name, source=tpl.source, error=tpl.error))
            continue
        print(t("templates.list_ok", name=tpl.name, source=tpl.source, description=tpl.description))
        print(t("templates.list_required", items=", ".join(tpl.required) or t("templates.list_none")))
        if tpl.defaults:
            print(t("templates.list_defaults", items=", ".join(tpl.defaults)))
    if broken:
        sys.exit(1)


def _create_template(args) -> None:
    """``template create NAME``: scaffold a new project spec from a template."""
    project = args.project or args.name
    out = args.out or str(config.PROJECTS_DIR)
    try:
        path = templates.scaffold_spec(args.name, project, out, force=args.force)
    except (ValueError, FileExistsError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(t("templates.created", path=path, project=project))


def cmd_template(args):
    """template list / template create — template library (ADR 0067)."""
    if args.template_cmd == "list":
        _print_template_list()
        return
    _create_template(args)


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


def _report_enqueue_error(project: str, loop: str, run_id: str, error: Exception) -> NoReturn:
    """Report a documented enqueue failure (worker start or store write) and exit.

    If the record was nevertheless persisted — a store error after the commit, or the
    dispatcher already claimed/finished the run — report the record's actual status with
    its id instead of claiming failure for a run the store holds. Only a record in a
    failed status makes the command fail.
    """
    rec = get_run(run_id, project)
    if rec:
        status = str(rec.get("status", ""))
        if status == RunStatus.QUEUED.value:
            print(
                t(
                    "cli.run_queued_after_error",
                    project=project,
                    loop=loop,
                    run_id=run_id,
                    status=status,
                    error=error,
                )
            )
            sys.exit(0)
        print(
            t(
                "cli.run_persisted_after_error",
                project=project,
                loop=loop,
                run_id=run_id,
                status=status,
                error=error,
            )
        )
        sys.exit(1 if status in FAILED_RUN_STATUSES else 0)
    print(t(MSG_CLI_ERROR, error=error))
    sys.exit(1)


def _enqueue_dispatcher_run(args, vars: dict) -> NoReturn:
    """Dispatcher mode (ADR 0102): the CLI only enqueues; `fabrikant dispatch` claims and executes."""
    run_id = config.new_run_id(args.loop)
    try:
        start_priority_run(
            args.project,
            args.loop,
            "cli",
            run_id=run_id,
            note=args.note or "",
            initial_vars=vars or None,
            actor=_cli_actor(),
        )
    except (EnqueueError, RunStoreError) as e:
        # The documented failures of the enqueue path (worker start, store write); anything
        # else is a programming error and must surface as a traceback, not a CLI error.
        _report_enqueue_error(args.project, args.loop, run_id, e)
    print(t("cli.run_queued", project=args.project, loop=args.loop, run_id=run_id))
    sys.exit(0)


def _parse_run_vars(raw_vars: list[str]) -> dict:
    """Parse ``--var K=V`` arguments; exit 1 on a malformed value."""
    vars = {}
    for kv in raw_vars:
        if "=" not in kv:
            print(t("cli.var_format", kv=kv))
            sys.exit(1)
        k, v = kv.split("=", 1)
        vars[k] = v
    return vars


def _validate_run_request(args, vars: dict) -> None:
    """Reject a run that conflicts with the spec or is manually blocked."""
    # A --var that names a spec `vars:` key would be silently ignored (spec_expand substitutes it
    # when the spec loads) — refuse the run before any claim is taken (no --force).
    conflict = run_var_conflict(args.project, vars)
    if conflict:
        print(t(MSG_CLI_ERROR, error=t("runs.var_is_spec_var", var=conflict)))
        sys.exit(1)
    blocked = pause.manual_block_reason(args.project, args.loop)
    if blocked:
        print(t(MSG_CLI_ERROR, error=blocked))
        sys.exit(1)


def _run_claimed_loop(args, vars: dict, claim) -> dict:
    """Execute a claimed run, print its summary and exit with its status code."""
    try:
        rec = run_loop(
            args.project,
            args.loop,
            trigger="cli",
            note=args.note or "",
            initial_vars=vars or None,
            held_scope=claim.scope,
            actor=_cli_actor(),
        )
    except Exception as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    finally:
        claim.release()
    print(f"{rec['status'].upper()}  {rec['project']}/{rec['loop']}  ({rec['id']})")
    _print_steps(rec)
    if rec["status"] == "needs_approval":
        print(_approval_detail(rec.get("approval") or {}))
    sys.exit(0 if rec["status"] == "pass" else 1)


def cmd_run(args):
    vars = _parse_run_vars(args.var)
    _validate_run_request(args, vars)
    if config.execution_is_dispatcher():
        # Dispatcher mode (ADR 0102): like every other start path the CLI only enqueues — the
        # dispatcher claims the record and executes it (the run-slot claim happens there, not here).
        # Executing in this process would bypass the dispatcher and run without its sandbox env.
        _enqueue_dispatcher_run(args, vars)
    claim = claim_run(args.project, args.loop, vars or None)
    if claim is None:
        print(t(MSG_RUN_LIMIT, project=args.project, loop=args.loop))
        sys.exit(1)
    _run_claimed_loop(args, vars, claim)


def cmd_dispatch(_args):
    """Standalone dispatcher: claim queued runs from the store and start them (no HTTP, no listening port)."""
    from .dispatch import Dispatcher

    try:
        dispatcher = Dispatcher()
    except (ValueError, RunStoreError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    previous = {}

    def _stop(_signum, _frame):
        dispatcher.request_stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError):  # not the main thread: no signal handlers
            previous[sig] = signal.signal(sig, _stop)
    try:
        dispatcher.run_forever()
    except RunStoreError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    finally:
        dispatcher.stop()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def cmd_run_job(_args):
    """Orchestrator container entrypoint: read the run request from the environment and run it."""
    raw = os.environ.get(RUN_REQUEST_ENV, "").strip()
    if not raw:
        print(t("cli.run_job.missing_request", var=RUN_REQUEST_ENV))
        sys.exit(1)
    try:
        request = RunRequest.from_json(raw)
    except ValueError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    try:
        rec = run_request(request)
    except Exception as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(f"{rec['status'].upper()}  {rec['project']}/{rec['loop']}  ({rec['id']})")


def _print_steps(rec: dict) -> None:
    """Print the step list of a run record with status mark."""
    for s in rec["steps"]:
        print(f"  {STEP_MARKS.get(s['status'], '?')} {s['name']} [{s['type']}] {s.get('summary', '')}")


def _confirm_replay(args) -> bool:
    """Confirmation before the real re-run: `--yes` skips it; without a TTY and without `--yes` it aborts."""
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        print(t("cli.replay.no_tty"))
        return False
    return input(t("cli.replay.confirm", run_id=args.run_id)).strip().lower() in ("y", "yes", "j", "ja")


def cmd_replay(args):
    """Replay: re-run a finished run with pinned inputs (ADR 0061)."""
    orig = get_run(args.run_id, args.project)
    if orig is None:
        print(t("cli.replay.run_not_found", run_id=args.run_id))
        sys.exit(1)
    project, loop = orig["project"], orig["loop"]
    allow_unknown = getattr(args, "allow_unknown_environment", False)
    if allow_unknown and sandbox.SandboxEnvironment.from_dict(orig.get("sandbox")) is None:
        print(t("replay.sandbox_unknown", run_id=args.run_id))
    blocked = pause.manual_block_reason(project, loop)
    if blocked:
        print(t(MSG_CLI_ERROR, error=blocked))
        sys.exit(1)
    print(t(MSG_REPLAY_SIDE_EFFECTS))
    if not _confirm_replay(args):
        print(t("cli.replay.aborted"))
        sys.exit(1)
    claim = claim_run(project, loop, orig.get("vars"))  # same issue/PR → dedup + exclusive_group
    if claim is None:
        print(t("cli.replay.busy", project=project, loop=loop))
        sys.exit(1)
    try:
        orig, rec = replay_run(
            args.run_id,
            project=project,
            actor=_cli_actor(),
            held_scope=claim.scope,
            original=orig,
            allow_unknown_environment=allow_unknown,
        )
    except ReplayEnvironmentError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(EXIT_ERROR)
    except Exception as e:  # ReplayError (not replaceable) and engine errors are reported the same way
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    finally:
        claim.release()
    print(f"{rec['status'].upper()}  {rec['project']}/{rec['loop']}  ({rec['id']})  [replay of {orig['id']}]")
    _print_steps(rec)
    print()
    print(diff_runs(orig, rec))
    sys.exit(0 if rec["status"] == "pass" else 1)


def _capture_golden_command(args) -> None:
    """``golden capture``: capture a run as a named golden and save it."""
    try:
        g = capture_golden(args.project, args.loop, args.run_id)
        gname = args.name or args.loop
        other = current_mark(args.project, args.run_id)
        if other and other != gname and not getattr(args, "force", False):
            # A run carries at most one golden name (ADR 0068): re-marking would drop the other mark.
            print(t("cli.golden_other_mark", run=args.run_id, other=other, name=gname))
            sys.exit(EXIT_ERROR)
        p = save_golden(args.project, gname, g)
        print(f"✔ golden '{args.name or args.loop}' for {args.project}/{args.loop} from run {args.run_id} → {p}")
    except GoldenError as e:
        print(f"Error: {e}")
        sys.exit(EXIT_ERROR)


def _show_goldens(args) -> None:
    """``golden show [NAME]``: print the selected or all goldens of a project."""
    try:
        goldens = {args.name: get_golden(args.project, args.name)} if args.name else load_goldens(args.project)
    except GoldenError as e:
        print(f"Error: {e}")
        sys.exit(EXIT_ERROR)
    if not goldens:
        print(f"(no goldens for {args.project})")
        return
    for n, g in goldens.items():
        exp = g.get("expect", {})
        print(f"{n}  loop={g.get('loop')}  baseline={g.get('baseline_run')}  spec={str(g.get('spec_hash', ''))[:12]}")
        for s in exp.get("steps", []):
            print(f"    - {s.get('name')} [{s.get('status')}]  verdict={s.get('verdict') or '—'}")
        print(f"    status={exp.get('status')}")


def cmd_golden(args):
    """Golden runs (roadmap #130): ``capture`` pins a golden, ``show`` lists them.

    Exit codes: ``EXIT_OK`` on success, ``EXIT_ERROR`` on usage/infrastructure errors."""
    if args.golden_cmd == "capture":
        _capture_golden_command(args)
        return
    _show_goldens(args)


def _confirm_eval(args) -> bool:
    """Confirm before the real eval re-run: ``--yes`` skips; without a TTY and without ``--yes`` it aborts."""
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        print("Aborted: no interactive input — confirm explicitly with --yes/-y.")
        return False
    return input(f"Re-run loop {args.project}/{args.loop} for real now (eval)? [y/N] ").strip().lower() in (
        "y",
        "yes",
        "j",
        "ja",
    )


def _resolve_eval_from_golden_run(golden_run: str) -> tuple[str, str, str, dict]:
    """Resolve project/loop/name from a run marked as a golden (ADR 0068)."""
    resolved = golden_for_run(golden_run)
    if resolved is None:
        print(f"Error: run {golden_run!r} is unknown or not marked as a golden")
        sys.exit(EXIT_ERROR)
    project, name = resolved
    g = get_golden(project, name)
    if g.get("baseline_run") != golden_run:  # the mark is stale: the golden was re-captured
        print(
            f"Error: run {golden_run!r} is no longer the baseline of golden {name!r} "
            f"(current baseline: {g.get('baseline_run')!r})"
        )
        sys.exit(EXIT_ERROR)
    return project, g["loop"], name, g


def _resolve_eval_target(args) -> tuple[str, str, str, dict]:
    """Resolve the eval arguments (positional or ``--golden``) to project, loop, name and golden."""
    golden_run = getattr(args, "golden_run", None)
    if golden_run is not None and not golden_run.strip():
        print(t("cli.eval_empty_golden"))
        sys.exit(EXIT_ERROR)
    if golden_run and (args.project or args.loop or args.name):
        print("Error: --golden RUN_ID resolves project/loop/name itself; do not combine it with them")
        sys.exit(EXIT_ERROR)
    try:
        if golden_run:
            return _resolve_eval_from_golden_run(golden_run)
        if not (args.project and args.loop):
            print("Error: provide `project loop` or `--golden RUN_ID`")
            sys.exit(EXIT_ERROR)
        project, loop = args.project, args.loop
        name = args.name or loop
        g = get_golden(project, name)
        return project, g["loop"], name, g
    except (GoldenError, KeyError) as e:
        print(f"Error: {e}")
        sys.exit(EXIT_ERROR)


def _confirm_eval_start(args, project: str, loop: str) -> None:
    """Refuse blocked runs/missing confirmation before an eval re-run starts."""
    blocked = pause.manual_block_reason(project, loop)
    if blocked:
        print(f"Error: {blocked}")
        sys.exit(EXIT_ERROR)
    print(t(MSG_REPLAY_SIDE_EFFECTS))
    if not _confirm_eval(args):
        print("Aborted.")
        sys.exit(EXIT_ERROR)


def _eval_baseline(args, project: str, name: str, g: dict) -> dict | None:
    """Load the golden's baseline run and warn when its sandbox environment is unknown."""
    baseline = get_run(g.get("baseline_run", ""), project)  # its issue/PR is what the eval works on
    if baseline is None:
        print(t("cli.eval_baseline_unreadable"))
    if getattr(args, "allow_unknown_environment", False) and (
        sandbox.SandboxEnvironment.from_dict(g.get("sandbox")) is None
        or (baseline is not None and sandbox.SandboxEnvironment.from_dict(baseline.get("sandbox")) is None)
    ):
        print(t("golden.sandbox_unknown", name=name))
    return baseline


def _run_eval_command(args, project: str, loop: str, name: str, baseline: dict | None):
    """Claim the run slot, execute the eval and always release the claim."""
    claim = claim_run(project, loop, (baseline or {}).get("vars"))
    if claim is None:
        print(t(MSG_RUN_LIMIT, project=project, loop=loop))
        sys.exit(EXIT_ERROR)
    try:
        return run_eval(
            project,
            loop,
            name,
            actor=_cli_actor(),
            held_scope=claim.scope,
            allow_unknown_environment=getattr(args, "allow_unknown_environment", False),
        )
    except (GoldenError, ReplayError) as e:
        print(f"Error: {e}")
        sys.exit(EXIT_ERROR)
    except Exception:
        # Keep the traceback visible, but never let a crash look like a regression (exit 1).
        traceback.print_exc()
        sys.exit(EXIT_ERROR)
    finally:
        claim.release()


def _report_eval(record: dict, name: str, golden: dict, baseline: dict, diffs) -> None:
    """Print the eval report and exit with the regression/inconclusive/ok exit code."""
    print(f"eval  {record['project']}/{record['loop']}  ({record['id']})  [golden {name}]")
    _print_steps(record)
    print()
    print(eval_report(golden, baseline, record, diffs))
    if record.get("status") in INCONCLUSIVE_RUN_STATUSES:
        print(f"inconclusive: eval run is waiting for approval (status {record.get('status')})")
        sys.exit(EXIT_ERROR)
    sys.exit(EXIT_REGRESSION if diffs else EXIT_OK)


def cmd_eval(args):
    """Eval (roadmap #130): compare a loop re-run against its golden baseline.

    Two forms: ``fabrikant eval <project> <loop> [--name NAME]`` or
    ``fabrikant eval --golden <run-id>`` (resolves project/loop/name from the run
    store's golden mark, ADR 0068).

    Exit codes: ``EXIT_OK`` no regression, ``EXIT_REGRESSION`` real diffs against the golden,
    ``EXIT_ERROR`` infrastructure/usage problem or inconclusive run (e.g. waiting for approval)."""
    project, loop, name, g = _resolve_eval_target(args)
    _confirm_eval_start(args, project, loop)
    baseline = _eval_baseline(args, project, name, g)
    golden, baseline, record, diffs = _run_eval_command(args, project, loop, name, baseline)
    _report_eval(record, name, golden, baseline, diffs)


def cmd_runs(args):
    """Run history; `show`/`export` show a single run (record + session log)."""
    if args.runs_cmd == "show":
        out = show_run(args.run_id, args.show_project)
        if out is None:
            print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
            sys.exit(1)
        print(out)
        return
    if args.runs_cmd == "export":
        rec = export_run(args.run_id, args.export_project)
        if rec is None:
            print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
            sys.exit(1)
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return
    for r in list_runs(args.project, args.limit):
        kind = f"  [{parse_kind(r.get('failure_kind')).value}]" if r["status"] in FAILED_RUN_STATUSES else ""
        print(f"{r['id']}  {r['project']}/{r['loop']}  {display_status(r):<6} {r.get('trigger', '')}{kind}")


def cmd_serve(args):
    try:
        serve(args.port, args.host)
    except (auth.AuthError, sandbox.SandboxError, ValueError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def cmd_mcp(args):
    # fabrikant as an MCP stdio server (Roadmap #132): runs, specs, approvals for
    # any MCP-capable agent. Long-lived process — the client keeps the pipe open.
    # Imported lazily: the MCP SDK is heavy and only this subcommand needs it.
    from . import mcp_server

    options = mcp_server.McpOptions.from_env(
        read_only=args.read_only,
        allow_approvals=args.allow_approvals,
        allow_spec_write=args.allow_spec_write,
    )
    mcp_server.serve_stdio(options)


def cmd_memory_gateway(args):
    """Run the memory gateway service (ADR 0095, #632): MCP over streamable HTTP, reads forwarded to the server."""
    from .memory import gateway_service

    try:
        gateway_service.serve()
    except (ValueError, OSError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _decided_request_reply(project: str, run: dict, request_id: str, decided: DecisionRequest) -> tuple[str, bool]:
    """Reply for a run whose request is already decided: end a rejected gate, or report the deferred wake."""
    if not decided.is_open and decided.status is not DecisionStatus.APPROVED:
        # Already decided, only its wake was lost. Ending a run whose request was not approved is
        # bookkeeping only (no step runs), so do it here and say so; an approved request is left for
        # the server's sweep to resume — the CLI records nothing new and executes nothing.
        if step_run.ends_run(decided):  # rejected, stale, withdrawn or failed: the run ends there, it does not resume
            with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
                end_rejected_gate(project, run, decided, lambda msg: _append_run_log(project, run["id"], msg))
            return t("chat.gate_ended", run_id=run["id"], id=request_id, status=decided.status), False
        return t("chat.request_decided_resuming", run_id=run["id"], id=request_id), False
    return t("chat.run_waits_on_request", run_id=run["id"], link=external_request_link(request_id)), False


def _record_request_decision(project: str, run: dict) -> tuple[str, bool]:
    """Record an approve/reject decision for a run waiting on a decision request."""
    request_id = waiting_on(run)
    try:
        decided = decision_service.get(request_id)
    except DecisionError as e:
        return t(MSG_CLI_ERROR, error=e), False
    return _decided_request_reply(project, run, request_id, decided)


def _record_approval_decision(project: str, run: dict, run_id: str, approve: bool, note: str) -> tuple[str, bool]:
    """Record an approve/reject decision for a pre-stage-2 approval gate (no request of its own)."""
    detail = _approval_detail(run.get("approval") or {})
    if not approve:
        # Atomic rejection (rules out a concurrent resume, ADR 0034) incl. cleanup
        # and retry-chain booking; the note says why (decision_note).
        try:
            run = reject_run(project, run, _cli_actor(), lambda msg: _append_run_log(project, run_id, msg), note=note)
        except PreconditionError as e:
            return t("chat.cannot_reject", run_id=run["id"], error=e), False
        return t("chat.rejected", run_id=run["id"], detail=detail), True
    try:
        STORE.mark_approval_queued(project, run_id, run, _cli_actor())
    except PreconditionError as e:
        return t("chat.cannot_approve", run_id=run["id"], error=e), False
    return t(MSG_APPROVE_RECORDED, run_id=run["id"]), True


def _record_decision_result(project: str, run_id: str, approve: bool, note: str = "") -> tuple[str, bool]:
    """Like :func:`_record_decision`, also returning whether this call recorded a decision."""
    run = get_run(run_id, project)
    if not run:
        return t(MSG_RUN_NOT_FOUND, run_id=run_id), False
    if run["status"] != "needs_approval":
        return t("chat.not_needs_approval", run_id=run["id"], status=run["status"]), False
    if waiting_on(run):
        return _record_request_decision(project, run)
    return _record_approval_decision(project, run, run_id, approve, note)


def _record_decision(project: str, run_id: str, approve: bool, note: str = "") -> str:
    """Record the decision of a pre-stage-2 run gate (no request of its own) — never execute the run here.

    The CLI process may end at any moment; a long step resumed in it would be orphaned (#605). An approval is
    therefore stored as ``approval_queued`` (the marker the server's resume worker / periodic
    :func:`fabrikant.chat.requeue_approved_runs` picks up, as for a UI/API approval) and a rejection ends the run
    (bookkeeping only, no step runs). A run that waits on a request is decided there (:func:`_decide_gate`)."""
    return _record_decision_result(project, run_id, approve, note)[0]


def _cli_wake(req: DecisionRequest) -> None:
    """Waker for the CLI's decision commands (ADR 0099): ``fabrikant approve|reject`` and
    ``fabrikant requests approve|reject|answer`` end a gate that was not approved (a rejected, stale, withdrawn or
    failed ``step_run`` request) in this process through :func:`end_rejected_gate` — bookkeeping only, it runs no
    step. Every resume is deferred to the server's periodic requeue (:func:`fabrikant.chat.requeue_approved_runs`):
    a resume in this process would run the long step here and orphan it when the CLI exits (#605)."""
    if not req.run_id or not req.project or req.is_open or not step_run.ends_run(req):
        return
    project = req.project
    run = get_run(req.run_id, project)
    if not run or waiting_on(run) != req.id:
        return
    with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
        end_rejected_gate(project, run, req, lambda msg: _append_run_log(project, run["id"], msg))


def _wait_for_run(project: str, run_id: str, timeout: float | None = None) -> dict | None:
    """``approve|reject --wait``: follow the run (executed by the server) until it reaches a terminal status,
    then print its steps. Periodically says it is still waiting (a missing server is the usual reason); with
    ``timeout`` (seconds) gives up then. Returns the final record (``None`` if the run vanished or timed out)."""
    rec = get_run(run_id, project)
    started = time.monotonic()
    next_notice = WAIT_NOTICE_S
    while rec is not None and rec["status"] in INCONCLUSIVE_RUN_STATUSES:
        elapsed = time.monotonic() - started
        if timeout is not None and elapsed >= timeout:
            print(t("cli.wait_timeout", run_id=run_id, status=rec["status"], timeout=f"{timeout:g}"))
            return None
        if elapsed >= next_notice:
            print(t("cli.wait_still_waiting", run_id=run_id, status=rec["status"], seconds=int(elapsed)))
            next_notice += WAIT_NOTICE_S
        time.sleep(WAIT_POLL_S)
        rec = get_run(run_id, project)
    if rec is None:
        print(t(MSG_RUN_NOT_FOUND, run_id=run_id))
        return None
    _print_steps(rec)
    print(f"■ {rec['status'].upper()} — {rec['loop']}")
    return rec


def _wake_sync(req: DecisionRequest) -> None:
    """In-process waker for a run executing in this process (the engine waker registered in :func:`main`, for a
    gate decided while its run was still pausing, and the tests' stand-in for the server's waker): wake the run
    that waits on the decided request here — resume it, or end it ``rejected`` if its ``step_run`` request was
    not approved. The CLI's decision commands must not use it (ADR 0099): they use :func:`_cli_wake` — ending
    a rejected gate in-process, deferring resumes to the server — so a long resumed step is never orphaned by
    the CLI exiting."""
    project = req.project
    run = get_run(req.run_id, project) if req.run_id and project else None
    if not project or not run or waiting_on(run) != req.id:
        return
    if step_run.ends_run(req):
        with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
            end_rejected_gate(project, run, req, lambda msg: _append_run_log(project, run["id"], msg))
        return
    claim = claim_run(project, run["loop"], run.get("vars"), exclude_run_id=run["id"])
    if claim is None:
        print(t("cli.run_limit_resume", project=project, loop=run["loop"]))
        return
    try:
        rec = run_loop(project, run["loop"], trigger="approve", resume_id=run["id"], held_scope=claim.scope)
        _print_steps(rec)
        print(f"■ {rec['status'].upper()} — {run['loop']}")
    finally:
        claim.release()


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


def cmd_memory(args):
    """Project memories (ADR 0079): list | show <id> (every version).
    Memories are written through ``memory_change`` decision requests only (``fabrikant requests``)."""
    try:
        if args.action == "list":
            _print_memory_list(args)
            return
        if not args.id:
            print(t("cli.memory_id_required"))
            sys.exit(2)
        if args.action == "show":  # the only other action
            _print_memory_detail(args.id)
    except (DecisionError, ValueError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _print_request_list(args) -> None:
    """``requests list``: print the filtered decision requests."""
    params = {"status": args.status or "", "project": args.project or "", "kind": args.kind or ""}
    for item in decision_api.list_payload(params)["items"]:
        where = item["project"] or "-"
        print(f"{item['id']}  {item['status']}  {item['kind']}  {where}  {item['requested_at']}  {item['summary']}")


def _request_response(args) -> tuple[str | None, bool]:
    """Resolve the response value and give-up flag for ``requests approve/reject/answer``."""
    give_up = args.action == "reject"  # the explicit rejection: gives up a human_input question
    if args.action == "answer":  # a human_input request (ADR 0078 stage 2): a choice or a text
        if not (args.response or "").strip():
            print(t("cli.request_answer_required"))
            sys.exit(2)
        return args.response, give_up
    return ("approve" if args.action == "approve" else None), give_up


def _respond_to_request(args, actor: Actor) -> None:
    """Record the decision of a request and print its resulting status."""
    response, give_up = _request_response(args)
    req = decision_service.respond(args.id, response, args.note, actor=actor, give_up=give_up, wake=_cli_wake)
    status = decision_service.status_label(req)
    print(t("cli.request_decided", id=req.id, status=status, result=req.result or ""))
    if args.action == "answer" and human_input.is_escalation(req):
        print(t("cli.request_answer_posted"))


def cmd_requests(args):
    """Decision requests (ADR proposal 0078): list / show / approve / reject / answer, as the local human operator.

    ``answer --response TEXT`` answers a ``human_input`` request; ``reject --note`` gives it up (an explicit action:
    the text "reject" given to ``answer`` is an answer). A decision records the answer and runs the request's own
    effect (e.g. a ``git_push``) here, but never resumes the waiting run in this process (ADR 0099): a rejected
    ``step_run`` gate ends here through :func:`_cli_wake`, and the wake is deferred to the server's periodic
    requeue, like ``fabrikant approve|reject``."""
    actor = Actor.human(_cli_actor(), auth.OPERATOR)
    try:
        if args.action == "list":
            _print_request_list(args)
            return
        if not args.id:
            print(t("cli.request_id_required"))
            sys.exit(2)
        if args.action == "show":
            _print_request(decision_service.detail(args.id, wake=_cli_wake))
            return
        _respond_to_request(args, actor)
    except (DecisionError, ValueError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _decide_pending_request_gate(run: dict, approve: bool, note: str) -> bool:
    """Decide a run whose request is still pending; return whether the decision was recorded."""
    actor = Actor.human(_cli_actor(), auth.OPERATOR)
    try:
        reply, resumed = decide_run_gate(
            run["project"],
            run["id"],
            approve,
            note or None,
            actor=actor,
            wake=_cli_wake,
            external_links=True,
        )
    except DecisionError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(reply)
    if approve and resumed:
        print(t(MSG_APPROVE_RECORDED, run_id=run["id"]))
    return resumed if approve else True


def _decide_gate(args, approve: bool) -> None:
    """``fabrikant approve|reject <run>`` (ADR 0078, "Stage 2: ``step_run``", 7; ADR 0099): record the decision
    as the local operator and return — the run is resumed by the server's worker, never executed in this
    process; a rejected ``step_run`` gate ends the run here (bookkeeping only, no step runs). ``reject`` needs
    ``--note``. ``--wait`` only follows the run until it finishes (and is skipped when nothing was recorded)."""
    run = get_run(args.run_id, args.project)
    if not run:
        print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
        sys.exit(1)
    note = (args.note or "").strip()
    if not approve and not note:
        print(t("cli.reject_note_required"))
        sys.exit(2)
    if pending_request(run) is None:
        reply, recorded = _record_decision_result(run["project"], args.run_id, approve, note)
        print(reply)
    else:
        recorded = _decide_pending_request_gate(run, approve, note)
    if getattr(args, "wait", False) and recorded:
        _wait_for_run(run["project"], run["id"], timeout=getattr(args, "timeout", None))


def cmd_approve(args):
    _decide_gate(args, True)


def cmd_reject(args):
    _decide_gate(args, False)


def cmd_cancel(args):
    """``fabrikant cancel <run_id> [--note]`` (ADR 0098): record a cancel request.

    Only records the request and returns — it executes nothing in this process (#605); the
    orchestrator of the running server acts on the request between steps / while it waits."""
    run = get_run(args.run_id, args.project)
    if not run:
        print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
        sys.exit(1)
    try:
        cancellation.request_cancel(run["project"], run["id"], actor=_cli_actor(), note=getattr(args, "note", None))
    except PreconditionError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(t("cli.cancel_requested", run_id=run["id"], project=run["project"]))


def cmd_state(args):
    """pause|resume|disable <project> [loop] [--until ISO]."""
    state = {"pause": pause.PAUSED, "resume": pause.ACTIVE, "disable": pause.DISABLED}[args.cmd]
    try:
        pause.set_state(args.project, args.loop, state, until=args.until, actor=_cli_actor())
    except ValueError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    scope = f"{args.project}/{args.loop}" if args.loop else args.project
    print(f"✔ {scope}: {state}" + (t("cli.state_until", until=args.until) if args.until else ""))
    if state != pause.DISABLED:  # a running server wakes these when its API changes the state; say how from here
        for run, req in runs_waiting_on_decided(args.project, args.loop):
            print(t("cli.run_waits_on_decided", run_id=run["id"], id=req.id))


def _read_password(args) -> str:
    """Read the password from stdin (``--password-stdin``) or interactively (twice)."""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    pw = getpass.getpass(t("cli.password_prompt"))
    if pw != getpass.getpass(t("cli.password_repeat")):
        raise auth.AuthError(t("cli.password_mismatch"))
    return pw


def cmd_user(args):
    """user add|passwd|role — local user management (ADR 0030)."""
    try:
        if args.action == "add":
            auth.add_user(args.name, _read_password(args), args.role or auth.VIEWER)
        elif args.action == "passwd":
            auth.set_password(args.name, _read_password(args))
        elif args.role:
            auth.set_role(args.name, args.role)
        else:
            raise auth.AuthError(t("cli.role_required"))
    except auth.AuthError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(f"✔ user {args.action}: {args.name}")


def cmd_token(args):
    """token create|list|revoke — per-user API tokens of the hosted MCP endpoint (ADR 0064). The local CLI is an
    admin (shell access to the store): it manages every user's tokens."""
    try:
        if args.token_cmd == "create":  # nosec B105 # subcommand name, not a password
            created = api_tokens.create(
                args.user, name=args.name or "", expires_days=args.expires_days, created_by=_cli_actor()
            )
            print(t("cli.token_created", id=created.token.id, user=args.user))
            # intentional: the new secret is printed once; only its hash is stored
            print(created.secret)
            print(t("cli.token_shown_once"), file=sys.stderr)
        elif args.token_cmd == "list":  # nosec B105 # subcommand name, not a password
            _print_tokens(api_tokens.list_tokens(args.user))
        else:
            token = api_tokens.revoke(args.id, revoked_by=_cli_actor())
            print(t("cli.token_revoked", id=token.id, user=token.user))
    except api_tokens.TokenError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _print_tokens(tokens: list[api_tokens.ApiToken]) -> None:
    if not tokens:
        print(t("cli.no_tokens"))
        return
    now = config.utcnow()
    for token in tokens:
        expires = token.expires_at.date().isoformat() if token.expires_at else "-"
        used = token.last_used_at.isoformat(timespec="seconds") if token.last_used_at else "-"
        print(f"{token.id}  {token.user:<16} {token.status(now):<8} expires {expires:<10} used {used}  {token.name}")


def cmd_chat(args):
    # The local CLI caller is trusted (shell access) → audit as cli:<os-user> (ADR 0030).
    print(
        _chat(
            " ".join(args.message),
            who=auth.Principal(_cli_actor(), auth.ADMIN),
            external_links=True,
        )
    )


def cmd_alert(args):
    print(_chat_alert_test(args.project))


def cmd_agent_env(_args):
    """Scrubbed agent env as `KEY=VALUE` lines (ADR 0050) — for a systemd EnvironmentFile
    or Docker `--env-file` of the (shared) `opencode serve` process."""
    from .agentenv import build_agent_env

    for k, v in sorted(build_agent_env().items()):
        if "\n" in v or "\r" in v:  # would tear off a line in the EnvironmentFile/--env-file
            print(t("cli.agent_env_skipped", key=k), file=sys.stderr)
            continue
        print(f"{k}={v}")


def cmd_egress(args):
    """egress start|stop|status — Default-Deny-Egress-Proxy (ADR 0051); with ``FABRIKANT_CHAT_MCP_URL`` also the
    chat copilot's proxy (ADR 0078, "Chat copilot")."""
    from . import egress

    profiles = [egress.AGENT_PROFILE] + ([egress.CHAT_PROFILE] if egress.chat_proxy_wanted() else [])
    try:
        for profile in profiles:
            if args.action == "start":
                egress.start(egress.EgressConfig.from_env(profile=profile))
                print(egress.status(profile))
            elif args.action == "stop":
                egress.stop(profile)
                print(t("cli.egress_stopped"))
            else:
                print(egress.status(profile))
    except RuntimeError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _fetch_settings(args) -> tuple[list[str], list[str], str | None]:
    """Resolve fetch approvals from flags and an optional spec/loop profile."""
    from .fetch import fetcher_config_for, resolve_profiles
    from .specs import load_spec_raw

    domains = [d.strip() for d in (args.approved_domains or "").split(",") if d.strip()]
    urls = [u.strip() for u in (args.approved_urls or "").split(",") if u.strip()]
    loop_note = None
    if args.spec:
        spec = load_spec_raw(Path(args.spec))
        loop = args.loop or "relay"
        profs = resolve_profiles(spec, loop)
        for d in fetcher_config_for(profs)["approved_domains"]:
            if d not in domains:
                domains.append(d)
        loop_note = f"loop={loop} profile={[p.name for p in profs]}"
    return domains, urls, loop_note


def _fetch_detectors(args):
    """Build the configured injection detectors or exit 1 on an invalid/unavailable detector."""
    from .fetch import DetectorUnavailable, build_detectors

    try:
        names = [n.strip() for n in args.detectors.split(",") if n.strip()] if args.detectors else None
        return build_detectors(names)
    except (ValueError, DetectorUnavailable) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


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


def cmd_fetch(args):
    """Research fetcher (ADR 0060): fetch a page, clean it, injection scan,
    write source/quarantine + provenance ledger. Auto-approvals; profiles
    via ``--spec``/``--loop`` (stage 3)."""
    from .fetch import Fetcher

    domains, urls, loop_note = _fetch_settings(args)
    detectors = _fetch_detectors(args)
    fetcher = Fetcher(
        approved_domains=domains, approved_urls=urls, out_dir=args.out, ledger_path=args.ledger, detectors=detectors
    )
    res = fetcher.fetch(args.url, requested_by=_cli_actor())
    if args.json:
        print(json.dumps(_fetch_json_payload(res), ensure_ascii=False))
    else:
        _print_fetch_result(res, loop_note)
    sys.exit(0 if res.status == "clean" else 1)


def cmd_migrate_runs(args):
    from .runmigrate import migrate_runs
    from .sessionlog import db_path

    report = migrate_runs(
        config.RUNS_DIR,
        args.sessionlog or db_path(),
        args.db_url or config.db_url(),
        dry_run=args.dry_run,
        archive_dir=config.runs_archive_dir(),
    )
    print("\n".join(report.lines()))
    sys.exit(0 if report.ok else 1)


def cmd_retry_backfill(_args):
    """One-off backfill (ADR 0036, #290): chains for triggers whose
    runs have all failed — interrupted/transient → pending, the rest
    exhausted (UI "Filed away"). Idempotent: existing chains stay untouched."""
    s = retry_chains.backfill_chains()
    print(t("cli.backfill_done", pending=s.pending, exhausted=s.exhausted, skipped=s.skipped))


def build_parser() -> argparse.ArgumentParser:
    """The parser of the ``fabrikant`` command; ``docs/cli.md`` is generated from it."""
    ap = argparse.ArgumentParser(prog="fabrikant", description=t("cli.description"))
    ap.add_argument(
        "--profile",
        default=None,
        metavar="|".join(p.value for p in profiles.Profile),
        help=t("cli.help.profile", env=profiles.PROFILE_ENV, default=profiles.DEFAULT_PROFILE.value),
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help=t("cli.help.init"))
    p.add_argument("dir", nargs="?", default=".", help=t("cli.help.init_dir"))
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("list", help=t("cli.help.list"))
    p.add_argument("--json", action="store_true", help="Result as JSON (incl. run state)")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("validate", help=t("cli.help.validate"))
    p.add_argument("specs", nargs="*", help=t("cli.help.validate_specs"))
    p.add_argument("--offline", action="store_true", help=t("cli.help.validate_offline"))
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("project", help=t("cli.help.project"))
    p.add_argument("action", choices=("add",))
    p.add_argument("path", help=t("cli.help.project_path"))
    p.add_argument("--paused", action="store_true", help=t("cli.help.project_paused"))
    p.set_defaults(func=cmd_project)

    p = sub.add_parser("template", help=t("cli.help.template"))
    tpl_sub = p.add_subparsers(dest="template_cmd", required=True)
    tpl_sub.add_parser("list", help=t("cli.help.template_list"))
    tc = tpl_sub.add_parser("create", help=t("cli.help.template_create"))
    tc.add_argument("name", help=t("cli.help.template_name"))
    tc.add_argument("--project", help=t("cli.help.template_project"))
    tc.add_argument("--out", help=t("cli.help.template_out"))
    tc.add_argument("--force", action="store_true", help=t("cli.help.template_force"))
    p.set_defaults(func=cmd_template)

    p = sub.add_parser("run", help=t("cli.help.run"))
    p.add_argument("project")
    p.add_argument("loop")
    p.add_argument("--note", default="")
    p.add_argument("--var", action="append", default=[], metavar="K=V", help=t("cli.help.run_var"))
    p.set_defaults(func=cmd_run)

    sub.add_parser("run-job", help=t("cli.help.run_job")).set_defaults(func=cmd_run_job)

    sub.add_parser("dispatch", help=t("cli.help.dispatch")).set_defaults(func=cmd_dispatch)

    p = sub.add_parser("replay", help=t("cli.help.replay"))
    p.add_argument("run_id")
    p.add_argument("--project", default=None, help=t("cli.help.replay_project"))
    p.add_argument("--yes", "-y", action="store_true", help=t("cli.help.replay_yes"))
    p.add_argument(
        "--allow-unknown-environment",
        action="store_true",
        help=t("cli.help.allow_unknown_environment"),
    )
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("golden", help=t("cli.help.golden"), epilog=EXIT_CODES_HELP)
    g = p.add_subparsers(dest="golden_cmd", required=True)
    gc = g.add_parser("capture", help=t("cli.help.golden_capture"))
    gc.add_argument("project")
    gc.add_argument("loop")
    gc.add_argument("run_id", help=t("cli.help.golden_run_id"))
    gc.add_argument("--name", default=None, help=t("cli.help.golden_name"))
    gc.add_argument("--force", action="store_true", help=t("cli.help.golden_force"))
    gs = g.add_parser("show", help=t("cli.help.golden_show"))
    gs.add_argument("project")
    gs.add_argument("name", nargs="?", default=None, help=t("cli.help.golden_show_name"))
    p.set_defaults(func=cmd_golden)

    p = sub.add_parser("eval", help=t("cli.help.eval"), epilog=EXIT_CODES_HELP)
    p.add_argument("project", nargs="?", default=None, help=t("cli.help.eval_project"))
    p.add_argument("loop", nargs="?", default=None, help=t("cli.help.eval_loop"))
    p.add_argument("--name", default=None, help=t("cli.help.golden_name"))
    p.add_argument(
        "--golden",
        dest="golden_run",
        default=None,
        metavar="RUN_ID",
        help=t("cli.help.eval_golden"),
    )
    p.add_argument("--yes", "-y", action="store_true", help=t("cli.help.yes_skip_prompt"))
    p.add_argument(
        "--allow-unknown-environment",
        action="store_true",
        help=t("cli.help.allow_unknown_environment"),
    )
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("runs", help=t("cli.help.runs"))
    p.add_argument("--project", default=None)
    p.add_argument("--limit", type=int, default=30)
    runs_sub = p.add_subparsers(dest="runs_cmd")
    ps = runs_sub.add_parser("show", help=t("cli.help.runs_show"))
    ps.add_argument("run_id")
    ps.add_argument("--project", default=None, dest="show_project", metavar="PROJECT")
    pe = runs_sub.add_parser("export", help=t("cli.help.runs_export"))
    pe.add_argument("run_id")
    pe.add_argument("--project", default=None, dest="export_project", metavar="PROJECT")
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("serve", help=t("cli.help.serve"))
    p.add_argument("--port", type=int, default=None, help=t("cli.help.serve_port"))
    p.add_argument("--host", default=None, help=t("cli.help.serve_host"))
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "mcp",
        help=t("cli.help.mcp"),
    )
    p.add_argument("--read-only", action="store_true", help=t("cli.help.mcp_read_only"))
    p.add_argument("--allow-approvals", action="store_true", help=t("cli.help.mcp_allow_approvals"))
    p.add_argument("--allow-spec-write", action="store_true", help=t("cli.help.mcp_allow_spec_write"))
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("memory-gateway", help=t("cli.help.memory_gateway"))
    mg = p.add_subparsers(dest="memory_gateway_cmd", required=True)
    mg.add_parser("serve", help=t("cli.help.memory_gateway_serve")).set_defaults(func=cmd_memory_gateway)

    p = sub.add_parser("requests", help=t("cli.help.requests"))
    p.add_argument("action", choices=["list", "show", "approve", "reject", "answer"])
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--note", default=None, help=t("cli.help.requests_note"))
    p.add_argument("--response", default=None, help=t("cli.help.requests_response"))
    p.add_argument("--status", default=None, help=t("cli.help.requests_status"))
    p.add_argument("--project", default=None)
    p.add_argument("--kind", default=None)
    p.set_defaults(func=cmd_requests)

    p = sub.add_parser("memory", help=t("cli.help.memory"))
    p.add_argument("action", choices=["list", "show"])
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--status", default=None, help=t("cli.help.memory_status"))
    p.add_argument("--project", default=None)
    p.add_argument("--kind", default=None)
    p.set_defaults(func=cmd_memory)

    p = sub.add_parser("approve", help=t("cli.help.approve"))
    p.add_argument("run_id")
    p.add_argument("--project", default=None)
    p.add_argument("--note", default=None, help=t("cli.help.approve_note"))
    p.add_argument("--wait", action="store_true", help=t("cli.help.wait"))
    p.add_argument("--timeout", type=float, default=None, metavar="SECONDS", help=t("cli.help.timeout"))
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("reject", help=t("cli.help.reject"))
    p.add_argument("run_id")
    p.add_argument("--project", default=None)
    p.add_argument("--note", default=None, help=t("cli.help.reject_note"))
    p.add_argument("--wait", action="store_true", help=t("cli.help.wait"))
    p.add_argument("--timeout", type=float, default=None, metavar="SECONDS", help=t("cli.help.timeout"))
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("cancel", help=t("cli.help.cancel"))
    p.add_argument("run_id")
    p.add_argument("--project", default=None)
    p.add_argument("--note", default=None, help=t("cli.help.cancel_note"))
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("migrate-runs", help=t("cli.help.migrate_runs"))
    p.add_argument("--dry-run", action="store_true", help=t("cli.help.migrate_dry_run"))
    p.add_argument("--db-url", help=t("cli.help.migrate_db_url"))
    p.add_argument("--sessionlog", type=Path, metavar="PATH", help=t("cli.help.migrate_sessionlog"))
    p.set_defaults(func=cmd_migrate_runs)

    sub.add_parser(
        "retry-backfill",
        help=t("cli.help.retry_backfill"),
    ).set_defaults(func=cmd_retry_backfill)

    for verb, hlp in (
        ("pause", t("cli.help.pause")),
        ("resume", t("cli.help.resume")),
        ("disable", t("cli.help.disable")),
    ):
        p = sub.add_parser(verb, help=hlp)
        p.add_argument("project")
        p.add_argument("loop", nargs="?", default=None)
        if verb != "resume":
            p.add_argument("--until", default=None, metavar="ISO", help=t("cli.help.until"))
        else:
            p.set_defaults(until=None)
        p.set_defaults(func=cmd_state)

    p = sub.add_parser("user", help=t("cli.help.user"))
    p.add_argument("action", choices=("add", "passwd", "role"))
    p.add_argument("name")
    p.add_argument("role", nargs="?", default=None, choices=auth.ROLES, help=t("cli.help.user_role"))
    p.add_argument("--password-stdin", action="store_true", help=t("cli.help.user_password_stdin"))
    p.set_defaults(func=cmd_user)

    p = sub.add_parser("token", help=t("cli.help.token"))
    tk = p.add_subparsers(dest="token_cmd", required=True)
    tc = tk.add_parser("create", help=t("cli.help.token_create"))
    tc.add_argument("user")
    tc.add_argument("--name", default=None, help=t("cli.help.token_name"))
    tc.add_argument("--expires-days", type=int, default=None, metavar="DAYS", help=t("cli.help.token_expires"))
    tl = tk.add_parser("list", help=t("cli.help.token_list"))
    tl.add_argument("user", nargs="?", default=None, help=t("cli.help.token_list_user"))
    tr = tk.add_parser("revoke", help=t("cli.help.token_revoke"))
    tr.add_argument("id")
    p.set_defaults(func=cmd_token)

    p = sub.add_parser("chat", help=t("cli.help.chat"))
    p.add_argument("message", nargs="+")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("alert", help=t("cli.help.alert"))
    p.add_argument("test", nargs="?", default="test")
    p.add_argument("--project", default=None)
    p.set_defaults(func=cmd_alert)

    sub.add_parser(
        "agent-env",
        help=t("cli.help.agent_env"),
    ).set_defaults(func=cmd_agent_env)

    p = sub.add_parser("egress", help=t("cli.help.egress"))
    p.add_argument("action", choices=("start", "stop", "status"))
    p.set_defaults(func=cmd_egress)

    p = sub.add_parser("fetch", help="Research fetcher: fetch a page, clean it, injection scan (ADR 0060)")
    p.add_argument("url", help="URL to fetch (requires auto-approval)")
    p.add_argument("--approved-domains", default="", help="Comma-separated domains (auto-approval)")
    p.add_argument("--approved-urls", default="", help="Comma-separated exact URLs (auto-approval)")
    p.add_argument("--out", default=None, help="Output dir (sources/ + quarantine/)")
    p.add_argument("--ledger", default=None, help=t("cli.help.fetch_ledger"))
    p.add_argument("--spec", default=None, help=t("cli.help.fetch_spec"))
    p.add_argument("--loop", default=None, help=t("cli.help.fetch_loop"))
    p.add_argument(
        "--detectors",
        default=None,
        help="Comma-separated injection detectors: regex (default), llm-guard (extra injection-llm-guard); "
        "otherwise FABRIKANT_FETCH_DETECTORS",
    )
    p.add_argument("--json", action="store_true", help="Result as JSON")
    p.set_defaults(func=cmd_fetch)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    configure_logging(default_level=CLI_DEFAULT_LEVEL)  # quiet unless FABRIKANT_LOG_LEVEL says otherwise
    if args.cmd != "init":  # init creates the home: no store I/O before the fabrikant home is known
        secrets.refresh_source_snapshot()  # prime store-free process-log redaction before the first log line
    try:
        # Composition root: resolve profile and adapters once at startup (ADR 0056)
        args.adapters = profiles.compose(profiles.resolve_profile(args.profile))
    except (profiles.ProfileError, NotImplementedError) as e:
        sys.exit(t(MSG_CLI_ERROR, error=e))
    try:
        if args.cmd != "migrate-runs":  # the rejection hint points at migrate-runs: the escape hatch is not blocked
            config.reject_run_store_env()
    except ValueError as e:
        sys.exit(t(MSG_CLI_ERROR, error=e))
    set_decision_waker(_wake_sync)  # a gate decided while its run was still pausing is woken here
    args.func(args)


if __name__ == "__main__":
    main()
