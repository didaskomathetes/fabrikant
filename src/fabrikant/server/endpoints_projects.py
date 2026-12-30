"""Project/spec/template endpoints for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class): the handler composes this mixin, so ``ROUTES`` references keep
resolving unchanged."""

from __future__ import annotations

import contextlib
from pathlib import Path

import yaml

from .. import branches, flowmap, pause, spec_sources
from ..chat import wake_decided_runs
from ..i18n import t
from ..i18n import t as _t
from ..memory.store import memory_store
from ..spec_expand import _load_template
from ..specs import (
    SpecConflict,
    SpecUpdate,
    load_projects,
    load_spec,
    load_spec_raw,
    save_spec,
    spec_hash,
    spec_path,
)
from .handler_base import HandlerBase

_UNKNOWN_PROJECT = "api.unknown_project"


class ProjectEndpointsMixin(HandlerBase):
    """Projects, specs, templates, branches and loop state endpoints."""

    def _get_projects(self) -> None:
        """GET /api/projects"""
        self._json(self._projects_payload())

    def _post_projects(self) -> None:
        """POST /api/projects: register a target repo, optionally paused (ADR 0047, ADR 0019)."""
        payload = self._read_json()
        if payload is None:
            return
        raw_path = payload.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            self._json({"error": t("api.project_path_required")}, 400)
            return
        paused = payload.get("paused", False)
        if not isinstance(paused, bool):
            self._json({"error": t("api.paused_must_be_boolean")}, 400)
            return
        try:
            spec_file = spec_sources.register_target(raw_path, paused=paused, actor=self._audit_actor)
            name = load_spec(spec_file)["name"]
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "project": name, "spec": str(spec_file), "paused": paused})

    def _get_project(self, name: str) -> None:
        """GET /api/projects/<name>: project overview (identity, execution, roles, path vars)."""
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        from .overview import project_overview

        self._json(project_overview(spec, name=name))

    def _get_spec_file(self, name: str) -> None:
        """GET /api/projects/<name>/spec.yaml"""
        # The path comes from the loaded project, never from the request.
        spec = load_projects().get(name)
        p = Path(spec["_path"]) if spec else None
        if p and p.is_file():
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/yaml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)
        else:
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)

    def _get_spec(self, name: str) -> None:
        """GET /api/projects/<name>/spec[?raw=1]"""
        specs = load_projects()
        if name not in specs:
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        # The path comes from the loaded project, never from the request.
        p = Path(specs[name]["_path"])
        if self._query_params().get("raw") == "1":
            # Raw (non-expanded) spec as draft source for the
            # UI graph editor: vars literal, use:/insert: un-inlined, all
            # loop keys preserved. + _hash for the optimistic lock.
            if not p.is_file():
                self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
                return
            raw = load_spec_raw(p)
            raw["_hash"] = spec_hash(p)
            self._json(raw)
        else:
            expanded = dict(specs[name])
            expanded["_hash"] = spec_hash(p)
            self._json(expanded)

    def _get_flow(self, name: str) -> None:
        """GET /api/projects/<name>/flow: the flow map of the expanded spec, with the project's memories (ADR 0092)."""
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        fmap = flowmap.build_flow_map(spec)
        loops = [n.loop for n in fmap.nodes.values() if n.kind is flowmap.NodeKind.LOOP]
        repo = str(spec.get("github") or "").lower()
        memories = flowmap.attach_memories(memory_store().active(name), loops, repo)
        self._json({**fmap.to_dict(), "memories": memories.to_dict()})

    def _get_model_stats(self, name: str) -> None:
        """GET /api/projects/<name>/model-stats[?loop=&since=]: run outcome stats per loop and builder model."""
        from .. import model_stats

        try:
            report = model_stats.model_stats_report(
                name,
                loop=self._query_param("loop") or None,
                since=self._query_param("since") or "",
            )
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json(report)

    def _get_branches(self, name: str) -> None:
        """GET /api/projects/<name>/branches"""
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        repo = spec.get("repo") or {}
        b = branches.list_branches(spec["root"]) if repo else []
        self._json({"branches": b, "current": repo.get("branch", "-")})

    def _get_template_params(self, tname: str) -> None:
        """GET /api/templates/<name>/params[?project=]"""
        # Template parameters (params block) for the UI graph editor:
        # shows which with: keys a template knows + their defaults.
        # ?project=<name> → template resolution as in expansion
        # (project-local <spec folder>/templates take precedence).
        q = self._query_params()
        proj = q.get("project")
        if proj and proj not in load_projects():
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        proj_path = spec_path(proj) if proj else None
        try:
            tpl = _load_template(tname, proj_path)
        except (ValueError, OSError, yaml.YAMLError) as e:
            self._json({"error": str(e)}, 404)
            return
        self._json({"name": tname, "params": tpl.get("params") or {}})

    def _post_state(self, name: str) -> None:
        """POST /api/projects/<name>/state"""
        payload = self._read_json()
        if payload is None:
            return
        loop = str(payload.get("loop") or "") or None
        try:
            res = pause.set_state(
                name,
                loop,
                str(payload.get("state", "")),
                until=payload.get("until"),
                actor=self._audit_actor,
            )
        except pause.UnknownTargetError as e:
            self._json({"error": str(e)}, 404)
            return
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        if res["state"] != pause.DISABLED:  # runs whose decided request found the loop disabled are woken now
            wake_decided_runs(name, loop)
        self._json({"ok": True, **res})

    def _post_branch(self, name: str) -> None:
        """POST /api/projects/<name>/branch"""
        payload = self._read_json()
        if payload is None:
            return
        branch = str(payload.get("branch", "")).strip()
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        if not spec.get("repo"):
            self._json({"error": t("api.no_repo")}, 400)
            return
        if not branch:
            self._json({"error": t("api.branch_required")}, 400)
            return
        available = branches.list_branches(spec["root"])
        if available and branch not in available:
            self._json({"error": t("api.branch_missing", branch=branch, available=", ".join(available))}, 400)
            return
        branches.save_override(name, branch)
        self._json({"ok": True, "project": name, "branch": branch})

    def _put_spec(self, name: str) -> None:
        """PUT /api/projects/<name>/spec (graph view): merge loops per loop, delete loops, update top-level fields.

        Validation, atomic write and optimistic lock live in specs.save_spec (comments are preserved)."""
        payload = self._read_json()
        if payload is None:
            return
        base_hash = payload.get("base_hash")
        if base_hash is not None and not isinstance(base_hash, str):
            self._json({"error": _t("server.base_hash_must_be_a")}, 400)
            return
        try:
            update = SpecUpdate.from_payload({k: v for k, v in payload.items() if k != "base_hash"})
            saved = save_spec(name, update, base_hash=base_hash)
        except KeyError:
            self._json({"error": t(_UNKNOWN_PROJECT)}, 404)
            return
        except SpecConflict as e:
            self._json({"error": str(e)}, 409)
            return
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "project": name, "spec": saved})
