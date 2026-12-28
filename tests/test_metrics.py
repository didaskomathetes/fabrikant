"""KPI metrics (src/fabrikant/metrics.py): Prometheus text format + label escaping.

Review PR 141: label values with backslash, quote or
newline could produce invalid samples. These tests pin the
escaping (exposition format rules) and the basic render semantics.
"""

import math
import threading
from collections.abc import Callable

import pytest

from fabrikant import metrics
from fabrikant.metrics import Counter, Histogram, _escape_label_value


@pytest.fixture
def clean_registry():
    """Isolates the global counter registry (snapshot + restore)."""
    saved = list(metrics._counters)
    saved_h = list(metrics._histograms)
    saved_g = list(metrics._gauges)
    metrics._counters.clear()
    metrics._histograms.clear()
    metrics._gauges.clear()
    yield metrics
    metrics._counters[:] = saved
    metrics._histograms[:] = saved_h
    metrics._gauges[:] = saved_g


def test_escape_label_value_backslash_quote_newline():
    # Order: backslash first, then quote, then newline.
    assert _escape_label_value("a\\b") == "a\\\\b"
    assert _escape_label_value('a"b') == 'a\\"b'
    assert _escape_label_value("a\nb") == "a\\nb"
    # Combination: a backslash before a quote is correctly doubled.
    assert _escape_label_value('a\\"b') == 'a\\\\\\"b'
    assert _escape_label_value("") == ""
    assert _escape_label_value("plain") == "plain"


def test_render_escapes_label_values():
    c = Counter("m_total", "help", ["tier", "reason"])
    c.inc(tier="t\\1", reason='r"2')
    c.inc(tier="t3", reason="r\n4")
    out = c.render()
    # Unescaped special characters must no longer appear in the sample.
    assert 'tier="t\\\\1"' in out
    assert 'reason="r\\"2"' in out
    assert 'reason="r\\n4"' in out
    # Every sample is its own line (no raw newline in the value).
    sample_lines = [ln for ln in out.splitlines() if ln.startswith("m_total{")]
    assert len(sample_lines) == 2
    for ln in sample_lines:
        assert "\n" not in ln


def test_render_plain_values_unchanged():
    c = Counter("m_total", "help", ["tier"])
    c.inc(tier="fast")
    out = c.render()
    assert 'm_total{tier="fast"} 1.0' in out
    assert "# TYPE m_total counter" in out


def test_inc_rejects_negative_amount():
    """Prometheus counters are monotonic: negative values are rejected."""
    c = Counter("m_total", "help", ["tier"])
    c.inc(tier="fast")
    with pytest.raises(ValueError):
        c.inc(-1, tier="fast")
    # The rejection does not change the value.
    assert c.value(tier="fast") == 1.0


def test_inc_rejects_nan_and_inf():
    """NaN/inf would export invalid samples — they are rejected."""
    c = Counter("m_total", "help", ["tier"])
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            c.inc(bad, tier="fast")
    assert c.value(tier="fast") == 0.0


def test_multiple_label_combinations():
    """Every label combination is its own time series."""
    c = Counter("m_total", "help", ["tier", "reason"])
    c.inc(tier="fast", reason="timeout")
    c.inc(tier="fast", reason="timeout")
    c.inc(tier="slow", reason="crash")
    assert c.value(tier="fast", reason="timeout") == 2.0
    assert c.value(tier="slow", reason="crash") == 1.0
    # An unused combination stays 0.0.
    assert c.value(tier="fast", reason="crash") == 0.0


def test_missing_labels_treated_as_empty():
    """Missing labels become empty strings (stable keys)."""
    c = Counter("m_total", "help", ["tier", "reason"])
    c.inc(tier="fast")  # `reason` missing → ""
    assert c.value(tier="fast", reason="") == 1.0
    assert c.value(tier="fast") == 1.0


