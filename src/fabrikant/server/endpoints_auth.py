"""Auth/session/OIDC endpoints for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class): the handler composes this mixin, so ``ROUTES`` references
``_H._login`` etc. keep resolving unchanged. The auth gate semantics in
``_gate`` are unchanged."""

from __future__ import annotations

import hmac
import os

from .. import alerts, auth, config, egress, oidc, sandbox, webhook
from ..execution.registry import configured_runtime
from ..i18n import t
from ..i18n import t as _t
from .handler_base import HandlerBase

#: Routes with their own HMAC auth that stay reachable via the tunnel host.
INTAKE_PATH_PREFIXES = (webhook.WEBHOOK_PATH_PREFIX, alerts.ALERT_PATH_PREFIX)


class AuthEndpointsMixin(HandlerBase):
    """Login/session/OIDC/liveness endpoints plus the auth gate helpers."""

    def _auth_ok(self) -> bool:
        """Optional bearer token (FABRIKANT_TOKEN). If empty → origin check only."""
        token = os.environ.get("FABRIKANT_TOKEN", "").strip()
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        return hmac.compare_digest(auth, f"Bearer {token}")

    @property
    def _actor(self) -> str | None:
        """Audit name of the caller (``started_by``/``approved_by``); None without auth."""
        return self._who.name if self._who else None

    @property
    def _audit_actor(self) -> str:
        """Trigger for audit logs: ``user:<name>``, without auth ``api:<ip>``."""
        return f"user:{self._actor}" if self._actor else f"api:{self.client_address[0]}"

    def _gate(self, method: str, path: str) -> bool:
        """Check auth + role (ADR 0030) and set ``self._who``.

        Sends 401/403 itself on rejection and then returns False.
        Mode ``none``: GET open, POST as before origin + optional token."""
        self._who = auth.token_principal(self.headers.get("Authorization", ""))
        self._via_token = self._who is not None
        if path.startswith(INTAKE_PATH_PREFIXES):
            # Webhooks/Alerts use their own raw-body HMAC authentication (ADR 0027/0030),
            # not browser/session authentication.
            return True
        writes = method not in ("GET", "HEAD")
        if auth.mode() == auth.MODE_NONE:
            if writes and not (self._origin_ok() and self._auth_ok()):
                self._json({"error": t("api.access_denied_origin_token")}, 403)
                return False
            return True
        # Token callers (CLI/automation) are not a browser: no origin/CSRF requirement.
        if writes and self._who is None and not self._origin_ok():
            self._json({"error": t("api.access_denied_origin")}, 403)
            return False
        self._who = self._who or self._session()
        required = auth.required_role(method, path)
        if required is None:
            return True
        if self._who is None:
            self._json({"error": t("api.login_required")}, 401)
        elif not self._who.allows(required):
            self._json({"error": t("api.role_required", role=required)}, 403)
        elif writes and not auth.csrf_ok(self._who, self.headers.get(auth.CSRF_HEADER, "")):
            self._json({"error": t("api.csrf_invalid")}, 403)
        else:
            return True
        return False

    def _session(self) -> auth.Principal | None:
        return auth.session_principal(auth.cookie_value(self.headers.get("Cookie", "")))

    def _session_payload(self) -> dict:
        who = self._session() if auth.mode() != auth.MODE_NONE else None
        return {
            "mode": auth.mode(),
            "user": who.name if who else None,
            "role": who.role if who else None,
            "csrf": who.csrf if who else None,
        }

    def _login(self):
        """POST /api/login {user, password} → Session-Cookie + CSRF-Token."""
        payload = self._read_json()
        if payload is None:
            return
        if auth.mode() != auth.MODE_LOCAL:
            self._json({"error": _t("server.login_only_in_fabrikant_auth")}, 400)
            return
        result = auth.login(str(payload.get("user", "")), str(payload.get("password", "")))
        if result is None:
            self._json({"error": t("api.bad_credentials")}, 401)
            return
        sid, who = result
        self._json(
            {"user": who.name, "role": who.role, "csrf": who.csrf},
            headers={"Set-Cookie": auth.set_cookie_header(sid)},
        )

    def _redirect(self, location: str, cookies: tuple[str, ...] = ()):
        """302 to ``location``; ``cookies`` are ``Set-Cookie`` values (one header each)."""
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _oidc_login(self):
        """GET /api/login/oidc → 302 to the IdP (Authorization Code + PKCE, ADR 0046)."""
        try:
            start = oidc.begin_login(oidc.OidcConfig.from_env())
            self._redirect(start.url, (start.state_cookie(),))
        except oidc.OidcError as e:
            self._json({"error": str(e)}, 502)

    def _oidc_callback(self):
        """GET /api/oidc/callback?code&state → session cookie + 302 to the UI."""
        params = self._query_params()
        if params.get("error"):
            self._json(
                {
                    "error": t(
                        "api.idp_error", error=params["error"], description=params.get("error_description", "")
                    ).strip()
                },
                401,
            )
            return
        try:
            cfg = oidc.OidcConfig.from_env()
            browser_state = auth.cookie_value(self.headers.get("Cookie", ""), oidc.STATE_COOKIE)
            login = oidc.complete_login(cfg, params.get("code", ""), params.get("state", ""), browser_state)
        except oidc.NoRoleError as e:
            self._json({"error": str(e)}, 403)
            return
        except oidc.OidcError as e:
            self._json({"error": str(e)}, 401)
            return
        sid, _ = auth.create_session(login.name, login.role, subject=login.subject)
        self._redirect("/", (auth.set_cookie_header(sid), oidc.clear_state_cookie()))

    def _logout(self):
        auth.logout(auth.cookie_value(self.headers.get("Cookie", "")))
        self._json({"ok": True}, headers={"Set-Cookie": auth.set_cookie_header("", clear=True)})

    def _get_session(self) -> None:
        """GET /api/session"""
        self._json(self._session_payload())

    def _get_oidc_login(self) -> None:
        """GET oidc.LOGIN_PATH; outside OIDC mode the path is an unknown static file."""
        if auth.mode() == auth.MODE_OIDC:
            self._oidc_login()
        else:
            self._static(oidc.LOGIN_PATH.lstrip("/"))

    def _get_oidc_callback(self) -> None:
        """GET oidc.CALLBACK_PATH; outside OIDC mode the path is an unknown static file."""
        if auth.mode() == auth.MODE_OIDC:
            self._oidc_callback()
        else:
            self._static(oidc.CALLBACK_PATH.lstrip("/"))

    def _get_openapi(self) -> None:
        """GET /api/openapi.json — OpenAPI 3.1 document generated from ``ROUTES``."""
        from ..openapi import document

        self._json(document())

    def _get_api_docs(self) -> None:
        """GET /api/docs — self-hosted interactive API explorer over ``/api/openapi.json``."""
        self._static("api-docs.html")

    def _get_health(self) -> None:
        """GET /api/health — liveness plus local egress-proxy state (``degraded`` while a sandboxed local proxy is down)."""
        if sandbox.sandbox_enabled() and configured_runtime() in egress.LOCAL_RUNTIMES:
            egress_health = egress.health()
        else:  # Kubernetes manages its proxy in the step chart; without the sandbox no local proxy is used.
            egress_health = {"ok": True, "degraded": False, "proxies": {}}
        degraded = not egress_health["ok"]
        self._json(
            {
                "ok": True,
                "time": config.utcnow().isoformat(),
                "status": "degraded" if degraded else "ok",
                "degraded": degraded,
                "egress": egress_health["proxies"],
            }
        )
