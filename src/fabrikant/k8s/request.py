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
_RUN_JOB_PREFIX = "fabrikant-run-"
_DNS_NAME_MAX = 63
_NAME_HASH_LEN = 10
_LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
_RUN_LABEL_PREFIX = "run-"
_RUN_LABEL_HASH_LEN = 16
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


def _dns_name(prefix: str, value: str) -> str:
    """DNS-1123 name: readable slug of ``value`` plus a hash, within the 63-character limit."""
    # Leave room for the prefix, the separator and the hash within the DNS-1123 label limit.
    slug_max = _DNS_NAME_MAX - len(prefix) - 1 - _NAME_HASH_LEN
    slug = _NAME_UNSAFE_RE.sub("-", value.lower()).strip("-")[:slug_max].strip("-")
    digest = hashlib.sha256(value.encode()).hexdigest()[:_NAME_HASH_LEN]
    return f"{prefix}{slug}-{digest}" if slug else f"{prefix}{digest}"


def pod_name(session_id: str) -> str:
    """DNS-1123 pod name, unique per session: readable slug plus a hash."""
    return _dns_name(_NAME_PREFIX, session_id)


def _dispatch_key(run_id: str, discriminator: str) -> str:
    """Key of one run dispatch: the run id, plus a discriminator for a resume of the same run."""
    return f"{run_id}-{discriminator}" if discriminator else run_id


def job_name(run_id: str, discriminator: str = "") -> str:
    """DNS-1123 Job name, unique per run dispatch (``discriminator`` separates resumes of one run)."""
    return _dns_name(_RUN_JOB_PREFIX, _dispatch_key(run_id, discriminator))


def run_label(run_id: str, discriminator: str = "") -> str:
    """Label value carrying the run id (and dispatch discriminator); unsafe or overlong ids become a hash."""
    if not discriminator and _LABEL_VALUE_RE.match(run_id):
        return run_id
    if discriminator:
        suffix = hashlib.sha256(f"{run_id}\0{discriminator}".encode()).hexdigest()[:8]
        candidate = f"{run_id}-{suffix}"
        if len(candidate) <= 63 and _LABEL_VALUE_RE.match(candidate):
            return candidate
    return (
        _RUN_LABEL_PREFIX
        + hashlib.sha256(_dispatch_key(run_id, discriminator).encode()).hexdigest()[:_RUN_LABEL_HASH_LEN]
    )
