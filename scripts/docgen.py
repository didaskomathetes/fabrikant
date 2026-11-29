#!/usr/bin/env python3
"""Generate the reference tables inside the Markdown pages from the source code (issue #105).

    uv run python scripts/docgen.py          # rewrite the generated blocks
    uv run python scripts/docgen.py --check  # exit 1 (with a diff) if a page is stale

A generated block in a page is a cog marker holding exactly one call, ``gen.<name>()``, of a function
listed in ``BLOCKS``. Cog executes the code between its markers, so anything else is refused before it
runs. Only the block is generated; the text around it is written by hand.

The spec reference (``docs/spec-reference.md``) is a fully generated page of its own:
``scripts/generate-spec-reference.py``.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
PAGES = ("docs/cli.md", "docs/mcp.md", "docs/templates.md")
TEMPLATES_DIR = REPO_ROOT / "src" / "fabrikant" / "templates"
TEMPLATE_SUFFIX = ".loop.yaml"
EMPTY = "—"

_BLOCK_START = re.compile(r"\[\[\[cog")
_VALID_BLOCK = re.compile(r"^<!-- \[\[\[cog gen\.([a-z_]+)\(\) \]\]\] -->$", re.MULTILINE)


class UnsafeBlockError(Exception):
    """A page holds cog code other than a single known generator call."""


@contextlib.contextmanager
def _english() -> Iterator[None]:
    """Messages in English, whatever the language of the machine that generates."""
    previous = os.environ.get("FABRIKANT_LANG")
    os.environ["FABRIKANT_LANG"] = "en"
    try:
        yield
    finally:
        if previous is None:
            del os.environ["FABRIKANT_LANG"]
        else:
            os.environ["FABRIKANT_LANG"] = previous


def _cell(text: str) -> str:
    """Text as the content of a Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|") or EMPTY


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


# --- CLI -------------------------------------------------------------------------------------------


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)


