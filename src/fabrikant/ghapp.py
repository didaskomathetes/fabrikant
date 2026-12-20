"""GitHub App authentication: app JWT and installation tokens (ADR 0010).

Shared by ``scripts/gh-token-refresh.py`` (writes the 1h tokens of the everyday identities into the token file) and
the GitHub adapter's signed push (ADR proposal 0078, ``SignedPush``), which mints a token for the project's
``push_identity`` on demand, scoped down to one repository and the permissions the push needs, and keeps it in memory
only.

An identity named ``<name>`` is configured like the builder and reviewer apps: ``<NAME>_APP_ID`` (client ID or
numeric app ID), ``<NAME>_APP_KEY_FILE`` (PEM private key) and ``<NAME>_INSTALLATION_ID``, from the environment or
``fabrikant.env``. Signing uses ``openssl`` (the standard library has no RSA).

This module only imports the standard library at module level, so the token-refresh script can use it without
loading the rest of fabrikant.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

GITHUB_API = "https://api.github.com"
JWT_LIFETIME_S = 540  # 9 min — GitHub accepts max. 10 min
JWT_SKEW_S = 60  # iat in the past (clock-skew tolerance)
SIGN_TIMEOUT_S = 30
APP_ID_SUFFIX = "_APP_ID"
APP_KEY_FILE_SUFFIX = "_APP_KEY_FILE"
INSTALLATION_ID_SUFFIX = "_INSTALLATION_ID"


def b64url(data: bytes) -> str:
    """Base64url without padding (JWT encoding)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_jwt(app_id: str, key_path: Path) -> str:
    """RS256 JWT for app authentication (GitHub accepts ONLY RS256), signed with ``openssl``."""
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    now = int(time.time())
    payload = b64url(json.dumps({"iat": now - JWT_SKEW_S, "exp": now + JWT_LIFETIME_S, "iss": app_id}).encode())
    signing_input = f"{header}.{payload}".encode()
    p = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        timeout=SIGN_TIMEOUT_S,
    )
    if p.returncode != 0:
        raise RuntimeError(f"openssl signing failed: {p.stderr.decode()[:200]}")
    return f"{header}.{payload}.{b64url(p.stdout)}"


@dataclass(frozen=True)
class AppIdentity:
    """A GitHub App installation configured under the key prefix ``<NAME>_``."""

    name: str
    app_id: str
    key_file: Path
    installation_id: str

    @staticmethod
    def config_keys(name: str) -> tuple[str, str, str]:
        """The three configuration keys of identity ``name`` (app ID, key file, installation ID)."""
        prefix = name.upper()
        return (f"{prefix}{APP_ID_SUFFIX}", f"{prefix}{APP_KEY_FILE_SUFFIX}", f"{prefix}{INSTALLATION_ID_SUFFIX}")

    @classmethod
    def from_env(cls, name: str, environ: Mapping[str, str] | None = None) -> AppIdentity:
        """Read identity ``name`` from ``environ`` (default ``os.environ``).

        Raises :class:`LookupError` naming the missing keys, or the key file if it does not exist."""
        environ = os.environ if environ is None else environ
        keys = cls.config_keys(name)
        values = [environ.get(k, "").strip() for k in keys]
        missing = [k for k, v in zip(keys, values, strict=True) if not v]
        if missing:
            raise LookupError(", ".join(missing))
        app_id, key_file, installation_id = values
        key_path = Path(key_file).expanduser()
        if not key_path.is_file():
            raise LookupError(f"{keys[1]}={key_path} (file not found)")
        return cls(name=name, app_id=app_id, key_file=key_path, installation_id=installation_id)


# (method, url, bearer token, payload) → JSON response
HttpCall = Callable[[str, str, str, "dict | None"], dict]


def token_request(repositories: list[str] | None = None, permissions: Mapping[str, str] | None = None) -> dict:
    """Body of the installation-token request: optionally narrowed to ``repositories`` (names without owner) and
    ``permissions`` (a subset of what the installation was granted)."""
    body: dict = {}
    if repositories:
        body["repositories"] = list(repositories)
    if permissions:
        body["permissions"] = dict(permissions)
    return body


def _http_error_message(error: urllib.error.HTTPError) -> str:
    """GitHub's own error message from an HTTP error body, else the HTTP status line."""
    try:
        raw = error.read().decode("utf-8", errors="replace")
        body = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        body = {}
    message = str(body.get("message") or "").strip() if isinstance(body, dict) else ""
    return message or str(error)


def mint_installation_token(
    identity: AppIdentity,
    http: HttpCall,
    *,
    repositories: list[str] | None = None,
    permissions: Mapping[str, str] | None = None,
) -> str:
    """A fresh installation token (valid 1h) for ``identity``; ``http`` performs the REST call with the app JWT.

    Raises :class:`RuntimeError` with GitHub's message (not only the HTTP status) on a refused request, or if
    the response carries no token."""
    jwt = make_jwt(identity.app_id, identity.key_file)
    url = f"{GITHUB_API}/app/installations/{identity.installation_id}/access_tokens"
    try:
        res = http("POST", url, jwt, token_request(repositories, permissions))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub App {identity.name}: {_http_error_message(e)}") from e
    token = str(res.get("token") or "")
    if not token:
        raise RuntimeError(f"GitHub App {identity.name}: no token in the installation-token response")
    return token
