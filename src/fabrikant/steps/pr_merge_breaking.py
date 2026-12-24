"""Breaking-change detection for ``pr_merge`` squash commits (issue #993).

A commit marks a breaking change by a Conventional Commit subject with ``!`` before the colon
(``type!:`` / ``type(scope)!:``) or by a ``BREAKING CHANGE:`` / ``BREAKING-CHANGE:`` footer in its
body. The footer text runs to the end of its paragraph (up to the next blank line). PR text marks a
breaking change by a title with ``!`` before the colon or by such a footer in its body.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..hosting.base import Commit

#: Conventional Commit types (same list as ``scripts/check-commit-subject.py``).
CONVENTIONAL_TYPES = ("feat", "fix", "perf", "docs", "test", "refactor", "build", "ci", "chore", "style", "revert")
_TYPES = "|".join(CONVENTIONAL_TYPES)
_SCOPE = r"(?:\([a-z0-9][a-z0-9_./-]*\))?"
_CONVENTIONAL_RE = re.compile(rf"^(?P<type>{_TYPES})(?P<scope>{_SCOPE})(?P<bang>!)?: (?P<description>\S.*)$")
_BREAKING_SUBJECT_RE = re.compile(rf"^(?:{_TYPES}){_SCOPE}!:")
_FOOTER_RE = re.compile(r"^(?:BREAKING CHANGE|BREAKING-CHANGE):[ \t]*(?P<text>.*)$")


@dataclass(frozen=True)
class BreakingInfo:
    """Breaking markers found in one commit message or PR text."""

    subject: str
    """First line of the message/title."""
    subject_breaks: bool
    """Whether the subject/title carries the ``!`` marker."""
    footer_texts: tuple[str, ...]
    """Breaking footer texts, in order."""

    @property
    def breaks(self) -> bool:
        """Whether any breaking marker is present."""
        return self.subject_breaks or bool(self.footer_texts)


def _first_line(text: str) -> str:
    """The subject/title line of ``text`` ("" when empty)."""
    lines = text.splitlines()
    return lines[0].strip() if lines else ""


def footer_texts(body: str) -> tuple[str, ...]:
    """Breaking footer texts in ``body``, each running to the end of its paragraph.

    A footer starts on a line with ``BREAKING CHANGE:`` or ``BREAKING-CHANGE:`` and continues over
    following non-blank lines until the next blank line.
    """
    lines = body.splitlines()
    found: list[str] = []
    i = 0
    while i < len(lines):
        match = _FOOTER_RE.match(lines[i])
        if not match:
            i += 1
            continue
        block = [match.group("text")]
        i += 1
        while i < len(lines) and lines[i].strip():
            block.append(lines[i])
            i += 1
        found.append("\n".join(block).strip())
    return tuple(found)


def commit_breaking_info(message: str) -> BreakingInfo:
    """Breaking markers of one commit ``message`` (subject and body)."""
    subject = _first_line(message)
    parts = message.split("\n", 1)
    body = parts[1] if len(parts) > 1 else ""
    return BreakingInfo(
        subject=subject,
        subject_breaks=_BREAKING_SUBJECT_RE.match(subject) is not None,
        footer_texts=footer_texts(body),
    )


def pr_text_breaking_info(title: str, body: str) -> BreakingInfo:
    """Breaking markers of PR text: ``!`` before the title colon or a footer in ``body``."""
    first = _first_line(title)
    head, colon, _ = first.partition(":")
    return BreakingInfo(
        subject=first,
        subject_breaks=bool(colon) and "!" in head,
        footer_texts=footer_texts(body),
    )


def breaking_commits(commits: Sequence[Commit]) -> list[tuple[Commit, BreakingInfo]]:
    """The breaking commits among ``commits``, in their order."""
    out: list[tuple[Commit, BreakingInfo]] = []
    for commit in commits:
        info = commit_breaking_info(commit.message)
        if info.breaks:
            out.append((commit, info))
    return out


def breaking_footer_text(commit: Commit, info: BreakingInfo) -> str:
    """The text one breaking commit contributes to the squash message.

    Its first breaking footer when it has one, else its subject line (a commit marked only by ``!``)."""
    return info.footer_texts[0] if info.footer_texts else (info.subject or commit.sha)


def breaking_footers(breaking: Sequence[tuple[Commit, BreakingInfo]]) -> list[str]:
    """Unique ``BREAKING CHANGE:`` footer texts, in commit order, duplicates dropped."""
    seen: set[str] = set()
    out: list[str] = []
    for commit, info in breaking:
        text = breaking_footer_text(commit, info)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def append_breaking_footers(body: str, footers: Sequence[str]) -> str:
    """Append one ``BREAKING CHANGE:`` footer per entry to ``body`` (blank-line separated)."""
    if not footers:
        return body
    added = "\n".join(f"BREAKING CHANGE: {text}" for text in footers)
    prefix = body.rstrip()
    return f"{prefix}\n\n{added}" if prefix else added


def mark_subject_breaking(title: str) -> tuple[str, bool]:
    """Add ``!`` before the colon of a Conventional Commit title.

    Returns ``(title, True)`` when the title is Conventional (already marked titles are returned
    unchanged), else ``(title, False)``.
    """
    first = _first_line(title)
    match = _CONVENTIONAL_RE.match(first)
    if match is None:
        return title, False
    if match.group("bang"):
        return title, True
    marked = f"{match.group('type')}{match.group('scope')}!: {match.group('description')}"
    rest = title.split("\n", 1)[1] if "\n" in title else ""
    return (f"{marked}\n{rest}" if rest else marked), True