def _arguments(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    """Positionals and options of one command (without ``--help`` and the subcommand slot)."""
    skipped = (argparse._HelpAction, argparse._SubParsersAction)
    return [a for a in parser._actions if not isinstance(a, skipped)]


def _value_name(action: argparse.Action) -> str:
    if action.choices is not None:
        return "|".join(str(c) for c in action.choices)
    if isinstance(action.metavar, str):
        return action.metavar
    return action.dest if not action.option_strings else action.dest.upper()


def _usage(action: argparse.Action) -> str:
    """How one argument is written on the command line."""
    name = _value_name(action)
    if not action.option_strings:
        # A fixed set of words is written as the words themselves, a value as <name>.
        word = name if action.choices is not None else f"<{name}>"
        if action.nargs == "?":
            return f"[{word}]"
        if action.nargs == "*":
            return f"[{word}...]"
        if action.nargs == "+":
            return f"{word}..."
        return word
    flag = action.option_strings[0]
    text = flag if action.nargs == 0 else f"{flag} <{name}>"
    return text if action.required else f"[{text}]"


def _commands(
    parser: argparse.ArgumentParser, prefix: tuple[str, ...] = (), summary: str = ""
) -> Iterator[tuple[str, argparse.ArgumentParser, str]]:
    """``(command, parser, help)`` for every command that can be run."""
    subcommands = _subcommands(parser)
    if prefix and (subcommands is None or not subcommands.required):
        yield " ".join(prefix), parser, summary
    if subcommands is None:
        return
    helps = {a.dest: a.help or "" for a in subcommands._choices_actions}
    for name, child in subcommands.choices.items():
        yield from _commands(child, (*prefix, name), helps.get(name, ""))


def cli_parser() -> argparse.ArgumentParser:
    from fabrikant import cli

    return cli.build_parser()


def render_cli(parser: argparse.ArgumentParser | None = None) -> str:
    with _english():
        parser = parser or cli_parser()
        commands = list(_commands(parser))
    rows, details = [], []
    for command, child, summary in commands:
        usage = " ".join([command, *(_usage(a) for a in _arguments(child))])
        rows.append((f"`{_cell(usage)}`", _cell(summary)))
        details += [
            (f"`{command}`", f"`{_cell(_usage(a).strip('[]'))}`", _cell(a.help or ""))
            for a in _arguments(child)
            if a.help
        ]
    parts = [
        "Global options, written before the command: "
        + ", ".join(f"`{_usage(a).strip('[]')}` ({_cell(a.help or '')})" for a in _arguments(parser))
        + ".",
        _table(("Command", "Purpose"), rows),
        "### Arguments and options",
        _table(("Command", "Argument", "Meaning"), details),
    ]
    return "\n\n".join(parts)


# --- MCP -------------------------------------------------------------------------------------------


def render_mcp() -> str:
    from fabrikant import mcp_server

    offered = {
        mcp_server.Gate.READ: "always",
        mcp_server.Gate.MUTATING: "unless `--read-only`",
        mcp_server.Gate.APPROVAL: "with `--allow-approvals`",
        mcp_server.Gate.SPEC_WRITE: "with `--allow-spec-write`",
    }
    rows = []
    for tool in mcp_server.TOOLS:
        description = tool.description or inspect.getdoc(tool.fn) or ""
        first_paragraph = description.strip().split("\n\n")[0].replace("``", "`")
        rows.append((f"`{tool.name}`", offered[tool.gate], _cell(first_paragraph)))
    return _table(("Tool", "Offered", "What it does"), rows)


# --- Templates -------------------------------------------------------------------------------------


def template_params(path: Path) -> list[tuple[str, object, str]]:
    """``(name, default, comment)`` of the ``params:`` block of a template; a ``None`` default = required."""
    from ruamel.yaml import YAML

    params = YAML(typ="rt").load(path.read_text(encoding="utf-8"))["params"]
    result = []
    for name, default in params.items():
        tokens = params.ca.items.get(name)
        comment = tokens[2].value if tokens and tokens[2] else ""
        result.append((name, default, comment.split("\n")[0].lstrip("# ").strip()))
    return result


def _default(value: object) -> str:
    import json

    if value is None:
        return "**required**"
    plain = list(value) if isinstance(value, list) else value
    return f"`{_cell(json.dumps(plain, ensure_ascii=False))}`"


def render_templates() -> str:
    parts = []
    for path in sorted(TEMPLATES_DIR.glob(f"*{TEMPLATE_SUFFIX}")):
        rows = [(f"`{n}`", _default(d), _cell(c)) for n, d, c in template_params(path)]
        parts.append(
            f"### `{path.name.removesuffix(TEMPLATE_SUFFIX)}`\n\n{_table(('Parameter', 'Default', 'Meaning'), rows)}"
        )
    return "\n\n".join(parts)


# --- Blocks and pages ------------------------------------------------------------------------------


def _emit(text: str) -> None:
    import cog  # pyright: ignore[reportMissingImports]  # injected by cog while it runs a block

    cog.outl(f"\n{text}\n")


def cli_commands() -> None:
    _emit(render_cli())


def mcp_tools() -> None:
    _emit(render_mcp())


def template_parameters() -> None:
    _emit(render_templates())


BLOCKS: dict[str, Callable[[], None]] = {f.__name__: f for f in (cli_commands, mcp_tools, template_parameters)}


def verify_blocks(page: Path) -> list[str]:
    """Names of the generator calls in ``page``; raises if the page holds any other cog code."""
    text = page.read_text(encoding="utf-8")
    names = _VALID_BLOCK.findall(text)
    if len(names) != len(_BLOCK_START.findall(text)) or any(name not in BLOCKS for name in names):
        allowed = ", ".join(f"gen.{name}()" for name in BLOCKS)
        raise UnsafeBlockError(f"{page}: a cog block must be a line `<!-- [[[cog X ]]] -->` with X one of {allowed}")
    return names


def main(argv: list[str] | None = None, pages: list[Path] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate the reference tables of the docs from the code.")
    ap.add_argument("--check", action="store_true", help="do not write; exit 1 with a diff if a page is stale")
    args = ap.parse_args(argv)
    pages = pages if pages is not None else [REPO_ROOT / page for page in PAGES]
    try:
        for page in pages:
            verify_blocks(page)
    except UnsafeBlockError as e:
        print(e, file=sys.stderr)
        return 1

    from cogapp import Cog

    mode = ["--check", "--diff", "--check-fail-msg", "Run: uv run python scripts/docgen.py"] if args.check else ["-r"]
    # The operator's `fabrikant.env` and data directory must not influence the output.
    with (
        tempfile.TemporaryDirectory(prefix="fabrikant-docgen-") as home,
        _environment(FABRIKANT_NO_ENV_FILE="1", FABRIKANT_HOME=home),
    ):
        options = [*mode, "-U", "-I", str(SCRIPTS_DIR), "-p", "import docgen as gen", "--verbosity=1"]
        return Cog().main(["cog", *options, *(str(page) for page in pages)])


@contextlib.contextmanager
def _environment(**values: str) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    sys.exit(main())
