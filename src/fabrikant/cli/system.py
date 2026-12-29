"""CLI system commands: projects, specs, templates, services, users, tokens and fetch/egress."""

from __future__ import annotations

import contextlib
import getpass
import json
import signal
import sys
from pathlib import Path

from .. import (
    api_tokens,
    auth,
    config,
    pause,
    retry_chains,
    sandbox,
    scaffold,
    spec_env,
    spec_snapshot,
    spec_sources,
    specschema,
    templates,
    trigger_health,
)
from ..chat import runs_waiting_on_decided
from ..i18n import t
from ..runstore import RunStoreError
from ..server import serve
from ..specs import collect_projects, identity_warnings, load_projects, load_spec
from .common import (
    MSG_CLI_ERROR,
    _cli_actor,
    _degraded_note,
    _fetch_json_payload,
    _loop_state_note,
    _print_fetch_result,
    _print_tokens,
    _state_note,
)


def cmd_init(args):
    """Scaffold a user project directory (ADR 0069)."""
    dest = Path(args.dir)
    created = scaffold.init_project(dest)
    for path in created:
        print(t("cli.init_created", path=path))
    if not created:
        print(t("cli.init_nothing", dir=dest.resolve()))
    print(t("cli.init_next", dir=dest.resolve()))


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
    """Unknown ``connection:`` names and unused claude_code secrets as warnings (connections are host state, ADR 0052)."""
    from .. import connections

    try:
        problems = connections.unknown_references(spec) + connections.unused_claude_secrets(spec)
    except Exception as e:  # DB not reachable or similar: validate should not fail because of that
        print(t("cli.connections_unchecked", name=name, error=e))
        return
    for msg in problems:
        print(f"  ⚠ {name}: {msg}")


def cmd_project(args):
    """project add|remove <repo-path> — register or deregister a target repo (ADR 0047)."""
    if args.action == "remove":
        if args.paused:
            print(t(MSG_CLI_ERROR, error=t("cli.project_paused_only_add")))
            sys.exit(1)
        try:
            root = spec_sources.unregister_target(args.path)
        except (ValueError, OSError) as e:
            print(t(MSG_CLI_ERROR, error=e))
            sys.exit(1)
        print(t("cli.unregistered", path=root))
        return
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


def cmd_dispatch(_args):
    """Standalone dispatcher: claim queued runs from the store and start them (no HTTP, no listening port)."""
    from ..dispatch import Dispatcher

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
    from .. import mcp_server

    options = mcp_server.McpOptions.from_env(
        read_only=args.read_only,
        allow_approvals=args.allow_approvals,
        allow_spec_write=args.allow_spec_write,
    )
    mcp_server.serve_stdio(options)


def cmd_memory_gateway(args):
    """Run the memory gateway service (ADR 0095, #632): MCP over streamable HTTP, reads forwarded to the server."""
    from ..memory import gateway_service

    try:
        gateway_service.serve()
    except (ValueError, OSError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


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


def cmd_agent_env(_args):
    """Scrubbed agent env as `KEY=VALUE` lines (ADR 0050) — for a systemd EnvironmentFile
    or Docker `--env-file` of the (shared) `opencode serve` process."""
    from ..agentenv import build_agent_env

    for k, v in sorted(build_agent_env().items()):
        if "\n" in v or "\r" in v:  # would tear off a line in the EnvironmentFile/--env-file
            print(t("cli.agent_env_skipped", key=k), file=sys.stderr)
            continue
        print(f"{k}={v}")


def cmd_egress(args):
    """egress start|stop|status — Default-Deny-Egress-Proxy (ADR 0051); with ``FABRIKANT_CHAT_MCP_URL`` also the
    chat copilot's proxy (ADR 0078, "Chat copilot")."""
    from .. import egress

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
    from ..fetch import fetcher_config_for, resolve_profiles
    from ..specs import load_spec_raw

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
    from ..fetch import DetectorUnavailable, build_detectors

    try:
        names = [n.strip() for n in args.detectors.split(",") if n.strip()] if args.detectors else None
        return build_detectors(names)
    except (ValueError, DetectorUnavailable) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def cmd_fetch(args):
    """Research fetcher (ADR 0060): fetch a page, clean it, injection scan,
    write source/quarantine + provenance ledger. Auto-approvals; profiles
    via ``--spec``/``--loop`` (stage 3)."""
    from ..fetch import Fetcher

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
    from ..runmigrate import migrate_runs
    from ..sessionlog import db_path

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
