#!/usr/bin/env python3
"""check-adr-links — dead code paths and Markdown links in accepted ADRs.

Accepted, non-superseded ADRs must name only paths (`src/…`, `docs/…`, `scripts/…`
in backticks) and relative Markdown links that exist in the checkout (issue #490).
Other ADRs are historical records, so they may keep old references; prose symbol
names are out of scope.

Existing dead references on `main` are listed in `check-adr-links-baseline.txt`
next to this script (`<adr path>: <target>` per line). Only references not in that
baseline fail the check.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE = Path(__file__).resolve().with_name("check-adr-links-baseline.txt")
ADR_DIR = Path("docs/adr")
PATH_PREFIXES = ("src/", "docs/", "scripts/")
_STATUS_RE = re.compile(r"^\s*(?:[-*]\s*)?\*{0,2}Status\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BACKTICK_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(<[^>]*>|\S+)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class DeadReference:
    """A missing path or relative Markdown link in an enforced ADR."""

    adr: str
    line: int
    kind: str
    target: str

    def key(self) -> tuple[str, str]:
        """Baseline key: the ADR file and the missing target (line numbers may move)."""
        return (self.adr, self.target)

    def __str__(self) -> str:
        return f"{self.adr}:{self.line}: {self.kind} does not exist: {self.target}"


def adr_status(text: str) -> str | None:
    """Status header value (`**Status:** …`, `Status: …` or `- Status: …`), or None."""
    for line in text.splitlines()[:20]:
        match = _STATUS_RE.match(line)
        if match:
            return match.group(1).strip()
    return None


def is_enforced(text: str) -> bool:
    """True for accepted, non-superseded ADRs whose references are checked."""
    status = adr_status(text)
    if status is None or not re.match(r"accepted\b", status, re.IGNORECASE):
        return False
    return "superseded" not in status.lower()


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """`(line number, line)` outside fenced code blocks (examples are not references)."""
    lines: list[tuple[int, str]] = []
    fence: str | None = None
    for lineno, line in enumerate(text.splitlines(), 1):
        match = _FENCE_RE.match(line)
        if fence is not None:
            if match and match.group(1)[0] == fence:
                fence = None
            continue
        if match:
            fence = match.group(1)[0]
            continue
        lines.append((lineno, line))
    return lines


def _code_spans(line: str) -> list[str]:
    return [match.group(2) for match in _BACKTICK_RE.finditer(line)]


def _path_target(span: str) -> str | None:
    """The backticked path (first token) when `span` starts with a checked prefix."""
    parts = span.strip().split()
    if parts and parts[0].startswith(PATH_PREFIXES):
        return parts[0]
    return None


def _link_targets(line: str) -> list[str]:
    """Raw Markdown inline-link destinations and reference-definition destinations."""
    without_code = _BACKTICK_RE.sub(lambda match: " " * len(match.group(0)), line)
    targets = [match.group(1).strip() for match in _LINK_RE.finditer(without_code)]
    definition = _REF_DEF_RE.match(without_code)
    if definition:
        targets.append(definition.group(1))
    return targets


def _link_destination(raw: str) -> str:
    """Destination of a Markdown link, without optional angle brackets or title."""
    raw = raw.strip()
    if raw.startswith("<"):
        end = raw.find(">")
        return raw[1:end] if end != -1 else raw[1:]
    return raw.split()[0] if raw.split() else ""


def _local_target(raw: str) -> str | None:
    """Repo-local Markdown link target without fragment/query, or None if not checkable."""
    target = _link_destination(raw)
    if not target or target.startswith(("#", "//")) or _SCHEME_RE.match(target):
        return None
    target = target.split("#", 1)[0].split("?", 1)[0]
    target = unquote(target)
    return target or None


def _exists(root: Path, base: Path, target: str) -> bool:
    """Whether `target` exists inside `root` (absolute targets start at the repository root)."""
    root_resolved = root.resolve()
    candidate = root_resolved / target.lstrip("/") if target.startswith("/") else base / target
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return (resolved == root_resolved or root_resolved in resolved.parents) and resolved.exists()


def dead_references(root: Path = ROOT) -> list[DeadReference]:
    """Dead path/link references in accepted, non-superseded ADRs under `root`."""
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        return []
    dead: list[DeadReference] = []
    for adr in sorted(adr_dir.glob("*.md")):
        if adr.name == "README.md":
            continue
        text = adr.read_text(encoding="utf-8")
        if not is_enforced(text):
            continue
        relative = adr.relative_to(root).as_posix()
        for lineno, line in _prose_lines(text):
            for span in _code_spans(line):
                target = _path_target(span)
                if target is not None and not _exists(root, root, target):
                    dead.append(DeadReference(relative, lineno, "path", target))
            for raw in _link_targets(line):
                target = _local_target(raw)
                if target is not None and not _exists(root, adr.parent, target):
                    dead.append(DeadReference(relative, lineno, "link", target))
    return dead


def load_baseline(path: Path) -> set[tuple[str, str]]:
    """Known dead references from `<adr path>: <target>` lines (`#` comments allowed)."""
    if not path.is_file():
        return set()
    entries: set[tuple[str, str]] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        adr, separator, target = line.partition(":")
        adr, target = adr.strip(), target.strip()
        if not separator or not adr or not target:
            raise ValueError(f"{path}:{lineno}: expected `<adr path>: <target>`")
        entries.add((adr, target))
    return entries


def new_dead_references(root: Path = ROOT, baseline_path: Path = DEFAULT_BASELINE) -> list[DeadReference]:
    """Dead references not listed in the baseline (the ones that fail CI)."""
    known = load_baseline(baseline_path)
    return [reference for reference in dead_references(root) if reference.key() not in known]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: parent of scripts/)")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE, help="known dead references to ignore")
    args = parser.parse_args(argv)
    try:
        new = new_dead_references(args.root, args.baseline)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for reference in new:
        print(reference)
    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
