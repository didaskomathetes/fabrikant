"""What the Kubernetes client process needs for one execution (passed as JSON in its argv).

Holds no secret values: the execution environment travels in the client's own environment, and only
its keys are listed here (like ``docker run -e KEY``).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from .settings import check_profile

_NAME_UNSAFE_RE = re.compile(r"[^a-z0-9-]+")
_NAME_PREFIX = "fab-exec-"
_NAME_SLUG_MAX = 40  # leaves room for the prefix and the hash within the 63-character limit
_NAME_HASH_LEN = 10
_TUPLE_FIELDS = ("cmd", "env_keys", "helper_paths")


@dataclass(frozen=True)
class PodRequest:
    """One isolated execution: the sandbox entrypoint with ``cmd`` against the exchange's bundle."""

    session_id: str
    image: str
    ref: str  # base ref in the bundle (``Exchange.ref``)
    cmd: tuple[str, ...]
    env_keys: tuple[str, ...]
    in_bundle: str  # host path of the exchange's input bundle
    out_dir: str  # host directory the result bundle is written to
    helper_paths: tuple[str, ...] = ()  # host directories or files, made available at the same path
    memory: str = ""
    cpus: str = ""
    work_size: str = ""
    tmp_size: str = ""  # /tmp volume; empty: the sandbox default
    user: str = ""  # "uid:gid"; empty: the unprivileged default
    profile: str = ""  # egress profile (settings.PROFILES): "" (steps and agents) or "chat" (chat copilot, ADR 0078)
    mcp_url: str = ""  # chat: the MCP endpoint the pod must reach through the chat proxy (its gate checks it)
    # `github_identity`: the server's token file and key the client keeps the pod's token fresh from (#573)
    gh_token_file: str = ""
    gh_token_key: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> PodRequest:
        """Parse the client argv's request.

        Raises:
            ValueError: malformed JSON or an unknown ``profile`` (refused at the client-process boundary)."""
        data = json.loads(raw)
        for key in _TUPLE_FIELDS:
            data[key] = tuple(data.get(key) or ())
        check_profile(data.get("profile", ""))
        return cls(**data)


def session_label(session_id: str) -> str:
    """Label-safe identifier of a session (pods are found by it for ``stop``)."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:32]


def pod_name(session_id: str) -> str:
    """DNS-1123 pod name, unique per session: readable slug plus a hash."""
    slug = _NAME_UNSAFE_RE.sub("-", session_id.lower()).strip("-")[:_NAME_SLUG_MAX].strip("-")
    digest = session_label(session_id)[:_NAME_HASH_LEN]
    return f"{_NAME_PREFIX}{slug}-{digest}" if slug else f"{_NAME_PREFIX}{digest}"
