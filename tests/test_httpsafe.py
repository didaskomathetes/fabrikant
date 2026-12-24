"""fabrikant.httpsafe: urlopen only for http(s) (Bandit B310)."""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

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


class _RedirectHandler(BaseHTTPRequestHandler):
    """Answers every request with a redirect to `/target`."""

    hits: list[str] = []

    def do_GET(self):  # noqa: N802
        self.hits.append(self.path)
        self.send_response(302)
        self.send_header("Location", "/target")
        self.end_headers()

    def log_message(self, format, *args):
        """Quiet."""


@pytest.fixture
def local_server(monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    _RedirectHandler.hits = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_redirects_are_not_followed(local_server):
    with pytest.raises(urllib.error.HTTPError) as e:
        httpsafe.urlopen_no_redirect(urllib.request.Request(f"{local_server}/redirect"), timeout=5)
    e.value.close()
    assert e.value.code == 302 and _RedirectHandler.hits == ["/redirect"]
