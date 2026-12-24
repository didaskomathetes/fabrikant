"""CLI rendering tests for ``fabrikant requests show`` of a spec-change request."""

from __future__ import annotations

from fabrikant import cli


def test_print_request_renders_spec_diff_and_refusal_notice(capsys):
    detail = {
        "id": "dr_1",
        "kind": "spec_change",
        "project": "p",
        "status": "approved",
        "summary": "change spec",
        "stale_reason": "file changed",
        "review": {
            "message": "please review",
            "files": [
                {"path": "a.yaml", "protected": True, "additions": 2, "deletions": 1, "patch": "+new\n-old"},
                {"path": "b.yaml", "protected": False, "additions": 1, "deletions": 0, "patch": "+b"},
            ],
            "spec": {"path": "p.fabrikant.yaml", "source": "git"},
            "diff": ["--- a", "+++ b", "+line"],
        },
        "response_refused": "decided on the host",
    }

    cli._print_request(detail)

    out = capsys.readouterr().out
    assert "id: dr_1" in out and "kind: spec_change" in out
    assert "summary" not in out and "change spec" in out
    assert "file changed" in out
    assert "please review" in out
    assert "=== a.yaml" in out and "=== b.yaml" in out
    assert "decided on the host" in out
    assert "=== p.fabrikant.yaml (git)" in out
    assert "+++ b" in out and "+line" in out
