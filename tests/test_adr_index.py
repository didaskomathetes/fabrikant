"""ADR invariants of the working tree: numbers unique, header matches filename,
index complete + sorted, references point to existing ADRs.

Number assignment/repair: scripts/check-adr-numbers.py (tests/test_check_adr_numbers.py)."""

from __future__ import annotations

import re
from pathlib import Path

from helpers import load_script

ROOT = Path(__file__).resolve().parent.parent
ADR_DIR = ROOT / "docs" / "adr"
_FILE_RE = re.compile(r"^(\d{4})-[a-z0-9-]+\.md$")
_ROW_RE = re.compile(r"^\| \[(\d{4})\]\(([^)]+)\) \|", re.M)


def _adr_files() -> list[Path]:
    return sorted(p for p in ADR_DIR.glob("*.md") if p.name != "README.md")


def test_adr_filenames_follow_convention():
    bad = [p.name for p in _adr_files() if not _FILE_RE.match(p.name)]
    assert not bad, f"filename not `NNNN-short-title.md`: {bad}"


def test_adr_numbers_are_unique():
    """Parallel branches must not assign the same number twice (renumbering 2026-10-20)."""
    seen: dict[str, str] = {}
    dupes = []
    for p in _adr_files():
        num = p.name[:4]
        if num in seen:
            dupes.append(f"{num}: {seen[num]} + {p.name}")
        seen[num] = p.name
    assert not dupes, "ADR number duplicated — use `python scripts/check-adr-numbers.py fix`: " + "; ".join(dupes)


def test_adr_header_matches_filename():
    bad = []
    for p in _adr_files():
        first = p.read_text().splitlines()[0]
        if not first.startswith(f"# ADR {p.name[:4]}:"):
            bad.append(f"{p.name}: {first!r}")
    assert not bad, f"header number ≠ filename: {bad}"


def test_adr_index_lists_every_adr_once_in_order():
    rows = _ROW_RE.findall((ADR_DIR / "README.md").read_text())
    links = [link for _, link in rows]
    assert links == [p.name for p in _adr_files()], "docs/adr/README.md: index incomplete/unsorted"
    assert all(link.startswith(num) for num, link in rows), "index number ≠ linked file"


_REF_RE = re.compile(r"\bADR[ -]?(\d{4})((?:/\d{4})*)")
# Where ADR references live; runs/ and state/ are runtime data.
_REF_SOURCES = (
    "README.md",
    "fabrikant.env.example",
    "deploy",
    "docs",
    "projects",
    "prompts",
    "scripts",
    "src",
    "tests",
    "web",
)
# Fixture ADRs of a temp repo, not real references.
_REF_EXEMPT = frozenset({"tests/test_check_adr_numbers.py"})


def test_adr_references_point_to_existing_adrs():
    """`ADR NNNN` (also `ADR NNNN/MMMM`) must point to an existing ADR — catches references
    to numbers that were used and moved away again (e.g. 0007). It does not check whether
    the reference means the *right* ADR."""
    existing = {p.name[:4] for p in _adr_files()}
    bad = []
    for src in _REF_SOURCES:
        base = ROOT / src
        files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file()]
        for f in files:
            if f.relative_to(ROOT).as_posix() in _REF_EXEMPT:
                continue
            try:
                text = f.read_text()
            except UnicodeDecodeError:
                continue  # binary files
            for i, line in enumerate(text.splitlines(), 1):
                for m in _REF_RE.finditer(line):
                    nums = [m.group(1), *filter(None, m.group(2).split("/"))]
                    bad += [f"{f.relative_to(ROOT)}:{i}: ADR {n}" for n in nums if n not in existing]
    assert not bad, "reference to non-existing ADR:\n" + "\n".join(bad)


def test_accepted_adrs_have_no_new_dead_paths_or_links():
    """Accepted, non-superseded ADRs reference existing paths/links (baseline: known dead refs on main)."""
    mod = load_script("check-adr-links.py", "check_adr_links_index")
    assert mod.new_dead_references(ROOT) == []
    assert mod.load_baseline(mod.DEFAULT_BASELINE) <= {reference.key() for reference in mod.dead_references(ROOT)}
