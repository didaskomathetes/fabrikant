"""JavaScript coverage of the web UI, collected from Playwright/Chromium browser tests.

Chromium's V8 precise coverage (CDP ``Profiler``) is snapshotted when a browser closes and
converted to LCOV (``coverage-js.lcov``).  ``conftest.py`` installs the transparent wrapper
around ``playwright.sync_api.sync_playwright`` for a pytest session and merges the files of
parallel xdist workers into the final report.  Only files served from ``src/fabrikant/web``
(not ``vendor/``) are kept; their URLs map back to the repository-relative source paths.
"""

from __future__ import annotations

import bisect
import contextlib
import heapq
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "src" / "fabrikant" / "web"
# Default lcov report next to the Python coverage.xml; overridable for tests/tools.
REPORT_ENV = "FABRIKANT_JS_COVERAGE_REPORT"
DEFAULT_REPORT = Path("coverage-js.lcov")
PARTIAL_DIR = REPO_ROOT / ".fabrikant" / "js-coverage"


@dataclass(frozen=True)
class _ParsedSource:
    """Line offsets and comment-stripped text, cached per script."""

    text: str
    stripped: str
    line_starts: list[int]
    line_ends: list[int]


def _strip_comments(source: str) -> str:
    """Blank out JS comments (keeping offsets/newlines); strings are left intact.

    Heuristic state machine: regex literals containing quotes or ``${...}`` in template
    literals can flip its state and leave comments unstripped (affects line
    classification only, never offsets)."""
    out = list(source)
    i, n, state = 0, len(source), "code"
    while i < n:
        c = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if state == "code":
            if c == "/" and nxt == "/":
                out[i] = out[i + 1] = " "
                i += 2
                state = "line"
            elif c == "/" and nxt == "*":
                out[i] = out[i + 1] = " "
                i += 2
                state = "block"
            else:
                if c in "\"'`":
                    state = c
                i += 1
        elif state == "line":
            if c == "\n":
                state = "code"
            else:
                out[i] = " "
            i += 1
        elif state == "block":
            if c == "*" and nxt == "/":
                out[i] = out[i + 1] = " "
                i += 2
                state = "code"
            else:
                if c != "\n":
                    out[i] = " "
                i += 1
        else:  # string / template literal
            if c == "\\":
                i += 2
            else:
                if c == state:
                    state = "code"
                i += 1
    return "".join(out)


def _parse_source(source: str) -> _ParsedSource:
    stripped = _strip_comments(source)
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    for line in source.splitlines(keepends=True):
        starts.append(pos)
        ends.append(pos + len(line.rstrip("\r\n")))
        pos += len(line)
    if not starts:
        starts, ends = [0], [0]
    return _ParsedSource(source, stripped, starts, ends)


def _flatten_ranges(functions: list[dict[str, Any]]) -> list[tuple[int, int, int]]:
    ranges: list[tuple[int, int, int]] = []
    for function in functions:
        for item in function.get("ranges") or []:
            start, end = item.get("startOffset"), item.get("endOffset")
            count = item.get("count", 0)
            if isinstance(start, int) and isinstance(end, int) and isinstance(count, (int, float)) and 0 <= start < end:
                ranges.append((start, end, int(count)))
    return ranges


