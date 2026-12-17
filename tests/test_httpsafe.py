"""fabrikant.httpsafe: urlopen only for http(s) (Bandit B310)."""

from __future__ import annotations

import urllib.request

import pytest

from fabrikant import httpsafe
from fabrikant.failures import ConfigError
from fabrikant.runmodel import FailureKind


@pytest.mark.parametrize("url", ["http://x/a", "https://x/a", "HTTPS://x/a"])
def test_http_schemes_are_opened(monkeypatch, url):
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: seen.append((req, timeout)) or "resp")
    req = urllib.request.Request(url)
    assert httpsafe.urlopen(req, timeout=5) == "resp"
    assert seen == [(req, 5)]


def test_plain_string_url_is_accepted(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: "resp")
    assert httpsafe.urlopen("https://x", timeout=1) == "resp"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x/a", "/relative/path"])
def test_other_schemes_are_config_errors(monkeypatch, url):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not open"))
    with pytest.raises(ConfigError, match="nicht erlaubt") as exc:
        httpsafe.urlopen(url, timeout=1)
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT


@pytest.mark.parametrize(
    ("lang", "not_allowed", "empty"),
    [("en", "not allowed", "(empty)"), ("de", "nicht erlaubt", "(leer)")],
)
def test_scheme_error_is_localized(monkeypatch, lang, not_allowed, empty):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not open"))
    with pytest.raises(ConfigError) as exc:
        httpsafe.urlopen("/relative/path", timeout=1)
    assert not_allowed in str(exc.value)
    assert empty in str(exc.value)
