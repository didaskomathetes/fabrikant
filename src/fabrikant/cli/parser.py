"""The CLI parser and entrypoint (the composition root, ADR 0056)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .. import auth, config, profiles, secrets
from ..engine import set_decision_waker
from ..i18n import t
from ..logsetup import CLI_DEFAULT_LEVEL, configure_logging
from .common import EXIT_CODES_HELP, MSG_CLI_ERROR
from .decisions import _wake_sync, cmd_approve, cmd_cancel, cmd_reject, cmd_requests
from .memory import cmd_alert, cmd_chat, cmd_memory
from .runs import cmd_eval, cmd_golden, cmd_replay, cmd_run, cmd_run_job, cmd_runs
from .system import (
    cmd_agent_env,
    cmd_dispatch,
    cmd_egress,
    cmd_fetch,
    cmd_init,
    cmd_list,
    cmd_mcp,
    cmd_memory_gateway,
    cmd_migrate_runs,
    cmd_project,
    cmd_retry_backfill,
    cmd_serve,
    cmd_state,
    cmd_template,
    cmd_token,
    cmd_user,
    cmd_validate,
)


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
    p.add_argument("--paused", action="store_true", help=t("cli.help.project_paused"))
    proj_sub = p.add_subparsers(dest="action", required=True)
    pa = proj_sub.add_parser("add", help=t("cli.help.project_add"))
    pa.add_argument("path", help=t("cli.help.project_path"))
    pa.add_argument("--paused", action="store_true", default=argparse.SUPPRESS, help=t("cli.help.project_paused"))
    pr = proj_sub.add_parser("remove", help=t("cli.help.project_remove"), description=t("cli.help.project_remove"))
    pr.add_argument("path", help=t("cli.help.project_path"))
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
    p.add_argument("--yes", "-y", action="store_true", help=t("cli.help.approve_yes"))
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
    p.add_argument("--yes", "-y", action="store_true", help=t("cli.help.approve_yes"))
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