def _effective_segments(ranges: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """Split nested V8 ranges into disjoint (start, end, count) segments (innermost wins)."""
    if not ranges:
        return []
    events: list[tuple[int, int, int, int, int]] = []  # (pos, kind: 0=start/1=end, span, -start, count)
    for start, end, count in ranges:
        events.append((start, 0, end - start, -start, count))
        events.append((end, 1, end - start, -start, count))
    events.sort()
    heap: list[tuple[int, int, int, int]] = []
    segments: list[tuple[int, int, int]] = []
    last_pos: int | None = None
    for pos, kind, span, neg_start, count in events:
        if last_pos is not None and pos > last_pos:
            while heap and heap[0][2] <= last_pos:
                heapq.heappop(heap)
            if heap:
                segments.append((last_pos, pos, heap[0][3]))
        if kind == 0:
            heapq.heappush(heap, (span, neg_start, pos + span, count))
        last_pos = pos
    # Merge adjacent segments with the same count.
    merged: list[tuple[int, int, int]] = []
    for start, end, count in segments:
        if merged and merged[-1][1] == start and merged[-1][2] == count:
            merged[-1] = (merged[-1][0], end, count)
        elif start < end:
            merged.append((start, end, count))
    return merged


def _utf16_offset_map(source: str) -> list[int] | None:
    """Map UTF-16 code-unit offsets (V8/CDP) to Python ``str`` indices; None for BMP-only sources."""
    if not any(ord(char) > 0xFFFF for char in source):
        return None
    mapping: list[int] = [0]
    for index, char in enumerate(source):
        mapping.extend([index + 1] * (2 if ord(char) > 0xFFFF else 1))
    return mapping


def _convert_utf16_ranges(ranges: list[tuple[int, int, int]], source: str) -> list[tuple[int, int, int]]:
    """Convert V8 range offsets (UTF-16 code units) to Python code-point indices in ``source``."""
    mapping = _utf16_offset_map(source)
    if mapping is None:
        return ranges
    limit = len(mapping) - 1

    def index(offset: int) -> int:
        if offset <= 0:
            return 0
        if offset >= limit:
            return mapping[-1]
        return mapping[offset]

    return [(index(start), index(end), count) for start, end, count in ranges]


def coverage_lines(source: str, functions: list[dict[str, Any]]) -> dict[int, bool]:
    """Executable 1-based lines of ``source`` → covered? from CDP function coverage ranges."""
    parsed = _parse_source(source)
    ranges = _convert_utf16_ranges(_flatten_ranges(functions), source)
    segments = _effective_segments(ranges)
    segment_ends = [end for _, end, _ in segments]
    result: dict[int, bool] = {}
    for line_index, (line_start, line_end) in enumerate(zip(parsed.line_starts, parsed.line_ends, strict=True)):
        stripped_line = parsed.stripped[line_start:line_end]
        if not stripped_line.strip():
            continue  # blank or comment-only line
        covered = False
        executable = False
        seg_index = bisect.bisect_right(segment_ends, line_start)
        while seg_index < len(segments):
            seg_start, seg_end, count = segments[seg_index]
            if seg_start >= line_end:
                break
            a, b = max(seg_start, line_start), min(seg_end, line_end)
            if a < b and stripped_line[a - line_start : b - line_start].strip():
                executable = True
                if count > 0:
                    covered = True
            seg_index += 1
        if executable or not segments:
            result[line_index + 1] = covered
    return result


def _source_path(url: str) -> Path | None:
    """Map a served JS URL (e.g. ``http://host/app.js``) to its file under ``src/fabrikant/web``."""
    if not url:
        return None
    parsed = urlparse(url)
    path = unquote(parsed.path).lstrip("/")
    if not path.endswith(".js") or "vendor" in Path(path).parts or ".." in Path(path).parts:
        return None
    candidate = (WEB_DIR / path).resolve()
    try:
        candidate.relative_to(WEB_DIR.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


class CoverageCollector:
    """Accumulates line coverage over pages/scripts and writes an LCOV report."""

    def __init__(self) -> None:
        self.lines: dict[str, dict[int, int]] = {}
        self._sources: dict[Path, _ParsedSource] = {}
        self._pages: dict[int, tuple[Any, Any]] = {}

    def has_data(self) -> bool:
        return bool(self.lines)

    def add_lines(self, path: Path, lines: dict[int, bool]) -> None:
        rel = path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        target = self.lines.setdefault(rel, {})
        for line, covered in lines.items():
            if covered:
                target[line] = target.get(line, 0) + 1
            else:
                target.setdefault(line, 0)

    def add_script(self, url: str, functions: list[dict[str, Any]]) -> None:
        path = _source_path(url)
        if path is None:
            return
        if path not in self._sources:
            self._sources[path] = _parse_source(path.read_text(encoding="utf-8"))
        source = self._sources[path].text
        self.add_lines(path, coverage_lines(source, functions))

    def start_page(self, page: Any) -> None:
        """Start precise coverage on a Playwright page via a CDP session (best effort).

        Engines without CDP (firefox/webkit) or a failing CDP setup leave the page
        uninstrumented without failing the test."""
        try:
            cdp = page.context.new_cdp_session(page)
            cdp.send("Profiler.enable")
            cdp.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})
        except Exception:  # no CDP or page already gone: coverage must never fail a test
            return
        self._pages[id(page)] = (page, cdp)

    def stop_page(self, page: Any) -> None:
        """Take the page's V8 coverage and detach its CDP session (best effort)."""
        entry = self._pages.pop(id(page), None)
        if entry is None:
            return
        _, cdp = entry
        try:
            result = cdp.send("Profiler.takePreciseCoverage").get("result", [])
            for script in result:
                self.add_script(str(script.get("url", "")), script.get("functions") or [])
            cdp.send("Profiler.stopPreciseCoverage")
        except Exception:  # the page/browser may already be gone during teardown
            pass
        finally:
            with contextlib.suppress(Exception):  # best-effort teardown; never fail the test
                cdp.detach()

    def stop_all(self) -> None:
        for page, _ in list(self._pages.values()):
            self.stop_page(page)

    def to_lcov(self) -> str:
        out: list[str] = []
        for path in sorted(self.lines):
            lines = self.lines[path]
            covered = sum(1 for hits in lines.values() if hits > 0)
            out += ["TN:", f"SF:{path}"]
            out += [f"DA:{line},{hits}" for line, hits in sorted(lines.items())]
            out += [f"LF:{len(lines)}", f"LH:{covered}", "end_of_record"]
        return "\n".join(out) + ("\n" if out else "")


