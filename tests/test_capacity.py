"""Machine-size helpers for sandbox resource validation (#414)."""

from __future__ import annotations

from fabrikant import capacity


def test_host_capacity_reports_os_cpu_count(monkeypatch):
    monkeypatch.setattr(capacity.os, "cpu_count", lambda: 8)
    assert capacity.host_capacity().cpus == 8