def test_concurrent_inc():
    """Parallel inc()s must not lose increments (lock per counter)."""
    c = Counter("m_total", "help", ["tier"])
    per_thread, threads_n = 1000, 8

    def worker():
        for _ in range(per_thread):
            c.inc(tier="fast")

    threads = [threading.Thread(target=worker) for _ in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert c.value(tier="fast") == per_thread * threads_n


def test_register_returns_counter_and_renders(clean_registry):
    c = Counter("m_total", "help", ["tier"])
    assert clean_registry.register(c) is c
    c.inc(tier="fast")
    out = clean_registry.render()
    assert 'm_total{tier="fast"} 1.0' in out
    assert "# TYPE m_total counter" in out


def test_render_empty_registry(clean_registry):
    """With no counters, render() yields only the separating newline."""
    assert clean_registry.render() == "\n"


def test_register_duplicate_name_rejected(clean_registry):
    """Registering the same name twice would create duplicate samples — rejected."""
    c = Counter("m_total", "help", ["tier"])
    clean_registry.register(c)
    with pytest.raises(ValueError):
        clean_registry.register(Counter("m_total", "help", ["tier"]))
    # The first counter remains the only one in the export.
    c.inc(tier="fast")
    out = clean_registry.render()
    assert out.count('m_total{tier="fast"} 1.0') == 1


def test_counter_rejects_invalid_names():
    """Invalid metric names would make the text export invalid — rejected."""
    for bad in ("", "123abc", "abc-def", "abc def", "abc.def", "äbc"):
        with pytest.raises(ValueError):
            Counter(bad, "help", ["tier"])


def test_counter_accepts_valid_names():
    """Valid Prometheus names (incl. ':' and '_') are accepted."""
    for good in ("m_total", "fabrikant_reaped_runs_total", "job:metric:name", "_leading", "A1_b2"):
        Counter(good, "help", ["tier"])  # must not raise


def test_counter_rejects_help_with_newline():
    """HELP with a newline breaks the exposition format — rejected."""
    with pytest.raises(ValueError):
        Counter("m_total", "line1\nline2", ["tier"])
    # Single-line HELP is allowed.
    Counter("m_total", "line1 line2", ["tier"])


def test_counter_rejects_name_with_trailing_newline():
    """`$` matches before a trailing newline — this edge case must be rejected."""
    with pytest.raises(ValueError):
        Counter("valid\n", "help", ["tier"])
    with pytest.raises(ValueError):
        Counter("valid\n\n", "help", ["tier"])


def test_counter_rejects_invalid_label_names():
    """Invalid label names produce invalid samples — rejected."""
    for bad in ("", "1abc", "a-b", "a b", "a.b", "a:b", "äbc"):
        with pytest.raises(ValueError):
            Counter("m_total", "help", [bad])


def test_counter_rejects_duplicate_labels():
    """Duplicate label names produce ambiguous samples — rejected."""
    with pytest.raises(ValueError):
        Counter("m_total", "help", ["tier", "tier"])
    # The same names in a different order are duplicates too.
    with pytest.raises(ValueError):
        Counter("m_total", "help", ["tier", "reason", "tier"])


def test_render_escapes_help_backslash():
    """HELP backslash is escaped per the exposition format (\\ → \\\\)."""
    c = Counter("m_total", "help with \\ backslash", ["tier"])
    out = c.render()
    assert "# HELP m_total help with \\\\ backslash" in out
    # No raw backslash in the HELP.
    assert "# HELP m_total help with \\ backslash" not in out


# ---------------------------------------------------------------- Histogram
def test_histogram_render_buckets_sum_count():
    h = Histogram("h_seconds", "help with \\ backslash", ["step"], buckets=(1.0, 5.0))
    h.observe(0.5, step="a")
    h.observe(3, step="a")
    h.observe(99, step="a")
    out = h.render()
    assert "# HELP h_seconds help with \\\\ backslash" in out
    assert "# TYPE h_seconds histogram" in out
    assert 'h_seconds_bucket{step="a",le="1.0"} 1' in out
    assert 'h_seconds_bucket{step="a",le="5.0"} 2' in out
    assert 'h_seconds_bucket{step="a",le="+Inf"} 3' in out
    assert 'h_seconds_sum{step="a"} 102.5' in out
    assert 'h_seconds_count{step="a"} 3' in out
    # Label combinations are separate time series.
    h.observe(0.25, step="b")
    assert 'h_seconds_count{step="b"} 1' in h.render()


def test_histogram_without_labels():
    h = Histogram("h_seconds", "help", [], buckets=(1.0,))
    h.observe(2.0)
    out = h.render()
    assert 'h_seconds_bucket{le="1.0"} 0' in out
    assert 'h_seconds_bucket{le="+Inf"} 1' in out
    assert "h_seconds_sum{} 2.0" in out
    assert "h_seconds_count{} 1" in out


def test_histogram_rejects_bad_buckets():
    for bad in ((), (0.0,), (-1.0,), (5.0, 1.0), (1.0, 1.0), (math.inf,), (math.nan,)):
        with pytest.raises(ValueError):
            Histogram("h_seconds", "help", [], buckets=bad)


def test_histogram_rejects_bad_values():
    h = Histogram("h_seconds", "help", ["step"], buckets=(1.0,))
    for bad in (-1.0, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            h.observe(bad, step="a")
    assert "h_seconds_count" not in h.render()  # a rejected value leaves no series behind


def test_histogram_validates_like_counter():
    with pytest.raises(ValueError):
        Histogram("1bad", "help", [])
    with pytest.raises(ValueError):
        Histogram("h_seconds", "help\nnewline", [])
    with pytest.raises(ValueError):
        Histogram("h_seconds", "help", ["a", "a"])


def test_histogram_merge_sums_buckets_sum_and_count_per_label():
    a = Histogram("h_seconds", "help", ["step"], buckets=(1.0, 5.0))
    b = Histogram("h_seconds", "help", ["step"], buckets=(1.0, 5.0))
    a.observe(0.5, step="x")
    b.observe(3, step="x")
    b.observe(99, step="y")
    a.merge(b)
    out = a.render()
    assert 'h_seconds_bucket{step="x",le="1.0"} 1' in out
    assert 'h_seconds_bucket{step="x",le="5.0"} 2' in out
    assert 'h_seconds_sum{step="x"} 3.5' in out
    assert 'h_seconds_count{step="x"} 2' in out
    assert 'h_seconds_bucket{step="y",le="5.0"} 0' in out
    assert 'h_seconds_count{step="y"} 1' in out
    # The source is untouched and later observations on it do not leak into the target.
    b.observe(0.1, step="x")
    assert 'h_seconds_count{step="x"} 2' in a.render()
    assert 'h_seconds_count{step="x"} 2' in b.render()


def test_histogram_merge_into_itself_doubles():
    h = Histogram("h_seconds", "help", [], buckets=(1.0,))
    h.observe(0.5)
    h.merge(h)
    assert "h_seconds_count{} 2" in h.render()
    assert "h_seconds_sum{} 1.0" in h.render()


@pytest.mark.parametrize(
    "other",
    [
        Histogram("other_seconds", "help", ["step"], buckets=(1.0,)),
        Histogram("h_seconds", "other help", ["step"], buckets=(1.0,)),
        Histogram("h_seconds", "help", ["phase"], buckets=(1.0,)),
        Histogram("h_seconds", "help", ["step"], buckets=(2.0,)),
    ],
)
def test_histogram_merge_rejects_a_different_family(other):
    h = Histogram("h_seconds", "help", ["step"], buckets=(1.0,))
    other.observe(0.5)
    with pytest.raises(ValueError, match="h_seconds"):
        h.merge(other)
    assert "h_seconds_count" not in h.render()


def test_register_histogram_renders_and_rejects_duplicates(clean_registry):
    h = Histogram("h_seconds", "help", ["step"], buckets=(1.0,))
    assert clean_registry.register_histogram(h) is h
    h.observe(0.5, step="a")
    out = clean_registry.render()
    assert 'h_seconds_count{step="a"} 1' in out
    with pytest.raises(ValueError):
        clean_registry.register_histogram(Histogram("h_seconds", "help", []))
    # A counter with the same name is also a duplicate — in both directions.
    with pytest.raises(ValueError):
        clean_registry.register(Counter("h_seconds", "help", []))
    clean_registry.register(Counter("dup_total", "help", []))
    with pytest.raises(ValueError):
        clean_registry.register_histogram(Histogram("dup_total", "help", []))


def test_agent_metric_helpers():
    kw = {"backend": "metrics-test-backend", "model": "metrics-test-model"}
    before = metrics.AGENT_TOOL_CALLS_TOTAL.value(tool="ä-test-tool", **kw)
    metrics.record_agent_tool_call(kw["backend"], kw["model"], "ä-test-tool")
    metrics.record_agent_tool_call(kw["backend"], kw["model"], "")  # empty → "tool"
    assert metrics.AGENT_TOOL_CALLS_TOTAL.value(tool="ä-test-tool", **kw) == before + 1
    assert metrics.AGENT_TOOL_CALLS_TOTAL.value(tool="tool", **kw) >= 1

    def count() -> int:
        return metrics.AGENT_TIME_TO_FIRST_TOKEN_SECONDS.render().count("metrics-test-model")

    rendered_before = metrics.AGENT_TIME_TO_FIRST_TOKEN_SECONDS.render()
    metrics.observe_agent_time_to_first_token(kw["backend"], kw["model"], 1.5)
    assert count() > rendered_before.count("metrics-test-model")
    after_valid = metrics.AGENT_TIME_TO_FIRST_TOKEN_SECONDS.render()
    for bad in (-1.0, math.nan, math.inf):
        metrics.observe_agent_time_to_first_token(kw["backend"], kw["model"], bad)  # is discarded, never raised
    assert metrics.AGENT_TIME_TO_FIRST_TOKEN_SECONDS.render() == after_valid


def test_tool_name_extraction():
    from fabrikant.steps.agent import _tool_name

    assert _tool_name("bash") == "bash"
    assert _tool_name("") == "tool"
    assert _tool_name({"tool": "read"}) == "read"
    assert _tool_name({"name": "edit"}) == "edit"
    assert _tool_name({"call": {"name": "grep"}, "tool": "x"}) == "grep"
    assert _tool_name({"call": {"tool": "ls"}}) == "ls"
    assert _tool_name({"call": "not-a-dict"}) == "tool"
    assert _tool_name({"other": 1}) == "tool"
    assert _tool_name(None) == "tool"
    assert _tool_name(42) == "tool"


def test_histogram_render_is_isolated_from_concurrent_observe():
    """An observation landing right after the render took its snapshot must not skew the rendered buckets."""
    h = Histogram("race_seconds", "help", [], buckets=(1.0,))
    h.observe(0.5)

    class _HookLock:
        def __init__(self):
            self._lock = threading.Lock()
            self.after: Callable[[], None] | None = None

        def __enter__(self):
            self._lock.acquire()

        def __exit__(self, *exc):
            self._lock.release()
            hook, self.after = self.after, None
            if hook:
                hook()

    lock = _HookLock()
    lock.after = lambda: h.observe(0.5)
    h._lock = lock  # type: ignore[assignment]
    text = h.render()
    assert 'race_seconds_bucket{le="1.0"} 1' in text
    assert 'race_seconds_bucket{le="+Inf"} 1' in text
    assert "race_seconds_count{} 1" in text
