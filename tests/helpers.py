"""Gemeinsame Test-Helfer (kein Fixture-Modul: direkt importieren, `from helpers import …`)."""

from __future__ import annotations

import copy
import importlib.util
import io
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import TypeVar

from fabrikant.runs import runs_dir_for
from fabrikant.runstore import STORE

T = TypeVar("T")


def put_run(project: str, record: dict) -> dict:
    """Store ``record`` as is on the active run store backend, replacing an existing run.

    Like the engine it also creates the project's log directory (``runs/<project>/``).

    Seeding for tests: no transition checks. The record must be one the SQL store accepts too
    (known fields only); ``loop`` defaults to ``""``. Returns the stored (redacted) copy."""
    seeded = {"loop": "", **copy.deepcopy(record)}
    runs_dir_for(project)
    return STORE._modify(project, seeded["id"], lambda _current: seeded)


def stored_run(run_id: str, project: str | None = None) -> dict:
    """Raw record of an existing run from the active run store backend."""
    return not_none(STORE.get_record(run_id, project))


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def load_script(filename: str, name: str, directory: Path = SCRIPTS_DIR) -> ModuleType:
    """Skript aus ``directory`` (Default: ``scripts/``) als Modul ``name`` laden.

    Nötig, weil Dateinamen mit Bindestrich nicht importierbar sind.
    Registriert das Modul vor dem Ausführen in ``sys.modules`` — dataclasses lösen Annotationen darüber auf.
    """
    spec = importlib.util.spec_from_file_location(name, directory / filename)
    assert spec is not None and spec.loader is not None, filename
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def not_none(value: T | None) -> T:
    """Optionales Ergebnis, das der Test als vorhanden erwartet (assert + Typ-Narrowing in einem)."""
    assert value is not None
    return value


def http_error(
    code: int,
    url: str = "https://x",
    reason: str = "err",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    """``HTTPError`` wie von ``urlopen``: Header als ``Message``, ``body`` lesbar über ``.read()``."""
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError(url, code, reason, msg, io.BytesIO(body))


def gate_context(record: dict | None) -> dict:
    """What a paused run's gate shows: its approval record (JSON run store), or — when the run waits on a ``step_run``
    request (SQL run store, ADR 0078 "Stage 2: ``step_run``") — the request's subject with the record's reference."""
    approval = dict((record or {}).get("approval") or {})
    request_id = approval.get("decision_request")
    if not request_id:
        return approval
    from fabrikant.decisions import service

    return {**service.get(request_id).subject, **approval}


def approve_gate(project: str, run_id: str, actor: str = "ann") -> None:
    """Approve a paused run's gate without waking it (the test resumes it with ``run_loop(resume_id=…)``): its
    ``step_run`` request (SQL run store), else the run approval (JSON run store)."""
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on

    record = STORE.get_record(run_id, project)
    assert record is not None
    if request_id := waiting_on(record):
        service.respond(request_id, "approve", actor=Actor.human(actor, "operator"))
    else:
        STORE.approve(project, run_id, record, actor)
