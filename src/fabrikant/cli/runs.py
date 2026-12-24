"""CLI commands for runs, replays, goldens, evals and run history."""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import NoReturn

from .. import config, pause, sandbox
from ..chat import _approval_detail
from ..engine import EnqueueError, run_loop, start_priority_run
from ..failures import parse_kind
from ..golden import (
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
from ..i18n import t
from ..launcher.inprocess import run_request
from ..replay import ReplayEnvironmentError, ReplayError, diff_runs, replay_run
from ..runmodel import FAILED_RUN_STATUSES, RunStatus
from ..runrequest import RUN_REQUEST_ENV, RunRequest
from ..runs import claim_run, display_status, export_run, get_run, list_runs, show_run
from ..runstore import RunStoreError
from ..specs import run_var_conflict
from .common import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REGRESSION,
    INCONCLUSIVE_RUN_STATUSES,
    MSG_CLI_ERROR,
    MSG_REPLAY_SIDE_EFFECTS,
    MSG_RUN_LIMIT,
    MSG_RUN_NOT_FOUND_SHORT,
    _cli_actor,
    _print_steps,
)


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
            claim_held=True,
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
            claim_held=True,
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
            claim_held=True,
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
