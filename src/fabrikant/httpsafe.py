"""``urlopen`` for http(s) only: URLs from spec/config/env must not point to ``file:`` or similar.

Central place instead of scattered ``# nosec B310`` (Bandit/SAST): every HTTP call of the factory
goes through here, the scheme check happens exactly once.
"""

from __future__ import annotations

import urllib.parse
import urllib.request
from http.client import HTTPMessage, HTTPResponse
from typing import IO

from .failures import ConfigError
from .i18n import t

ALLOWED_SCHEMES = frozenset({"http", "https"})


def urlopen(req: urllib.request.Request | str, timeout: float) -> HTTPResponse:
    """Like ``urllib.request.urlopen``, but only for ``http``/``https``.

    Raises:
        ConfigError: other scheme (``file:``, ``ftp:``, no scheme) — configuration error, not a network flake.
    """
    _check_scheme(req)
    # Attribute lookup at runtime (not `from urllib.request import urlopen`): tests patch urllib.request.urlopen.
    return urllib.request.urlopen(req, timeout=timeout)  # nosec B310 # scheme checked above


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every redirect into an ``HTTPError`` instead of following it."""

    def redirect_request(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> None:
        """Follow nothing."""


def urlopen_no_redirect(req: urllib.request.Request, timeout: float) -> HTTPResponse:
    """Like :func:`urlopen`, but a redirect is an ``HTTPError``: urllib would send the ``Authorization`` header on to
    the redirect target, another host included."""
    _check_scheme(req)
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def _check_scheme(req: urllib.request.Request | str) -> None:
    """Raise ``ConfigError`` unless the URL is http(s)."""
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ConfigError(
            t(
                "httpsafe.url_scheme_not_allowed_http",
                v1=scheme or t("httpsafe.url_scheme_empty"),
                url=url,
            )
        )