def report_path() -> Path:
    configured = os.environ.get(REPORT_ENV)
    return Path(configured) if configured else REPO_ROOT / DEFAULT_REPORT


def partial_dir() -> Path:
    configured = os.environ.get(REPORT_ENV)
    base = Path(configured).parent if configured else REPO_ROOT
    return base / ".fabrikant" / "js-coverage"


def write_partial(collector: CoverageCollector, name: str) -> None:
    """Write one process's coverage as JSON (merged by the xdist controller)."""
    if not collector.has_data():
        return
    directory = partial_dir()
    directory.mkdir(parents=True, exist_ok=True)
    payload = {path: {str(line): hits for line, hits in lines.items()} for path, lines in collector.lines.items()}
    (directory / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def merge_partials() -> None:
    """Merge all worker partials into the final lcov report.

    Without data, any existing report file is removed so a scan never picks up a stale one."""
    directory = partial_dir()
    merged: dict[str, dict[int, int]] = {}
    for partial in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(partial.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for path, lines in data.items():
            target = merged.setdefault(str(path), {})
            for line, hits in lines.items():
                line_no, hits_int = int(line), int(hits)
                target[line_no] = target.get(line_no, 0) + hits_int
    path = report_path()
    if merged:
        collector = CoverageCollector()
        collector.lines = merged
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(collector.to_lcov(), encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    if directory.is_dir():
        shutil.rmtree(directory, ignore_errors=True)


class _CoveredBrowser:
    """Proxy around a Playwright Browser that instruments its own ``new_page()`` pages.

    Pages created via ``browser.new_context().new_page()`` are not instrumented."""

    def __init__(self, inner: Any, collector: CoverageCollector) -> None:
        self._inner = inner
        self._collector = collector
        self._pages: list[Any] = []

    def new_page(self, *args: Any, **kwargs: Any) -> Any:
        page = self._inner.new_page(*args, **kwargs)
        self._collector.start_page(page)
        self._pages.append(page)
        return page

    def close(self, *args: Any, **kwargs: Any) -> Any:
        for page in self._pages:
            self._collector.stop_page(page)
        self._pages.clear()
        return self._inner.close(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _CoveredBrowserType:
    def __init__(self, inner: Any, collector: CoverageCollector) -> None:
        self._inner = inner
        self._collector = collector

    def launch(self, *args: Any, **kwargs: Any) -> _CoveredBrowser:
        return _CoveredBrowser(self._inner.launch(*args, **kwargs), self._collector)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _CoveredPlaywright:
    def __init__(self, inner: Any, collector: CoverageCollector) -> None:
        self._inner = inner
        self._collector = collector

    @property
    def chromium(self) -> _CoveredBrowserType:
        return _CoveredBrowserType(self._inner.chromium, self._collector)

    @property
    def firefox(self) -> _CoveredBrowserType:
        return _CoveredBrowserType(self._inner.firefox, self._collector)

    @property
    def webkit(self) -> _CoveredBrowserType:
        return _CoveredBrowserType(self._inner.webkit, self._collector)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _CoveredPlaywrightContext:
    def __init__(self, inner: Any, collector: CoverageCollector) -> None:
        self._inner = inner
        self._collector = collector

    def start(self) -> _CoveredPlaywright:
        return _CoveredPlaywright(self._inner.start(), self._collector)

    def __enter__(self) -> _CoveredPlaywright:
        return _CoveredPlaywright(self._inner.__enter__(), self._collector)

    def __exit__(self, *exc: Any) -> Any:
        self._collector.stop_all()
        return self._inner.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def install(collector: CoverageCollector) -> Any:
    """Patch ``playwright.sync_api.sync_playwright`` to instrument pages; returns restore callback."""
    import playwright.sync_api as sync_api

    original = sync_api.sync_playwright

    def factory() -> _CoveredPlaywrightContext:
        return _CoveredPlaywrightContext(original(), collector)

    sync_api.sync_playwright = factory

    def restore() -> None:
        sync_api.sync_playwright = original

    return restore
