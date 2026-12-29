"""Signed intake, decision-request and memory endpoints for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class): the handler composes this mixin, so ``ROUTES`` references keep
resolving unchanged."""

from __future__ import annotations

from collections.abc import Callable

from .. import alerts, auth, config, inbox, webhook
from ..chat import start_decision_recovery, wake_waiting_run
from ..decisions import api as decision_api
from ..decisions import kinds as decision_kinds
from ..decisions import service as decision_service
from ..decisions.model import Actor, DecisionError
from ..i18n import t
from ..memory import api as memory_api
from ..specs import load_projects
from .handler_base import HandlerBase


class DecisionEndpointsMixin(HandlerBase):
    """Signed intake (webhook/alert), decision requests, project memory and the approvals inbox."""

    def _read_intake(self, path: str, prefix: str) -> tuple[str, str, bytes]:
        """Shared intake head for webhook/alert: split `<prefix><project>/<loop>`
        and read the raw body. Invalid path → 401 (no oracle, like missing auth)."""
        parts = path[len(prefix) :].split("/")
        length = webhook.parse_content_length(self.headers.get("Content-Length"))
        body = self.rfile.read(length) if length else b""
        if len(parts) != 2 or not all(parts):
            raise webhook.WebhookError(401, t("api.invalid_signature"))
        return parts[0], parts[1], body

    def _webhook(self, path: str):
        """POST /api/webhook/<project>/<loop>: verify HMAC, map payload, start run."""
        try:
            name, lname, body = self._read_intake(path, webhook.WEBHOOK_PATH_PREFIX)
            found = webhook.find_trigger(load_projects().get(name), lname)
            trig = webhook.authenticate(
                found,
                body,
                webhook.header_value(self.headers, webhook.SIGNATURE_HEADER),
                timestamp=webhook.header_value(self.headers, webhook.TIMESTAMP_HEADER),
                nonce=webhook.header_value(self.headers, webhook.NONCE_HEADER),
            )
            vars_ = webhook.map_payload(body, trig.get("map") or {})
        except (webhook.WebhookError, ValueError) as e:
            code = e.status if isinstance(e, webhook.WebhookError) else 400
            self._json({"error": str(e)}, code)
            return
        if config.triggers_paused():
            self._json({"error": t("pause.triggers_paused")}, 409)
            return
        self._json(
            *self._start_run(name, lname, "webhook", vars_ or None, "on_webhook", actor="webhook", operator_note="")
        )

    def _alert(self, path: str):
        """POST /api/alert/<project>/<loop>: verify HMAC, normalize alert, start triage run."""
        try:
            name, lname, body = self._read_intake(path, alerts.ALERT_PATH_PREFIX)
            found = alerts.find_trigger(load_projects().get(name), lname)
            trig = alerts.authenticate(
                found,
                body,
                webhook.header_value(self.headers, webhook.SIGNATURE_HEADER),
                self.headers.get(alerts.SENTRY_SIGNATURE_HEADER, ""),
            )
            alert = alerts.parse_alert(trig["source"], body)
        except webhook.WebhookError as e:
            self._json({"error": str(e)}, e.status)
            return
        if alert is None:
            self._json({"ignored": True, "reason": t("api.not_an_incident")}, 200)
            return
        if config.triggers_paused():
            self._json({"error": t("pause.triggers_paused")}, 409)
            return
        self._json(
            *self._start_run(
                name, lname, "alert", alert.to_vars(), alerts.TRIGGER_TYPE, actor="alert", operator_note=""
            )
        )

    # ---- decision requests (ADR proposal 0078, decision 12) ----

    @property
    def _decision_actor(self) -> Actor:
        """Who calls (ADR proposal 0078, decision 5; the gate already checked role and CSRF):

        - ``FABRIKANT_TOKEN`` → a machine actor: creates, reads and withdraws its own requests, never responds. A
          shared token proves no human presence (an agent or script that can read it would approve its own push).
        - a session user (login) → a person with their role (ADR 0030).
        - mode ``none`` without a token → the local operator, as for the run-gate endpoints. This is a local
          single-user convenience, not a boundary against an agent with shell access on the same host (#341).

        Runs, MCP and the chat copilot act in-process as agent actors and never reach this."""
        if self._via_token:
            return Actor.machine(f"api:{auth.TOKEN_USER}")
        if self._who is not None:
            return Actor.human(self._who.name, self._who.role)
        return Actor.human(f"api:{self.client_address[0]}", auth.OPERATOR)

    def _decision_response(self, produce: Callable[[], dict]) -> None:
        try:
            self._json(produce())
        except DecisionError as e:
            self._json({"error": str(e)}, e.status)
        except ValueError as e:
            self._json({"error": str(e)}, 400)

    def _list_decisions(self) -> None:
        """GET /api/decision-requests"""
        self._decision_response(lambda: decision_api.list_payload(self._query_params()))

    def _create_decision(self) -> None:
        """POST /api/decision-requests"""
        payload = self._read_json()
        if payload is not None:
            self._decision_response(lambda: decision_api.create_payload(payload, self._decision_actor))

    def _get_decision(self, request_id: str) -> None:
        """GET /api/decision-requests/<id>: the request with its rendered review; a pending request found stale is
        stored ``stale`` and its waiting run ended."""
        self._decision_response(lambda: decision_service.detail(request_id, wake=wake_waiting_run))

    def _get_decision_file(self, request_id: str) -> None:
        """GET /api/decision-requests/<id>/file?path=: a full file, base + patch, changed lines marked."""
        path = self._query_param("path") or ""
        self._decision_response(lambda: decision_service.file_view(request_id, path))

    def _respond_decision(self, request_id: str) -> None:
        """POST /api/decision-requests/<id>/respond"""
        payload = self._read_json()
        if payload is not None:
            actor = self._decision_actor
            self._decision_response(
                lambda: decision_api.respond_payload(
                    request_id, payload, actor, wake_waiting_run, start_decision_recovery
                )
            )

    def _withdraw_decision(self, request_id: str) -> None:
        """POST /api/decision-requests/<id>/withdraw"""
        payload = self._read_json()
        if payload is not None:
            actor = self._decision_actor
            self._decision_response(lambda: decision_api.withdraw_payload(request_id, payload, actor, wake_waiting_run))

    # ---- project memory (ADR 0079): read by every signed-in user; written only through memory_change requests ----

    def _list_memories(self) -> None:
        """GET /api/memories"""
        self._decision_response(lambda: memory_api.list_payload(self._query_params()))

    def _get_memory(self, memory_id: str) -> None:
        """GET /api/memories/<id>: the current version, the version history and open requests."""
        self._decision_response(lambda: memory_api.detail_payload(memory_id))

    def _get_approvals(self) -> None:
        """GET /api/approvals[?project=&kind=&status=&cursor=]: the approvals inbox."""
        params = self._query_params()
        kind = params.get("kind") or None
        if kind and kind not in {*inbox.InboxKind, *decision_kinds.kind_names()}:
            self._json({"error": t("api.unknown_inbox_kind", kind=kind)}, 400)
            return

        def payload() -> dict:
            if inbox.is_open_filter(params.get("status")):
                items = inbox.open_items(params.get("project") or None, kind)
                return {"items": [i.to_dict() for i in items], "count": len(items), "next_cursor": None}
            items, cursor = inbox.past_items(params)
            return {"items": [i.to_dict() for i in items], "count": len(items), "next_cursor": cursor}

        self._decision_response(payload)
