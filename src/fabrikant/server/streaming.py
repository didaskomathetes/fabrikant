"""Static-file and run-streaming serving for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the
god class). Each function takes the request handler explicitly and uses only
``send_response``/``send_header``/``end_headers``/``wfile`` plus the handler's
``_json``/``_query_param``/``_query_params`` helpers, so the handler methods
remain one-line delegates and ``_dispatch``'s unknown-GET-is-a-UI-file
fallback is unchanged.
"""

from __future__ import annotations

import contextlib
import mimetypes
from pathlib import Path
from typing import Any

from .. import config, sessionlog, stream
from ..i18n import t
from ..i18n import t as _t
from ..runs import get_run, run_log_exists


def serve_static(handler: Any, rel: str, web_dir: Path | None = None) -> None:
    # The request only picks one of the files found in WEB_DIR; it never builds a path.
    files = {
        p.relative_to(web_dir or config.WEB_DIR).as_posix(): p
        for p in (web_dir or config.WEB_DIR).rglob("*")
        if p.is_file()
    }
    f = files.get(rel or "index.html")
    # is_relative_to: `parent !=` would also refuse subdirectories under WEB_DIR
    # (e.g. web/css/app.css).
    if f is None or not f.resolve().is_relative_to((web_dir or config.WEB_DIR).resolve()):
        handler.send_response(404)
        handler.end_headers()
        return
    ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
    body = f.read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    # Dev tool: never cache UI files (app.js, style.css, …) heuristically,
    # otherwise the browser keeps running the old version after a code change
    # until someone hard-reloads manually. no-cache → revalidate on every load
    # (without a validator here: complete re-fetch, fast locally).
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        handler.wfile.write(body)


def serve_run_stream(handler: Any, rid: str) -> None:
    """GET /api/run/<id>/stream: log + status as server-sent events.

    Reconnect via ``Last-Event-ID`` (header, otherwise ``?offset=``) = byte offset."""
    project = handler._query_param("project")
    # Only check existence (through the run log port, ADR 0083), do not read the whole log.
    if get_run(rid, project) is None and not run_log_exists(rid, project):
        handler._json({"error": t("api.run_not_found")}, 404)
        return
    offset = stream.parse_offset(handler.headers.get("Last-Event-ID") or handler._query_param("offset"))
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        for chunk in stream.iter_run_events(rid, project, offset):
            handler.wfile.write(chunk.encode("utf-8"))
            handler.wfile.flush()


def serve_run_transcript(handler: Any, rid: str) -> None:
    """GET /api/run/<id>/transcript?after=<event-id>&limit=N: agent turns from the SessionLog."""
    if get_run(rid, handler._query_param("project")) is None:
        handler._json({"error": t("api.run_not_found")}, 404)
        return
    params = handler._query_params()
    try:
        after = max(0, int(params.get("after") or 0))
        limit = int(params.get("limit") or sessionlog.TRANSCRIPT_PAGE)
    except ValueError:
        handler._json({"error": t("api.after_limit_numeric")}, 400)
        return
    if limit < 1:
        handler._json({"error": _t("server.limit_must_be_1")}, 400)
        return
    entries = sessionlog.transcript(rid, after, min(limit, sessionlog.TRANSCRIPT_PAGE))
    handler._json({"entries": [e.to_dict() for e in entries], "next_after": entries[-1].id if entries else after})


def serve_run_events(handler: Any, rid: str) -> None:
    """GET /api/run/<id>/events: full session log (events, checkpoints, artifacts).

    Backs the web UI trace view (#128), read from the run-store database
    (``session_log_dump``). The
    ``data`` field of each event is the redacted JSON string as stored."""
    if get_run(rid, handler._query_param("project")) is None:
        handler._json({"error": "Run not found"}, 404)
        return
    handler._json(sessionlog.session_log_dump(rid))
