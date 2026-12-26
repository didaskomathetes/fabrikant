"""Connection endpoints for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class): the handler composes this mixin, so ``ROUTES`` references keep
resolving unchanged."""

from __future__ import annotations

from .. import connections, secrets
from ..connection_check import check_connection
from ..i18n import t
from .handler_base import HandlerBase


class ConnectionEndpointsMixin(HandlerBase):
    """Connection settings endpoints (list/read/write/test/delete)."""

    def _get_connections(self) -> None:
        """GET /api/connections"""
        self._json(self._connections_payload())

    def _delete_connection(self, name: str) -> None:
        """DELETE /api/connections/<name>"""
        if connections.delete_connection(name):
            self._json({"ok": True})
        else:
            self._json({"error": t("api.unknown_connection")}, 404)

    def _post_connection_test(self, name: str) -> None:
        """POST /api/connections/<name>/test?kind=: try the stored connection; the outcome (`ok`, `detail`,
        `elapsed_ms`, `verified`) is the answer, a failing connection is not an HTTP error. ``kind`` picks
        between an agent and an LLM connection of the same name (env and UI connections may share one)."""
        kind = self._query_params().get("kind", "")
        try:
            wanted = connections.ConnectionKind(kind) if kind else None
        except ValueError:
            self._json({"error": t("api.connection_not_found")}, 404)
            return
        conn = next((c for c in connections.list_connections(wanted) if c.name == name), None)
        if conn is None:
            self._json({"error": t("api.connection_not_found")}, 404)
            return
        self._json(check_connection(conn).as_dict())

    def _connection_put(self, name: str) -> None:
        """PUT /api/connections/<name>: create/change. A missing ``secret`` keeps the stored one,
        ``clear_secret: true`` deletes it. A missing ``models`` keeps the stored model list (a
        client that does not send models must not wipe them). A missing ``auth_mode`` keeps the
        stored one; without one the secret of a ``claude_code`` connection is stored but not used, and a warning
        is logged. An empty ``auth_mode`` with a secret is refused. Changing the driver cannot keep a stored secret — enter a new
        secret or clear the old one."""
        payload = self._read_json()
        if payload is None:
            return
        keep_secret = payload.get("secret") in (None, "") and not payload.get("clear_secret")
        keep_models = "models" not in payload
        keep_auth_mode = "auth_mode" not in payload
        try:
            conn = connections.Connection.from_payload(name, str(payload.get("kind", "")), payload)
            saved = connections.save_connection(
                conn, keep_secret=keep_secret, keep_models=keep_models, keep_auth_mode=keep_auth_mode
            )
        except connections.InvalidConnection as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "connection": saved.public()})

    @staticmethod
    def _connections_payload() -> dict:
        """Connection list (never emit secrets) + selectable drivers per kind for the UI."""
        from .. import llm_cli
        from ..backends.registry import known_backends

        return {
            # Decrypted (only this way `secret_unreadable` is detectable); public() emits no secret.
            "connections": [c.public() for c in connections.list_connections()],
            "min_masked_secret_len": secrets.MIN_SECRET_LEN,
            "drivers": {
                connections.ConnectionKind.AGENT.value: known_backends(),
                connections.ConnectionKind.LLM.value: [connections.DRIVER_HTTP, *llm_cli.CLIS],
            },
        }
