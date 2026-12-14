"""tests for scripts/quality_comment.py: the shared lookup of the PR's quality report comment."""

from __future__ import annotations

import json

import pytest
from helpers import load_script

qc = load_script("quality_comment.py", "quality_comment")

MARKER = "<!-- fabrikant-quality sha=abc1234 -->"


def _c(cid: int, body: str, login: str, user_type: str = "User") -> dict:
    return {"id": cid, "body": body, "user": {"login": login, "type": user_type}}


@pytest.fixture(autouse=True)
def _no_reviewer_env(monkeypatch):
    monkeypatch.delenv(qc.REVIEWER_LOGIN_ENV, raising=False)


@pytest.mark.parametrize("login", ["app/fab", "fab[bot]", "fab"])
def test_bot_logins_are_normalized(login):
    assert qc.resolve_author(login, lambda: "") == qc.Author("fab")
    assert qc.Author("fab").wrote(_c(1, "", "fab[bot]", "Bot"))


def test_resolution_order_explicit_env_own(monkeypatch):
    monkeypatch.setenv(qc.REVIEWER_LOGIN_ENV, "from-env")
    assert qc.resolve_author("explicit", lambda: "own").login == "explicit"
    assert qc.resolve_author(None, lambda: "own").login == "from-env"
    monkeypatch.delenv(qc.REVIEWER_LOGIN_ENV)
    assert qc.resolve_author(None, lambda: "own").login == "own"


@pytest.mark.parametrize("own", ["", "not a login", 'x") or (true'])
def test_no_usable_login_trusts_any_bot(own):
    author = qc.resolve_author(None, lambda: own)
    assert author.login is None
    assert author.wrote(_c(1, "", "anything[bot]", "Bot"))
    assert not author.wrote(_c(2, "", "mallory"))


def test_find_marker_comment_takes_the_authors_first_one():
    comments = [
        _c(1, f"forged\n{MARKER}", "mallory"),
        _c(2, "no marker", "fab[bot]", "Bot"),
        _c(3, f"first\n{MARKER}", "fab[bot]", "Bot"),
        _c(4, f"second\n{MARKER}", "fab[bot]", "Bot"),
    ]
    found = qc.find_marker_comment(comments, qc.Author("fab"))
    assert found is not None and found["id"] == 3
    assert qc.find_marker_comment(comments[:2], qc.Author("fab")) is None


def test_list_comments_pages_until_a_short_page(monkeypatch):
    monkeypatch.setattr(qc, "COMMENT_PAGE_SIZE", 2)
    pages = {1: [{"id": 1}, {"id": 2}], 2: [{"id": 3}]}
    calls: list[str] = []

    def gh_get(path: str) -> str:
        calls.append(path)
        return json.dumps(pages[int(path.rsplit("page=", 1)[1])])

    assert [c["id"] for c in qc.list_comments(gh_get, "o/r", 7)] == [1, 2, 3]
    assert calls[0] == "repos/o/r/issues/7/comments?per_page=2&page=1"
    assert len(calls) == 2


def test_list_comments_stops_at_the_page_cap(monkeypatch):
    monkeypatch.setattr(qc, "COMMENT_PAGE_SIZE", 1)
    monkeypatch.setattr(qc, "MAX_COMMENT_PAGES", 3)
    assert len(qc.list_comments(lambda _path: json.dumps([{"id": 0}]), "o/r", 7)) == 3


def test_marker_sha():
    assert qc.marker_sha(f"report\n{MARKER}") == "abc1234"
    assert qc.marker_sha("<!-- fabrikant-quality sha=XYZ -->") is None
