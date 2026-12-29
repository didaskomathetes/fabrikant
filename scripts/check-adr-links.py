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
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)", re.DOTALL)
_REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(<[^>]*>|\S+)", re.MULTILINE)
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


def _status_value(line: str) -> str | None:
    """Status value of a status header line (`**Status:** …`, `Status: …`, `- Status: …`)."""
    text = line.strip()
    if text.startswith("-"):
        text = text[1:].lstrip()
    elif text.startswith("* "):
        text = text[2:].lstrip()
    text = text.lstrip("*")
    if text[:6].lower() != "status":
        return None
    rest = text[6:].lstrip("*").lstrip()
    if not rest.startswith(":"):
        return None
    value = rest[1:].lstrip("*").strip()
    return value or None


def _is_header_key(line: str) -> bool:
    """True for a `**Key:**` or `**Key**:` header line."""
    text = line.strip()
    if not text.startswith("**"):
        return False
    end = text.find("**", 2)
    if end == -1:
        return False
    return text[2:end].rstrip().endswith(":") or text[end + 2 :].lstrip().startswith(":")


def adr_status(text: str) -> str | None:
    """Status header value (`**Status:** …`, `Status: …` or `- Status: …`), or None.

    Wrapped status headers are joined up to the next blank or `**Key:**` line.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines[:20]):
        value = _status_value(line)
        if value is None:
            continue
        parts = [value]
        for continuation in lines[index + 1 :]:
            if not continuation.strip() or _is_header_key(continuation):
                break
            parts.append(continuation.strip())
        return " ".join(parts)
    return None


def is_enforced(text: str) -> bool:
    """True for accepted, non-superseded ADRs whose references are checked."""
    status = adr_status(text)
    if status is None or not re.match(r"accepted\b", status, re.IGNORECASE):
        return False
    return re.search(r"\bsuperseded\b(?!\s+in\s+part)", status, re.IGNORECASE) is None


def _flush_block(blocks: list[tuple[int, str]], current: list[str], start: int) -> list[str]:
    """Append the pending prose block (if any) and return a fresh buffer."""
    if current:
        blocks.append((start, "\n".join(current)))
        return []
    return current


def _fence_edge(line: str) -> str | None:
    """Fence marker character (`` ` `` or `~`) when `line` starts a code fence, or None."""
    match = _FENCE_RE.match(line)
    return match.group(1)[0] if match else None


def _prose_blocks(text: str) -> list[tuple[int, str]]:
    """`(first line number, text)` of consecutive non-blank prose lines outside fenced code."""
    blocks: list[tuple[int, str]] = []
    current: list[str] = []
    start = 0
    fence: str | None = None
    for lineno, line in enumerate(text.splitlines(), 1):
        edge = _fence_edge(line)
        if fence is not None:
            if edge == fence:
                fence = None
            continue
        if edge is not None:
            current = _flush_block(blocks, current, start)
            fence = edge
            continue
        if not line.strip():
            current = _flush_block(blocks, current, start)
            continue
        if not current:
            start = lineno
        current.append(line)
    _flush_block(blocks, current, start)
    return blocks


def _backtick_run_end(text: str, start: int) -> int:
    """End offset of the backtick run starting at `start`."""
    end = start
    while end < len(text) and text[end] == "`":
        end += 1
    return end


def _find_closing_run(text: str, start: int, width: int) -> int | None:
    """End offset of the next backtick run of exactly `width` at/after `start`, or None."""
    position = start
    while position < len(text):
        position = text.find("`", position)
        if position == -1:
            return None
        end = _backtick_run_end(text, position)
        if end - position == width:
            return end
        position = end
    return None


def _code_spans(text: str) -> list[tuple[int, int, str]]:
    """`(start, end, content)` of Markdown code spans in `text` (spans may wrap lines)."""
    spans: list[tuple[int, int, str]] = []
    position = 0
    while position < len(text):
        start = text.find("`", position)
        if start == -1:
            break
        open_end = _backtick_run_end(text, start)
        width = open_end - start
        close_end = _find_closing_run(text, open_end, width)
        if close_end is None:
            position = open_end
            continue
        content = text[open_end : close_end - width]
        if content:
            spans.append((start, close_end, content))
        position = close_end
    return spans


def _without_code_spans(text: str) -> str:
    """`text` with code spans blanked out (newlines preserved for line numbers)."""
    chars = list(text)
    for start, end, _ in _code_spans(text):
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


def _path_target(span: str) -> str | None:
    """The backticked path (first token) when `span` starts with a checked prefix.

    Placeholders (`…`, `...`, `<name>`) are patterns, not literal paths.
    """
    parts = span.strip().split()
    if not parts or not parts[0].startswith(PATH_PREFIXES):
        return None
    target = parts[0]
    if "…" in target or "..." in target or "<" in target:
        return None
    return target


def _link_targets(text: str) -> list[tuple[int, str]]:
    """`(offset, raw target)` of Markdown inline links and reference-definition destinations."""
    without_code = _without_code_spans(text)
    targets = [(match.start(), match.group(1).strip()) for match in _LINK_RE.finditer(without_code)]
    targets.extend((match.start(), match.group(1)) for match in _REF_DEF_RE.finditer(without_code))
    return sorted(targets)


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


def _inside(root_resolved: Path, candidate: Path) -> bool:
    """Whether `candidate` resolves inside `root_resolved` and exists."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return (resolved == root_resolved or root_resolved in resolved.parents) and resolved.exists()


def _exists(root: Path, base: Path, target: str) -> bool:
    """Whether `target` exists inside `root` (absolute targets start at the repository root)."""
    root_resolved = root.resolve()
    if "*" in target:
        if target.startswith("/"):
            pattern_root, pattern = root_resolved, target.lstrip("/")
        else:
            pattern_root, pattern = base, target
        try:
            candidates = list(pattern_root.glob(pattern))
        except (OSError, ValueError):
            return False
        return any(_inside(root_resolved, candidate) for candidate in candidates)
    candidate = root_resolved / target.lstrip("/") if target.startswith("/") else base / target
    return _inside(root_resolved, candidate)


def _dead_in_block(root: Path, adr: Path, relative: str, start: int, block: str) -> list[DeadReference]:
    """Dead path and link references in one prose block."""
    found: list[tuple[int, int, DeadReference]] = []
    for offset, _, span in _code_spans(block):
        target = _path_target(span)
        if target is not None and not _exists(root, root, target):
            line = start + block.count("\n", 0, offset)
            found.append((offset, 0, DeadReference(relative, line, "path", target)))
    for offset, raw in _link_targets(block):
        target = _local_target(raw)
        if target is not None and not _exists(root, adr.parent, target):
            line = start + block.count("\n", 0, offset)
            found.append((offset, 1, DeadReference(relative, line, "link", target)))
    found.sort(key=lambda item: (item[0], item[1]))
    return [reference for _, _, reference in found]


def _dead_in_adr(root: Path, adr: Path, text: str) -> list[DeadReference]:
    """Dead references in one enforced ADR."""
    relative = adr.relative_to(root).as_posix()
    dead: list[DeadReference] = []
    for start, block in _prose_blocks(text):
        dead.extend(_dead_in_block(root, adr, relative, start, block))
    return dead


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
        if is_enforced(text):
            dead.extend(_dead_in_adr(root, adr, text))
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
