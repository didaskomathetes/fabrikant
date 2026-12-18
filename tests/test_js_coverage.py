"""Tests for tests/js_coverage.py: V8 ranges → lines, LCOV, Playwright wrapper and merge."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import js_coverage as jc


def _offsets(source: str, *needles: str) -> list[int]:
    return [source.index(n) for n in needles]


def test_strip_comments_keeps_offsets_and_strings():
    source = '// line\nconst a = "x // y";\n/* block\n two */ b = 1;\n'
    stripped = jc._strip_comments(source)
    assert len(stripped) == len(source)
    assert stripped.count("\n") == source.count("\n")
    assert '"x // y"' in stripped  # strings are not comments
    assert "line" not in stripped and "block" not in stripped and "two" not in stripped
    assert "const a" in stripped and "b = 1;" in stripped


def test_coverage_lines_marks_covered_and_uncovered_function_bodies():
    source = "// header\nfunction hi(x) {\n  if (x) {\n    return 1;\n  } else {\n    return 2;\n  }\n}\nhi(true);\n"
    fn_start, then_start, _return1, else_start, return2 = (
        source.index("function hi"),
        source.index("  if (x)"),
        source.index("    return 1;"),
        source.index("  } else {"),
        source.index("    return 2;"),
    )
    functions = [
        {
            "ranges": [
                {"startOffset": 0, "endOffset": len(source), "count": 1},
                {"startOffset": fn_start, "endOffset": return2 + 20, "count": 1},
                {"startOffset": then_start, "endOffset": else_start, "count": 1},
                {"startOffset": return2, "endOffset": return2 + len("    return 2;"), "count": 0},
            ]
        }
    ]
    lines = jc.coverage_lines(source, [{"ranges": functions[0]["ranges"]}])
    assert 1 not in lines  # comment-only line is not executable
    assert lines[2] and lines[3] and lines[4] and lines[9]
    assert lines[6] is False  # unexecuted else branch


def test_coverage_lines_without_ranges_and_malformed_ranges():
    source = "const a = 1;\n\nconst b = 2;\n"
    assert jc.coverage_lines(source, []) == {1: False, 3: False}
    bad = [{"ranges": [{"startOffset": "x", "endOffset": 1, "count": 1}, {"startOffset": 5, "endOffset": 2}]}]
    assert jc.coverage_lines(source, bad) == {1: False, 3: False}


def test_coverage_lines_converts_utf16_offsets_for_non_bmp_characters():
    """V8 offsets are UTF-16 code units: an emoji shifts later offsets by one code point."""
    source = 'const s = "😀";\nconst a = 1;\nconst b = 2;\n'

    def utf16_len(text: str) -> int:
        return len(text.encode("utf-16-le")) // 2

    line3_utf16 = utf16_len(source[: source.index("const b")])
    functions = [
        {
            "ranges": [
                {"startOffset": 0, "endOffset": line3_utf16, "count": 1},
                {"startOffset": line3_utf16, "endOffset": utf16_len(source), "count": 0},
            ]
        }
    ]
    assert jc.coverage_lines(source, functions) == {1: True, 2: True, 3: False}


def test_coverage_lines_skips_segments_before_each_line():
    source = "const a = 1;\n\n// gap\nconst b = 2;\nconst c = 3;\n"
    functions = [
        {
            "ranges": [
                {"startOffset": 0, "endOffset": 12, "count": 1},
                {"startOffset": source.index("const b"), "endOffset": source.index("const c"), "count": 0},
                {"startOffset": source.index("const c"), "endOffset": len(source), "count": 1},
            ]
        }
    ]
    assert jc.coverage_lines(source, functions) == {1: True, 4: False, 5: True}


def test_coverage_lines_merges_adjacent_segments():
    source = "const a = 1;\nconst b = 2;\n"
    segments = jc._effective_segments([(0, 10, 1), (10, len(source), 1)])
    assert segments == [(0, len(source), 1)]
    assert jc.coverage_lines(source, [{"ranges": [{"startOffset": 0, "endOffset": len(source), "count": 1}]}]) == {
        1: True,
        2: True,
    }


def test_source_path_maps_served_ui_scripts_only():
    assert jc._source_path("") is None
    assert jc._source_path("http://127.0.0.1:8321/app.js") == jc.WEB_DIR / "app.js"
    assert jc._source_path("http://127.0.0.1:8321/vendor/cytoscape.min.js") is None
    assert jc._source_path("http://127.0.0.1:8321/../server.py") is None
    assert jc._source_path("http://127.0.0.1:8321/i18n/en.json") is None
    assert jc._source_path("http://127.0.0.1:8321/missing.js") is None


def test_collector_adds_scripts_and_writes_lcov(monkeypatch):
    collector = jc.CoverageCollector()
    monkeypatch.setattr(jc, "_source_path", lambda url: jc.WEB_DIR / "app.js" if url.endswith("/app.js") else None)
    monkeypatch.setattr(jc, "coverage_lines", lambda source, functions: {1: True, 2: False})
    collector.add_script("http://x/app.js", [])
    collector.add_script("http://x/app.js", [])
    collector.add_script("http://x/ignored.js", [])
    assert collector.has_data()
    lcov = collector.to_lcov()
    assert "SF:src/fabrikant/web/app.js" in lcov
    assert "DA:1,2" in lcov and "DA:2,0" in lcov
    assert "LF:2" in lcov and "LH:1" in lcov
    assert lcov.rstrip().endswith("end_of_record")


def test_collector_page_lifecycle_snapshots_and_ignores_errors(monkeypatch):
    collector = jc.CoverageCollector()
    sent: list[tuple[str, Any]] = []

    class Cdp:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def send(self, method: str, params: Any = None) -> dict:
            sent.append((method, params))
            if self.fail and method == "Profiler.takePreciseCoverage":
                raise RuntimeError("gone")
            if method == "Profiler.takePreciseCoverage":
                return {"result": [{"url": "http://x/app.js", "functions": []}]}
            return {}

        def detach(self) -> None:
            sent.append(("detach", None))

    class Context:
        fail = False

        def new_cdp_session(self, page: Any) -> Cdp:
            return Cdp(self.fail)

    page = SimpleNamespace(context=Context())
    monkeypatch.setattr(collector, "add_script", lambda url, functions: sent.append(("add", url)))
    collector.start_page(page)
    collector.stop_page(page)
    assert ("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True}) in sent
    assert ("add", "http://x/app.js") in sent
    assert sent[-1] == ("detach", None)

    # A failing coverage pull must not leave the CDP session attached or raise during teardown.
    sent.clear()
    Context.fail = True
    page2 = SimpleNamespace(context=Context())
    collector.start_page(page2)
    collector.stop_page(page2)
    assert ("Profiler.takePreciseCoverage", None) in sent
    assert sent[-1] == ("detach", None)
    collector.stop_all()  # no active pages left

    # A failing detach is swallowed like the rest of the teardown.
    class DetachFailCdp(Cdp):
        def detach(self) -> None:
            raise RuntimeError("already gone")

    class DetachFailContext:
        def new_cdp_session(self, page: Any) -> DetachFailCdp:
            return DetachFailCdp()

    collector.start_page(SimpleNamespace(context=DetachFailContext()))
    collector.stop_all()


def test_collector_start_page_ignores_cdp_errors_and_non_chromium_pages():
    """Firefox/webkit have no CDP and a dying session must not fail the test."""
    collector = jc.CoverageCollector()

    class NoCdpContext:
        def new_cdp_session(self, page):
            raise AttributeError("new_cdp_session")

    page = SimpleNamespace(context=NoCdpContext())
    collector.start_page(page)  # must not raise
    collector.stop_page(page)  # uninstrumented page → no-op
    collector.stop_all()
    browser = jc._CoveredBrowser(SimpleNamespace(new_page=lambda: page, close=lambda: None), collector)
    assert browser.new_page() is page  # wrapper returns the page despite no CDP
    browser.close()

    class FailingSendCdp:
        def send(self, method, params=None):
            raise RuntimeError("browser gone")

    class FailingContext:
        def new_cdp_session(self, page):
            return FailingSendCdp()

    collector.start_page(SimpleNamespace(context=FailingContext()))
    collector.stop_all()


def test_partial_merge_and_lcov_report(tmp_path, monkeypatch):
    report = tmp_path / "coverage-js.lcov"
    monkeypatch.setenv(jc.REPORT_ENV, str(report))
    first = jc.CoverageCollector()
    first.add_lines(jc.WEB_DIR / "app.js", {1: True, 2: False})
    second = jc.CoverageCollector()
    second.add_lines(jc.WEB_DIR / "app.js", {1: True, 2: True})
    jc.write_partial(first, "gw0")
    jc.write_partial(second, "gw1")
    jc.write_partial(jc.CoverageCollector(), "empty")  # no data → no file
    (tmp_path / ".fabrikant" / "js-coverage" / "broken.json").write_text("{not json")
    jc.merge_partials()
    text = report.read_text()
    assert "DA:1,2" in text and "DA:2,1" in text and "LF:2" in text and "LH:2" in text
    assert not (tmp_path / ".fabrikant" / "js-coverage").exists()

    # No partials → no report is written.
    report.unlink()
    jc.merge_partials()
    assert not report.exists()


def test_merge_partials_removes_stale_report_without_data(tmp_path, monkeypatch):
    report = tmp_path / "coverage-js.lcov"
    monkeypatch.setenv(jc.REPORT_ENV, str(report))
    report.write_text("SF:src/fabrikant/web/app.js\nDA:1,1\nend_of_record\n")
    partial = tmp_path / ".fabrikant" / "js-coverage"
    partial.mkdir(parents=True)
    (partial / "empty.json").write_text("{}")
    jc.merge_partials()
    assert not report.exists()
    assert not partial.exists()


def test_report_path_default_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv(jc.REPORT_ENV, raising=False)
    assert jc.report_path() == jc.REPO_ROOT / jc.DEFAULT_REPORT
    monkeypatch.setenv(jc.REPORT_ENV, str(tmp_path / "x.lcov"))
    assert jc.report_path() == tmp_path / "x.lcov"


def test_playwright_wrapper_instruments_pages_and_closes(monkeypatch):
    log: list[str] = []

    class Cdp:
        def send(self, method: str, params: Any = None) -> dict:
            log.append(method)
            return {"result": []} if method == "Profiler.takePreciseCoverage" else {}

        def detach(self) -> None:
            log.append("detach")

    class Page:
        context = SimpleNamespace(new_cdp_session=lambda page: Cdp())

    class Browser:
        def new_page(self, *args: Any, **kwargs: Any) -> Page:
            log.append("new_page")
            return Page()

        def close(self) -> str:
            log.append("close")
            return "closed"

        def __getattr__(self, name: str) -> Any:
            return name

    class BrowserType:
        def launch(self, *args: Any, **kwargs: Any) -> Browser:
            log.append("launch")
            return Browser()

        def __getattr__(self, name: str) -> Any:
            return name

    class InnerPlaywright:
        chromium = BrowserType()
        firefox = BrowserType()
        webkit = BrowserType()

        def __enter__(self) -> InnerPlaywright:
            return self

        def __exit__(self, *exc: Any) -> bool:
            log.append("exit")
            return False

        def __getattr__(self, name: str) -> Any:
            return name

    class Context:
        def start(self) -> InnerPlaywright:
            return InnerPlaywright()

        def __enter__(self) -> InnerPlaywright:
            return InnerPlaywright()

        def __exit__(self, *exc: Any) -> bool:
            log.append("ctx_exit")
            return False

    import playwright.sync_api as sync_api

    original = sync_api.sync_playwright
    sync_api.sync_playwright = Context  # factory returning context manager
    try:
        collector = jc.CoverageCollector()
        restore = jc.install(collector)
        try:
            with sync_api.sync_playwright() as p:
                browser = p.chromium.launch()
                browser.new_page()
                assert browser.close() == "closed"
                assert p.firefox.launch() is not None
                assert p.webkit.launch() is not None
                assert p.other == "other"
                assert browser.other == "other"
            context = jc._CoveredPlaywrightContext(Context(), collector)
            assert context.start() is not None
            with context as p:
                assert p is not None
        finally:
            restore()
    finally:
        sync_api.sync_playwright = original
    assert "Profiler.startPreciseCoverage" in log
    assert "Profiler.takePreciseCoverage" in log
    assert "close" in log
    # Context exit via _CoveredPlaywrightContext.__exit__ delegates too (the with above uses it).
    assert log.count("ctx_exit") >= 1


def test_conftest_session_hooks_write_and_merge_worker_files(tmp_path, monkeypatch):
    import conftest

    monkeypatch.setenv(jc.REPORT_ENV, str(tmp_path / "coverage-js.lcov"))
    partial = jc.partial_dir()
    calls: list[str] = []
    monkeypatch.setattr(jc, "install", lambda collector: lambda: calls.append("restore"))
    monkeypatch.setattr(jc, "write_partial", lambda collector, name: calls.append(f"write:{name}"))
    monkeypatch.setattr(jc, "merge_partials", lambda: calls.append("merge"))

    normal = SimpleNamespace(config=SimpleNamespace())
    partial.mkdir(parents=True, exist_ok=True)
    (partial / "old.json").write_text("{}")
    conftest.pytest_sessionstart(cast(Any, normal))
    assert not partial.exists()
    conftest.pytest_sessionfinish(cast(Any, normal), 0)
    assert calls == ["restore", "write:main", "merge"]

    calls.clear()
    worker_cfg = SimpleNamespace(workerinput={"workerid": "gw3"})
    conftest.pytest_sessionstart(cast(Any, SimpleNamespace(config=worker_cfg)))
    conftest.pytest_sessionfinish(cast(Any, SimpleNamespace(config=worker_cfg)), 0)
    assert calls == ["restore", "write:gw3"]  # workers do not merge


def test_conftest_session_hooks_tolerate_missing_playwright(monkeypatch):
    import conftest

    monkeypatch.setattr(jc, "install", lambda collector: (_ for _ in ()).throw(ImportError("no playwright")))
    monkeypatch.setattr(jc, "write_partial", lambda collector, name: None)
    monkeypatch.setattr(jc, "merge_partials", lambda: None)
    session = SimpleNamespace(config=SimpleNamespace())
    conftest.pytest_sessionstart(cast(Any, session))
    conftest.pytest_sessionfinish(cast(Any, session), 0)
    assert conftest._RESTORE_PLAYWRIGHT is None
