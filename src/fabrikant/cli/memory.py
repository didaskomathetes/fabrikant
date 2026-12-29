"""CLI commands for memories, chat and alert tests."""

from __future__ import annotations

import sys

from .. import auth
from ..chat import _chat, _chat_alert_test
from ..decisions.model import DecisionError
from ..i18n import t
from .common import MSG_CLI_ERROR, _cli_actor, _print_memory_detail, _print_memory_list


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
