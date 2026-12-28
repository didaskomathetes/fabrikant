"""Shared handler-internal interface for the HTTP endpoint mixins.

``FabrikantHandler`` (in :mod:`fabrikant.server.handler`) composes the per-area endpoint
mixins in ``endpoints_*``. The plumbing methods (``_json``, ``_read_json``,
query helpers) and a few cross-area helpers are implemented once — in the handler
class or in the owning mixin — and merely declared here with one-line stubs, so
each mixin type-checks standalone without importing ``fabrikant.server.handler`` (which
would be circular). The stubs are never the implementation resolved on a real
handler: the composing class and mixins come earlier in the MRO.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from typing import Any

from .. import auth


class HandlerBase(BaseHTTPRequestHandler):
    """Base of the endpoint mixins: request state plus handler-internal stubs."""

    _who: auth.Principal | None = None  # caller of the current request (None = auth none/anonymous)
    _via_token = False  # caller authenticated with FABRIKANT_TOKEN (a machine credential, ADR proposal 0078)

    def _json(self, obj: Any, code: int = 200, headers: dict[str, str] | None = None) -> None: ...
    def _read_json(self) -> dict[str, Any] | None: ...
    def _query_param(self, name: str) -> str | None: ...
    def _query_params(self) -> dict[str, str]: ...
    def _origin_ok(self) -> bool: ...
    def _static(self, rel: str) -> None: ...
    def _start_run(self, *args: Any, **kwargs: Any) -> Any: ...
    def _llm_payload(self) -> dict[str, Any]: ...
    def _projects_payload(self) -> Any: ...
    def _schedule_payload(self) -> dict[str, Any]: ...
    def _run_retry_info(
        self, r: dict[str, Any], spec: dict[str, Any] | None = None, *, spec_loaded: bool = False
    ) -> dict[str, Any] | None: ...

    @property
    def _actor(self) -> str | None: ...

    @property
    def _audit_actor(self) -> str: ...

    @property
    def _decision_actor(self) -> Any: ...
