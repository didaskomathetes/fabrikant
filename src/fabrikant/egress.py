"""Egress default-deny — agent internet access only via the allowlist proxy (ADR 0051).

A prompt injection (OWASP ASI01/ASI05) can make the agent process exfiltrate data
(HTTP/DNS tunneling), call arbitrary APIs or read cloud metadata
(`169.254.169.254`). The control is not in the prompt but in the platform:
the agent container is attached to `fabrikant-sandbox` (Docker `internal` — no direct
internet access), and all egress goes through a Tinyproxy container with a
default-deny domain filter. Every denied request is logged and is an
injection signal → alert (see `collect_denied`).

Deployment: `fabrikant egress start` creates the networks and starts the proxy.

Two profiles (:class:`ProxyProfile`): the agents' proxy, and — when the chat copilot's MCP endpoint is configured
(`FABRIKANT_CHAT_MCP_URL`, ADR 0078 "Chat copilot") — a second one for chat containers, on a network of its own,
whose allowlist holds only the chat CLIs' API hosts and the MCP endpoint's host.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import config, metrics
from .filelock import locked
from .i18n import t
from .runmodel import FailureKind

# ------------------------------------------------------------- Constants
PROXY_CONTAINER = "fabrikant-egress-proxy"
EGRESS_NET = "fabrikant-egress"  # Bridge with internet (the proxy container lives here)
SANDBOX_NET = "fabrikant-sandbox"  # internal: no direct internet access (agent containers)
PROXY_PORT_IN_CONTAINER = 8888
PROXY_MEMORY = "256m"
PROXY_PIDS_LIMIT = 128

# Pinned subnets (fixed at `docker network create --subnet` — the
# rendered `Allow` lines reference exactly these values).
EGRESS_SUBNET = "172.27.0.0/16"  # NOSONAR # documented private bridge default (FABRIKANT_EGRESS_SUBNET)
SANDBOX_SUBNET = "172.28.0.0/16"  # NOSONAR # documented private sandbox default (FABRIKANT_SANDBOX_SUBNET)


# Tinyproxy configuration (paths in the proxy container; linuxserver image convention /log).
CONF_PATH = "/etc/tinyproxy/tinyproxy.conf"
FILTER_PATH = "/etc/tinyproxy/filter.txt"
FILTER_NAME = "filter.txt"
LOG_PATH = "/log/tinyproxy.log"
LOG_NAME = "tinyproxy.log"

# API hosts of the agent CLIs, named once: the built-in allowlists below and the backends' refusal hints use them.
ANTHROPIC_API_HOST = "api.anthropic.com"  # claude-code / claude
OPENAI_API_HOST = "api.openai.com"  # codex
COPILOT_API_HOST = "api.githubcopilot.com"  # copilot (business/enterprise plans: add their host via the env list)
COPILOT_INDIVIDUAL_API_HOST = "api.individual.githubcopilot.com"
OPENCODE_API_HOST = "opencode.ai"  # opencode's built-in provider (free models)

# Base allowlist (safe minimal default; deployments may extend it).
BUILTIN_ALLOWLIST: tuple[str, ...] = (
    "github.com",  # API, clone, releases (incl. api.github.com as subdomain)
    "models.dev",  # opencode: model metadata
    ANTHROPIC_API_HOST,  # claude-code (subdomains included)
    OPENAI_API_HOST,  # codex
)

# Chat containers (ADR 0078, "Chat copilot"): their CLIs' API hosts and nothing of the agents' list. The MCP
# endpoint's host is added from `FABRIKANT_CHAT_MCP_URL`.
CHAT_BUILTIN_ALLOWLIST: tuple[str, ...] = (
    ANTHROPIC_API_HOST,  # claude
    COPILOT_API_HOST,
    COPILOT_INDIVIDUAL_API_HOST,
    # opencode's built-in provider (free models): chosen explicitly in the model dropdown, never the default
    # provider; its model sees only what the copilot's tools return, masked like everything handed to an agent.
    OPENCODE_API_HOST,
)
CHAT_MCP_URL_VAR = "FABRIKANT_CHAT_MCP_URL"
# PEM file of the CA that signed the endpoint's certificate; public, handed to the chat containers.
CHAT_MCP_CA_VAR = "FABRIKANT_CHAT_MCP_CA"

PORT_VAR = "FABRIKANT_EGRESS_PORT"
IMAGE_VAR = "FABRIKANT_EGRESS_IMAGE"
ALLOWLIST_VAR = "FABRIKANT_EGRESS_ALLOWLIST"
ALLOWLIST_FILE_VAR = "FABRIKANT_EGRESS_ALLOWLIST_FILE"
EGRESS_SUBNET_VAR = "FABRIKANT_EGRESS_SUBNET"
SANDBOX_SUBNET_VAR = "FABRIKANT_SANDBOX_SUBNET"
MAX_CLIENTS_VAR = "FABRIKANT_EGRESS_MAX_CLIENTS"
DEFAULT_PORT = 8899
# tinyproxy MaxClients: concurrent client connections. 50 was the hardcoded value until it proved too small
# for parallel dependency downloads (uv opens ~20 connections per sync, on top of the agent session's own
# connections); operators raise it via the env var (Docker sandbox) or the steps chart's
# `egressProxy.maxClients` (k8s).
DEFAULT_MAX_CLIENTS = 50
MAX_CLIENTS_LIMIT = 100000  # sanity bound; tinyproxy itself accepts any positive count
IDLE_TIMEOUT_VAR = "FABRIKANT_EGRESS_IDLE_TIMEOUT"
# tinyproxy `Timeout`: seconds a proxied connection may stay idle before the proxy closes it. Proxy
# connections only — not step timeouts or agent session limits. Operators set it via the env var
# (Docker sandbox) or the steps chart's `egressProxy.idleTimeout` (k8s); see docs/operations.md.
DEFAULT_IDLE_TIMEOUT = 600
IDLE_TIMEOUT_LIMIT = 86400  # one day; longer would keep dead connections holding MaxClients slots
# HTTPS-only egress: drop `ConnectPort 80` (no CONNECT tunnel to port 80); on Kubernetes the chart's NetworkPolicy
# also drops TCP 80, the real block for absolute-form plain HTTP. Operators set it via the env var (Docker sandbox)
# or the steps chart's `egressProxy.httpsOnly`/`chat.httpsOnly`.
HTTPS_ONLY_VAR = "FABRIKANT_EGRESS_HTTPS_ONLY"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
CHAT_PROXY_CONTAINER = "fabrikant-chat-egress-proxy"
CHAT_SANDBOX_NET = "fabrikant-chat-sandbox"  # internal: chat CLI containers only
CHAT_SANDBOX_SUBNET = "172.29.0.0/16"  # NOSONAR # documented private chat bridge default
CHAT_SANDBOX_SUBNET_VAR = "FABRIKANT_CHAT_SANDBOX_SUBNET"
# The chat proxy's own bridge to the outside: the host side of this bridge (its gateway, the first address) is the
# only place besides loopback where the chat MCP listener needs to listen, and only the chat proxy sits on it.
CHAT_EGRESS_NET = "fabrikant-chat-egress"
CHAT_EGRESS_SUBNET = "172.30.0.0/16"  # NOSONAR # documented private chat egress default
CHAT_EGRESS_SUBNET_VAR = "FABRIKANT_CHAT_EGRESS_SUBNET"
CHAT_PORT_VAR = "FABRIKANT_CHAT_EGRESS_PORT"
CHAT_DEFAULT_PORT = 8898
CHAT_ALLOWLIST_VAR = "FABRIKANT_CHAT_EGRESS_ALLOWLIST"
# Pinned by digest (tinyproxy 1.11.0; config directives are version-dependent, and the
# proxy is security-critical). New digest = deliberate update including a test with a real proxy.
DEFAULT_IMAGE = "vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"
DOCKER_TIMEOUT = 60  # s, per docker call
READY_TIMEOUT = 15.0  # s, how long `start` waits for the proxy port
READY_POLL_INTERVAL = 0.25  # s
#: Short grace period for an already-running proxy container's port to answer before failing.
ANSWER_GRACE_TIMEOUT = 5.0  # s
#: Local sandbox runtimes whose egress proxy lives on the host (:func:`ensure_running`).
LOCAL_RUNTIMES = ("docker", "podman")

# Real Tinyproxy log format (1.11): the source IP is in the "Connect" line, the domain in the
# "refused" line; both are linked via the file descriptor of the "Request" line.
_CONNECT_RE = re.compile(r"^CONNECT\s+(\S+ \S+ \S+) \[\d+\]: Connect \(file descriptor (\d+)\): (\S+)")
_REQUEST_RE = re.compile(r"^CONNECT\s+\S+ \S+ \S+ \[\d+\]: Request \(file descriptor (\d+)\):")
# A proxied request line: `... Request (file descriptor 5): CONNECT example.org:443 HTTP/1.1`
# or `... GET http://169.254.169.254/ HTTP/1.1` — the source of the per-host request counts.
_REQUEST_TARGET_RE = re.compile(r": Request \(file descriptor \d+\): [A-Z]+ (\S+)")
_REFUSED_RE = re.compile(r'^NOTICE\s+(\S+ \S+ \S+) \[\d+\]: Proxying refused on filtered domain "([^"]*)"')
_MAX_TARGET_LEN = 253  # DNS maximum; the target comes from the (untrusted) agent
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class ProxyProfile:
    """One egress proxy: its container, the internal network its clients live in, and where its settings come
    from. ``AGENT`` serves agent and shell containers; ``CHAT`` serves the chat copilot's CLI containers."""

    name: str
    container: str
    sandbox_net: str
    sandbox_subnet: str
    sandbox_subnet_var: str
    port: int
    port_var: str
    conf_subdir: str
    builtin_allowlist: tuple[str, ...]
    allowlist_var: str
    #: The bridge with internet the proxy lives on, and its subnet.
    egress_net: str = EGRESS_NET
    egress_subnet: str = EGRESS_SUBNET
    egress_subnet_var: str = EGRESS_SUBNET_VAR
    allowlist_file_var: str = ""
    #: The value of the steps chart (``deploy/helm/fabrikant-steps``) that holds this allowlist on Kubernetes.
    chart_allowlist_value: str = ""
    #: The proxy resolves `host.docker.internal` to the host side of its own bridge (the gateway of
    #: ``egress_subnet``): the chat MCP listener binds there, not on `docker0`, so no other container reaches it.
    host_gateway: bool = False


AGENT_PROFILE = ProxyProfile(
    name="agent",
    container=PROXY_CONTAINER,
    sandbox_net=SANDBOX_NET,
    sandbox_subnet=SANDBOX_SUBNET,
    sandbox_subnet_var=SANDBOX_SUBNET_VAR,
    port=DEFAULT_PORT,
    port_var=PORT_VAR,
    conf_subdir="egress",
    builtin_allowlist=BUILTIN_ALLOWLIST,
    allowlist_var=ALLOWLIST_VAR,
    allowlist_file_var=ALLOWLIST_FILE_VAR,
    chart_allowlist_value="egressProxy.allowlist",
)
CHAT_PROFILE = ProxyProfile(
    name="chat",
    container=CHAT_PROXY_CONTAINER,
    sandbox_net=CHAT_SANDBOX_NET,
    sandbox_subnet=CHAT_SANDBOX_SUBNET,
    sandbox_subnet_var=CHAT_SANDBOX_SUBNET_VAR,
    port=CHAT_DEFAULT_PORT,
    port_var=CHAT_PORT_VAR,
    conf_subdir="egress-chat",
    builtin_allowlist=CHAT_BUILTIN_ALLOWLIST,
    allowlist_var=CHAT_ALLOWLIST_VAR,
    chart_allowlist_value="chat.allowlist",
    egress_net=CHAT_EGRESS_NET,
    egress_subnet=CHAT_EGRESS_SUBNET,
    egress_subnet_var=CHAT_EGRESS_SUBNET_VAR,
    host_gateway=True,
)


def profile_for(name: str) -> ProxyProfile:
    """The profile of a session's egress value (:data:`sandbox.EGRESS_AGENT` / :data:`sandbox.EGRESS_CHAT`,
    the strings the runtimes read): an unknown or empty name falls back to the agent profile."""
    return CHAT_PROFILE if name == CHAT_PROFILE.name else AGENT_PROFILE


# Hostname: at least two LDH labels, TLD starts with a letter (excludes IP literals and
# TLD-only entries like `com` — those would allow entire TLDs). Validated label by label so
# untrusted allowlist entries never hit a backtracking regex.
_HOST_MIN_LEN, _HOST_MAX_LEN, _HOST_LABEL_MAX_LEN = 4, 253, 63


def _valid_hostname(host: str) -> bool:
    """At least two lowercase LDH labels, each 1-63 chars, no leading/trailing hyphen, TLD starts with a letter."""
    if not _HOST_MIN_LEN <= len(host) <= _HOST_MAX_LEN:
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not 1 <= len(label) <= _HOST_LABEL_MAX_LEN or label[0] == "-" or label[-1] == "-":
            return False
        if not all("a" <= c <= "z" or "0" <= c <= "9" or c == "-" for c in label):
            return False
    return "a" <= labels[-1][0] <= "z"


@dataclass
class DeniedEvent:
    """A denied request in the proxy log — an injection signal."""

    ts: str
    source: str  # Source IP, "" if not attributable
    target: str


@dataclass
class EgressConfig:
    """Proxy configuration (env overrides in `from_env`); ``profile`` says which proxy (:class:`ProxyProfile`)."""

    port: int = DEFAULT_PORT
    image: str = DEFAULT_IMAGE
    allowlist: tuple[str, ...] = BUILTIN_ALLOWLIST
    egress_subnet: str = EGRESS_SUBNET
    sandbox_subnet: str = SANDBOX_SUBNET
    max_clients: int = DEFAULT_MAX_CLIENTS
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT
    https_only: bool = False
    connect_ports: tuple[int, ...] = ()  # CONNECT tunnels besides 443 and 80 (the chat MCP endpoint over TLS)
    conf_dir: Path = field(default_factory=lambda: config.STATE_DIR / "egress")
    profile: ProxyProfile = AGENT_PROFILE

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, profile: ProxyProfile = AGENT_PROFILE) -> EgressConfig:
        env = os.environ if env is None else env
        port = _configured_port(env, profile)
        sandbox_subnet = env.get(profile.sandbox_subnet_var, "") or profile.sandbox_subnet
        cfg = cls(
            port=port,
            image=env.get(IMAGE_VAR, "") or DEFAULT_IMAGE,
            allowlist=tuple(load_allowlist(env, profile)),
            egress_subnet=_validated_subnet(
                profile.egress_subnet_var, env.get(profile.egress_subnet_var, "") or profile.egress_subnet
            ),
            sandbox_subnet=_validated_subnet(profile.sandbox_subnet_var, sandbox_subnet),
            max_clients=max_clients_from_env(env),
            idle_timeout=idle_timeout_from_env(env),
            https_only=https_only_from_env(env),
            connect_ports=chat_mcp_connect_ports(env) if profile is CHAT_PROFILE else (),
            conf_dir=config.STATE_DIR / profile.conf_subdir,
            profile=profile,
        )
        if ipaddress.ip_network(cfg.egress_subnet).overlaps(ipaddress.ip_network(cfg.sandbox_subnet)):
            raise RuntimeError(
                t("egress.and_must_not_overlap", v1=profile.egress_subnet_var, v2=profile.sandbox_subnet_var)
            )
        return cfg

    @property
    def client_subnets(self) -> tuple[str, ...]:
        """Allowed *clients*: sandbox network (agent containers) + egress bridge
        (host clients via published port — the connection comes from the
        bridge gateway, not from 127.0.0.1)."""
        return (self.sandbox_subnet, self.egress_subnet)

    @property
    def agent_proxy_url(self) -> str:
        """Proxy URL from the clients' point of view (name in the sandbox network, container port)."""
        return proxy_url(self.profile)

    @property
    def host_gateway_ip(self) -> str:
        """The host's address on the proxy's bridge (the first address of ``egress_subnet``)."""
        return str(next(ipaddress.ip_network(self.egress_subnet).hosts()))

    @property
    def log_path(self) -> Path:
        return self.conf_dir / "log" / "tinyproxy.log"


def proxy_url(profile: ProxyProfile) -> str:
    """`HTTP(S)_PROXY` for the containers of ``profile``: its proxy container in its sandbox network."""
    return f"http://{profile.container}:{PROXY_PORT_IN_CONTAINER}"  # NOSONAR # sandbox-local proxy URL, not clear-text internet traffic


def agent_proxy_url() -> str:
    """`HTTP(S)_PROXY` for agent containers: the proxy container in the sandbox network."""
    return proxy_url(AGENT_PROFILE)


def uses_local_proxy(profile: ProxyProfile = AGENT_PROFILE, env: Mapping[str, str] | None = None) -> bool:
    """Whether ``profile``'s containers use fabrikant's own egress proxy.

    False when the operator configured their own sandbox network or proxy URL (``FABRIKANT_SANDBOX_NETWORK``/
    ``FABRIKANT_EGRESS_PROXY_URL`` or their chat counterparts): fabrikant's proxy is then neither ensured before
    a step nor reported in health."""
    from . import sandbox  # local: sandbox imports egress

    env = os.environ if env is None else env
    net_var, url_var = (
        (sandbox.CHAT_NETWORK_VAR, sandbox.CHAT_PROXY_URL_VAR)
        if profile is CHAT_PROFILE
        else (sandbox.NETWORK_VAR, sandbox.PROXY_URL_VAR)
    )
    return (env.get(net_var) or profile.sandbox_net) == profile.sandbox_net and (
        env.get(url_var) or proxy_url(profile)
    ) == proxy_url(profile)


def chat_mcp_host(env: Mapping[str, str] | None = None) -> str:
    """Host of `FABRIKANT_CHAT_MCP_URL` ("" when unset): the chat proxy lets its containers reach it."""
    env = os.environ if env is None else env
    return (urlsplit(env.get(CHAT_MCP_URL_VAR, "").strip()).hostname or "").lower()


def chat_mcp_connect_ports(env: Mapping[str, str] | None = None) -> tuple[int, ...]:
    """The port of an ``https`` `FABRIKANT_CHAT_MCP_URL`: TLS goes through the proxy as a CONNECT tunnel, which needs
    a ``ConnectPort`` of its own (plain HTTP is forwarded without one)."""
    env = os.environ if env is None else env
    parts = urlsplit(env.get(CHAT_MCP_URL_VAR, "").strip())
    return (parts.port,) if parts.scheme == "https" and parts.port and parts.port != 443 else ()


def chat_mcp_ca(env: Mapping[str, str] | None = None) -> str:
    """Content of the CA file `FABRIKANT_CHAT_MCP_CA` ("" when unset). ``ValueError`` when it holds no certificate."""
    env = os.environ if env is None else env
    if not (path := env.get(CHAT_MCP_CA_VAR, "").strip()):
        return ""
    try:
        pem = Path(path).read_text()
        if not pem.strip():  # `cadata=""` would mean "not given"
            raise ValueError(t("egress.empty_file"))
        ssl.create_default_context(cadata=pem)
    except (OSError, ValueError, TypeError) as e:  # TypeError: non-ASCII text in the PEM
        raise ValueError(t("egress.bad_chat_mcp_ca", var=CHAT_MCP_CA_VAR, path=path, error=e)) from e
    if "PRIVATE KEY" in pem:  # the file goes into every chat container
        raise ValueError(t("egress.bad_chat_mcp_ca", var=CHAT_MCP_CA_VAR, path=path, error="PRIVATE KEY"))
    return pem


def _configured_port(env: Mapping[str, str], profile: ProxyProfile) -> int:
    """Validated host port of ``profile``'s proxy from ``env`` (cheap: no allowlist/file loading)."""
    raw_port = env.get(profile.port_var, "") or str(profile.port)
    try:
        port = int(raw_port)
    except ValueError:
        raise RuntimeError(t("egress.must_be_a_number_currently", v1=profile.port_var, raw_port=raw_port)) from None
    if not 1 <= port <= 65535:
        raise RuntimeError(t("egress.outside_1_65535_currently", v1=profile.port_var, port=port))
    return port


def _validated_subnet(var: str, value: str) -> str:
    try:
        return str(ipaddress.ip_network(value.strip(), strict=True))
    except ValueError as e:
        raise RuntimeError(t("egress.is_not_a_valid_cidr", var=var, value=value, e=e)) from None


def _bounded_int_setting(env: Mapping[str, str] | None, var: str, default: int, limit: int) -> int:
    """Integer setting ``var`` from ``env`` (``os.environ`` if None), validated to ``1..limit``.

    Empty/whitespace-only values mean ``default``; anything else that is not an integer in range
    raises ``RuntimeError`` naming ``var`` (a misconfigured proxy must not start silently)."""
    env = os.environ if env is None else env
    raw = env.get(var, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(t("egress.setting_must_be_a_number", var=var, raw=raw)) from None
    if not 1 <= value <= limit:
        raise RuntimeError(t("egress.setting_outside_range", var=var, value=value, limit=limit))
    return value


def max_clients_from_env(env: Mapping[str, str] | None = None) -> int:
    """The configured ``MaxClients`` (tinyproxy's concurrent-connection cap): ``MAX_CLIENTS_VAR`` or the
    default. Shared by `from_env` and the Kubernetes proxy config (init container), which builds its
    `EgressConfig` without going through `from_env`."""
    return _bounded_int_setting(env, MAX_CLIENTS_VAR, DEFAULT_MAX_CLIENTS, MAX_CLIENTS_LIMIT)


def idle_timeout_from_env(env: Mapping[str, str] | None = None) -> int:
    """The configured tinyproxy ``Timeout`` (idle seconds per proxied connection): ``IDLE_TIMEOUT_VAR``
    or :data:`DEFAULT_IDLE_TIMEOUT`. Shared by `from_env` and the Kubernetes init container."""
    return _bounded_int_setting(env, IDLE_TIMEOUT_VAR, DEFAULT_IDLE_TIMEOUT, IDLE_TIMEOUT_LIMIT)


def https_only_from_env(env: Mapping[str, str] | None = None) -> bool:
    """Whether CONNECT to port 80 is disabled (only ``ConnectPort 443``): ``HTTPS_ONLY_VAR`` or ``False``. Shared
    by `from_env` and the Kubernetes init container; empty/whitespace means ``False``, an unrecognized value raises
    ``RuntimeError``."""
    env = os.environ if env is None else env
    raw = env.get(HTTPS_ONLY_VAR, "").strip().lower()
    if not raw:
        return False
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise RuntimeError(t("egress.setting_must_be_a_boolean", var=HTTPS_ONLY_VAR, raw=raw))


def normalize_domain(raw: str) -> str:
    """Allowlist entry → validated, lowercase hostname. A `*.`/`.` prefix is
    tolerated (subdomains are included anyway). Raises RuntimeError on invalid entries
    — fail-closed at start instead of silently too wide or ineffective filters."""
    host = raw.strip().lower()
    host = host.removeprefix("*.").removeprefix(".")
    if not _valid_hostname(host):
        raise RuntimeError(t("egress.invalid_allowlist_entry_expected_hostname", raw=raw))
    return host


# ------------------------------------------------------------- Allowlist
def parse_allowlist(text: str) -> list[str]:
    """Allowlist text → domains (comments `#`/blank lines removed, duplicates dropped, order kept)."""
    out: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def load_allowlist(env: Mapping[str, str] | None = None, profile: ProxyProfile = AGENT_PROFILE) -> list[str]:
    """Base allowlist + file (`FABRIKANT_EGRESS_ALLOWLIST_FILE`, optional; template:
    `deploy/egress-allowlist.txt`) + env (`FABRIKANT_EGRESS_ALLOWLIST`, comma-separated).
    All entries are validated (`normalize_domain`).

    The chat profile: its CLIs' API hosts, the host of `FABRIKANT_CHAT_MCP_URL` and
    `FABRIKANT_CHAT_EGRESS_ALLOWLIST` — nothing of the agents' list."""
    env = os.environ if env is None else env
    hosts: list[str] = []
    seen: set[str] = set()

    def add(h: str) -> None:
        if not h.strip():
            return
        h = normalize_domain(h)
        if h not in seen:
            seen.add(h)
            hosts.append(h)

    for h in profile.builtin_allowlist:
        add(h)
    file = env.get(profile.allowlist_file_var, "") if profile.allowlist_file_var else ""
    if file:
        p = Path(file)
        if not p.is_file():
            raise RuntimeError(t("egress.is_not_a_file", v1=profile.allowlist_file_var, file=file))
        for h in parse_allowlist(p.read_text()):
            add(h)
    if profile is CHAT_PROFILE:
        add(chat_mcp_host(env))
    for h in env.get(profile.allowlist_var, "").split(","):
        add(h)
    return hosts


def _covered(host: str, allowed: Iterable[str]) -> bool:
    """Is ``host`` one of ``allowed`` or a subdomain of one?"""
    return any(host == h or host.endswith("." + h) for h in allowed)


def host_allowed(host: str, env: Mapping[str, str] | None = None, profile: ProxyProfile = AGENT_PROFILE) -> bool:
    """The canonical egress check (ADR 0051): is ``host`` on ``profile``'s allowlist? Subdomains count.

    Reads the same value the proxy filter is rendered from (:func:`load_allowlist`).
    Broken allowlist → False (fail-closed; the proxy start reports the cause)."""
    try:
        allowed = load_allowlist(env, profile)
    except RuntimeError:
        return False
    return _covered(host.strip().lower(), allowed)


def allowlist_setting(profile: ProxyProfile = AGENT_PROFILE, *, kubernetes: bool = False) -> tuple[str, str]:
    """The one setting that controls ``profile``'s allowlist in the current runtime, and the step that applies
    it, for messages: on Kubernetes the steps chart value and ``helm upgrade`` (which restarts the proxy),
    elsewhere the env variable (or its file variable, when the profile has one) and ``fabrikant egress start``
    (which replaces the proxy)."""
    if kubernetes:
        return f"`{profile.chart_allowlist_value}` (Helm chart fabrikant-steps)", t("egress.apply_helm_upgrade")
    names = [n for n in (profile.allowlist_var, profile.allowlist_file_var) if n]
    return " or ".join(f"`{n}`" for n in names), t("egress.apply_egress_start")


# Error texts of the sandboxed CLIs: the proxy's filter refuses a connection with
# ``403 Filtered`` (Node/undici wraps it as ``ERR_PROXY_TUNNEL: 403 Filtered``; Tinyproxy itself logs
# "Proxying refused"). ``ERR_PROXY_TUNNEL`` alone covers every failed tunnel — a filter refusal as well as
# the proxy failing to reach a host its filter let through (e.g. ``500 Unable to connect``).
_PROXY_REFUSAL_RE = re.compile(r"403\s++Filtered|Proxying refused", re.IGNORECASE)
_PROXY_TUNNEL_RE = re.compile(r"ERR_PROXY_TUNNEL", re.IGNORECASE)
# A recognised non-403 tunnel status (e.g. ``500 Unable to connect``): the filter let the host through and the
# proxy failed to reach it. A bare ``ERR_PROXY_TUNNEL`` or another 4xx status does not prove that.
_PROXY_TUNNEL_LET_THROUGH_RE = re.compile(r"ERR_PROXY_TUNNEL[^\n]*?\b5\d\d\b", re.IGNORECASE)


def mentions_proxy_refusal(text: str) -> bool:
    """Whether an error text shows a connection the egress proxy refused by its filter (not a tunnel failure)."""
    return bool(text) and _PROXY_REFUSAL_RE.search(text) is not None


def mentions_proxy_tunnel_failure(text: str) -> bool:
    """Whether an error text shows a failed proxy tunnel that was not refused by the filter."""
    return bool(text) and not mentions_proxy_refusal(text) and _PROXY_TUNNEL_RE.search(text) is not None


def proxy_refusal_hint(host: str = "", profile: ProxyProfile = AGENT_PROFILE, *, kubernetes: bool = False) -> str:
    """The hint a ``403 Filtered`` refusal needs (ADR 0051, amendment 2026-12-10): the host, and the one setting
    that controls the allowlist in the current runtime with the step that applies it — on Kubernetes the steps
    chart value and ``helm upgrade`` (which restarts the proxy), elsewhere the env variable and
    ``fabrikant egress start`` (which replaces the proxy). Both proxies render their filter at start.

    ``host`` is named only when it can be the refused one: a host on the profile's built-in allowlist is always
    let through, so then something else was refused and the hint names no host."""
    host = host.strip().lower()
    setting, apply = allowlist_setting(profile, kubernetes=kubernetes)
    if host and not _covered(host, profile.builtin_allowlist):
        return t("egress.proxy_filtered_host", host=host, setting=setting, apply=apply)
    return t("egress.proxy_filtered", setting=setting, apply=apply)


def proxy_tunnel_hint(
    host: str = "",
    profile: ProxyProfile = AGENT_PROFILE,
    *,
    kubernetes: bool = False,
    filter_let_through: bool = True,
) -> str:
    """The hint a failed proxy tunnel needs.

    With ``filter_let_through`` (e.g. ``500 Unable to connect``) the proxy accepted the host but could not
    reach it — the host is down, its name does not resolve, or it has a private address. For a private
    address on Kubernetes, only the agent proxy's chart value ``egressProxy.privateHosts`` applies (the chat
    proxy has no such NetworkPolicy rule, so it gets the generic text); elsewhere no chart value is named.

    Without it (a bare ``ERR_PROXY_TUNNEL`` or another status such as a 403 for a port outside the proxy's
    allowed list) the cause is unknown: the error does not say whether the filter refused the host or the
    connection failed, so the hint names no cause."""
    host = host.strip().lower()
    if not filter_let_through:
        return t("egress.proxy_tunnel_unknown_host", host=host) if host else t("egress.proxy_tunnel_unknown")
    text = t("egress.proxy_tunnel_host", host=host) if host else t("egress.proxy_tunnel")
    private = (
        t("egress.proxy_tunnel_private_kubernetes")
        if kubernetes and profile is AGENT_PROFILE
        else t("egress.proxy_tunnel_private")
    )
    return f"{text} {private}"


def annotate_proxy_refusal(
    text: str, host: str = "", profile: ProxyProfile = AGENT_PROFILE, *, kubernetes: bool = False
) -> str:
    """Error text that shows a proxy-refused connection → the text plus :func:`proxy_refusal_hint`; a failed
    proxy tunnel → the text plus :func:`proxy_tunnel_hint`. Other texts pass through unchanged."""
    if mentions_proxy_refusal(text):
        return f"{text}\n{proxy_refusal_hint(host, profile, kubernetes=kubernetes)}"
    if mentions_proxy_tunnel_failure(text):
        let_through = _PROXY_TUNNEL_LET_THROUGH_RE.search(text) is not None
        return f"{text}\n{proxy_tunnel_hint(host, profile, kubernetes=kubernetes, filter_let_through=let_through)}"
    return text


# ------------------------------------------------------------- proxy config
# Filter patterns are POSIX ERE. Tinyproxy 1.11.0 knows `FilterExtended Yes` for this
# (`FilterType ere` was added later and fails there with "Syntax error").
FILTER_TYPE_LINE = "FilterExtended Yes"


def _filter_pattern(domain: str) -> str:
    """Tinyproxy filter pattern (ERE, exact + subdomains, without suffix overlap:
    `github.com` must NOT match `github.com.attacker.net`). Tinyproxy does
    substring matching → anchor both ends."""
    esc = re.sub(r"([.*+?^${}()|\\])", r"\\\1", domain)
    return f"^([a-z0-9-]+\\.)*{esc}$"


def render_filter_file(cfg: EgressConfig) -> str:
    """Tinyproxy filter FILE (one ERE per line). `Filter` in the config points
    to this file — an inline `Filter "domain"` would be a (wrong) file path."""
    return "\n".join(_filter_pattern(h) for h in cfg.allowlist) + "\n"


def render_proxy_config(
    cfg: EgressConfig, *, log_file: str | None = LOG_PATH, client_subnets: tuple[str, ...] | None = None
) -> str:
    """Tinyproxy config. Default deny = `FilterDefaultDeny Yes` + filter file
    (without both, Tinyproxy would allow EVERYTHING). `FilterExtended Yes` is mandatory:
    Tinyproxy's default is BRE, where `(`, `)` and `+` are literals — the patterns
    from `_filter_pattern` would match no host, everything would be blocked. `Allow`
    restricts the *clients* to the pinned bridge subnets.

    On Kubernetes (ADR 0075) there are no pinned subnets and the log goes to stdout:
    ``log_file=None``, ``client_subnets=()`` (a NetworkPolicy restricts the clients there).
    ``MaxClients`` comes from ``cfg.max_clients`` (``MAX_CLIENTS_VAR`` / the steps chart's
    ``egressProxy.maxClients``), ``Timeout`` from ``cfg.idle_timeout`` (``IDLE_TIMEOUT_VAR`` /
    ``egressProxy.idleTimeout``). With ``cfg.https_only`` only ``ConnectPort 443`` is emitted (no CONNECT tunnel to
    port 80; tinyproxy itself still forwards absolute-form plain HTTP)."""
    subnets = cfg.client_subnets if client_subnets is None else client_subnets
    lines = [
        f"Port {PROXY_PORT_IN_CONTAINER}",
        "Listen 0.0.0.0",
        f"Timeout {cfg.idle_timeout}",
        *([f'LogFile "{log_file}"'] if log_file else []),
        f"MaxClients {cfg.max_clients}",
        "ConnectPort 443",
        *([] if cfg.https_only else ["ConnectPort 80"]),
        *(f"ConnectPort {port}" for port in cfg.connect_ports),
    ]
    if subnets:
        lines += ["", t("egress.clients_only_the_pinned_bridge"), *(f"Allow {subnet}" for subnet in subnets)]
    lines += [
        "",
        t("egress.default_deny_only_domains_from"),
        f'Filter "{FILTER_PATH}"',
        FILTER_TYPE_LINE,
        "FilterDefaultDeny Yes",
    ]
    return "\n".join(lines) + "\n"


def write_proxy_config(cfg: EgressConfig) -> tuple[Path, Path, Path]:
    """Write (tinyproxy.conf, filter.txt, log dir) — all 0600/0700 owned by the host user.

    The proxy container runs as the same uid:gid (`start`), without capabilities: it reads
    config/filter and writes the log as owner. (As root without `CAP_DAC_OVERRIDE` it
    could not enter the 0700 directory — the log would stay silently empty; and an
    unreadable filter + default deny silently blocks everything. Both observed with a real proxy.)
    The log file is created beforehand so fabrikant can read it as well."""
    cfg.conf_dir.mkdir(parents=True, exist_ok=True)
    conf = cfg.conf_dir / "tinyproxy.conf"
    conf.write_text(render_proxy_config(cfg))
    conf.chmod(0o600)
    flt = cfg.conf_dir / FILTER_NAME
    flt.write_text(render_filter_file(cfg))
    flt.chmod(0o600)
    log_dir = cfg.conf_dir / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o700)
    (log_dir / LOG_NAME).touch(mode=0o600)
    return conf, flt, log_dir


# ------------------------------------------------------------- Docker
def _docker(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=DOCKER_TIMEOUT)
    except FileNotFoundError:
        raise RuntimeError(t("egress.docker_not_found_the_egress")) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"docker {args[0]} timed out after {DOCKER_TIMEOUT}s") from None


def _docker_rootless() -> bool:
    """Does the Docker daemon run rootless? (`docker info` → SecurityOptions `name=rootless`).

    Error (no docker, timeout) → False: then rootful behavior applies."""
    try:
        p = subprocess.run(
            ["docker", "info", "--format", "{{json .SecurityOptions}}"],
            capture_output=True,
            text=True,
            timeout=DOCKER_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and "name=rootless" in p.stdout


def proxy_user(rootless: bool | None = None) -> str:
    """`-u` for the proxy container: it must be able to read or write its mounts (config/filter `0600`, log folder `0700`,
    owner = host user).

    rootful: host uid:gid (inside the container = same user). rootless: `0:0` — in the user namespace of the
    rootless daemon container root IS the host user; any other uid would land on a subuid without
    access to the mounts. Without capabilities (`--cap-drop ALL`) this root has no special rights."""
    if rootless is None:
        rootless = _docker_rootless()
    return "0:0" if rootless else f"{os.getuid()}:{os.getgid()}"


def _network_mismatch_message(
    name: str, *, is_internal: str, internal: bool, subnets: list[str], subnet: str, subnet_var: str
) -> str:
    """Explain why an existing network was refused, naming `subnet_var` only when it can fix the subnet."""
    if (is_internal == "true") != internal:
        return t(
            "egress.network_exists_with_a_different",
            name=name,
            is_internal=is_internal,
            subnets=subnets,
            v4=str(internal).lower(),
            subnet=subnet,
        )
    existing = ", ".join(subnets)
    if not subnets:
        return t("egress.network_exists_without_a_subnet", name=name, subnet=subnet)
    if len(subnets) == 1:
        return t(
            "egress.network_exists_with_a_different_subnet",
            name=name,
            existing=existing,
            subnet=subnet,
            var=subnet_var,
            value=existing,
        )
    return t(
        "egress.network_exists_with_other_subnets",
        name=name,
        existing=existing,
        subnet=subnet,
        var=subnet_var,
    )


def _ensure_network(name: str, subnet: str, *, internal: bool, subnet_var: str) -> None:
    """Create a network; if it already exists, it MUST match subnet and `internal` —
    otherwise the isolation (or the `Allow` lines) would rest on a foreign network.
    ``subnet_var`` names the setting that selects ``subnet`` for this network."""
    flags = ["--internal"] if internal else []
    r = _docker("network", "create", *flags, "--subnet", subnet, name)
    if r.returncode == 0:
        return
    if "already exists" not in r.stderr:
        raise RuntimeError(f"docker network create {name} failed: {r.stderr.strip()}")
    r = _docker("network", "inspect", "-f", "{{.Internal}} {{range .IPAM.Config}}{{.Subnet}} {{end}}", name)
    if r.returncode != 0:
        raise RuntimeError(f"docker network inspect {name} failed: {r.stderr.strip()}")
    is_internal, *subnets = r.stdout.split()
    if (is_internal == "true") != internal or subnet not in subnets:
        raise RuntimeError(
            _network_mismatch_message(
                name, is_internal=is_internal, internal=internal, subnets=subnets, subnet=subnet, subnet_var=subnet_var
            )
        )


def ensure_networks(cfg: EgressConfig) -> None:
    """Create or check `fabrikant-egress` (bridge) + `fabrikant-sandbox` (internal).
    Subnets are PINNED — the `Allow` lines in the proxy config reference
    exactly these values (without a pin Docker allocates from the default pool, and
    rendered `Allow` lines would never hit the real container IPs)."""
    _ensure_network(
        cfg.profile.egress_net,
        cfg.egress_subnet,
        internal=False,
        subnet_var=cfg.profile.egress_subnet_var,
    )
    _ensure_network(
        cfg.profile.sandbox_net,
        cfg.sandbox_subnet,
        internal=True,
        subnet_var=cfg.profile.sandbox_subnet_var,
    )


def start(cfg: EgressConfig) -> str:
    """Start the proxy container (replace an existing one) → container name."""
    ensure_networks(cfg)
    conf, flt, log_dir = write_proxy_config(cfg)
    name, sandbox_net = cfg.profile.container, cfg.profile.sandbox_net
    _docker("rm", "-f", name)  # idempotent
    hosts = ["--add-host", f"host.docker.internal:{cfg.host_gateway_ip}"] if cfg.profile.host_gateway else []
    r = _docker(
        "run",
        "-d",
        "--name",
        name,
        "--restart",
        "unless-stopped",
        # The proxy processes untrusted traffic: same hardening as the agent containers;
        # runs as host user (reads/writes its mounts as owner), without capabilities.
        "-u",
        proxy_user(),
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:size=16m",  # nosec B108 # tmpfs in the proxy container, not the host /tmp
        "--memory",
        PROXY_MEMORY,
        "--pids-limit",
        str(PROXY_PIDS_LIMIT),
        "--network",
        cfg.profile.egress_net,
        *hosts,
        "-p",
        f"127.0.0.1:{cfg.port}:{PROXY_PORT_IN_CONTAINER}",  # NOSONAR # publishes proxy port on loopback
        "-v",
        f"{conf}:{CONF_PATH}:ro",
        "-v",
        f"{flt}:{FILTER_PATH}:ro",
        "-v",
        f"{log_dir}:/log",
        cfg.image,
    )
    if r.returncode != 0:
        raise RuntimeError(f"docker run {name} failed: {r.stderr.strip()}")
    # Second network afterwards (`docker run` takes only one --network): the proxy also listens in the sandbox network.
    r = _docker("network", "connect", sandbox_net, name)
    if r.returncode != 0:
        _docker("rm", "-f", name)
        raise RuntimeError(f"docker network connect {sandbox_net} failed: {r.stderr.strip()}")
    _wait_ready(cfg)
    return name


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):  # NOSONAR # loopback readiness probe
            return True
    except OSError:
        return False


def _wait_ready(cfg: EgressConfig) -> None:
    """Health check after `docker run -d`: container runs AND the proxy port answers.

    Otherwise fail loudly (with container log) and remove the container — a dead proxy must not
    silently count as "egress active"."""
    deadline = time.monotonic() + READY_TIMEOUT
    while True:
        if not is_running(cfg.profile):
            break
        if _port_open(cfg.port):
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(READY_POLL_INTERVAL)
    name = cfg.profile.container
    logs = _docker("logs", "--tail", "20", name)
    detail = (logs.stdout + logs.stderr).strip()
    _docker("rm", "-f", name)
    raise RuntimeError(t("egress.not_reachable_on_127_0", v1=name, v2=cfg.port, v3=detail or t("egress.no_log")))


def stop(profile: ProxyProfile = AGENT_PROFILE) -> None:
    _docker("rm", "-f", profile.container)  # idempotent


def is_running(profile: ProxyProfile = AGENT_PROFILE) -> bool:
    r = _docker("inspect", "-f", "{{.State.Running}}", profile.container)
    return r.returncode == 0 and r.stdout.strip() == "true"


class EgressProxyError(RuntimeError):
    """The local egress proxy is down and could not be ensured (step failure class ``environment``)."""

    failure_kind = FailureKind.ENVIRONMENT


@dataclass(frozen=True)
class ProxyState:
    """Cheap local health snapshot of one egress proxy: container state and published port."""

    profile: str
    container: str
    port: int
    running: bool
    port_open: bool
    error: str = ""

    @property
    def healthy(self) -> bool:
        return self.running and self.port_open and not self.error

    def to_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "container": self.container,
            "port": self.port,
            "running": self.running,
            "port_open": self.port_open,
            "ok": self.healthy,
            "error": self.error,
        }


def proxy_state(profile: ProxyProfile = AGENT_PROFILE, env: Mapping[str, str] | None = None) -> ProxyState:
    """Cheap check: is ``profile``'s proxy container running and does its loopback port answer?"""
    env = os.environ if env is None else env
    try:
        port = _configured_port(env, profile)
    except RuntimeError as e:
        return ProxyState(profile.name, profile.container, 0, False, False, str(e))
    error = ""
    try:
        running = is_running(profile)
    except RuntimeError as e:
        running, error = False, str(e)
    port_open = False if error else _port_open(port)
    return ProxyState(profile.name, profile.container, port, running, port_open, error)


def local_proxy_profiles(env: Mapping[str, str] | None = None) -> list[ProxyProfile]:
    """Profiles that use fabrikant's own local proxy: the agent proxy and, when configured, the chat proxy —
    each only when the operator did not configure a network or proxy URL of their own."""
    profiles = [AGENT_PROFILE] + ([CHAT_PROFILE] if chat_proxy_wanted(env) else [])
    return [profile for profile in profiles if uses_local_proxy(profile, env)]


def proxy_states(env: Mapping[str, str] | None = None) -> dict[str, ProxyState]:
    """Local proxy states by profile, skipping proxies replaced by operator network/proxy settings."""
    return {profile.name: proxy_state(profile, env) for profile in local_proxy_profiles(env)}


def health(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Health payload of the local egress proxies (``/api/health``): ``ok`` only when all answer."""
    states = proxy_states(env)
    ok = all(state.healthy for state in states.values())
    return {"ok": ok, "degraded": not ok, "proxies": {name: state.to_dict() for name, state in states.items()}}


def _proxy_lock(profile: ProxyProfile):
    """Per-profile cross-process lock around ensure_running's re-check and start (CLI and dispatcher are
    separate processes)."""
    return locked(config.STATE_DIR / "egress-locks" / profile.name)


def _wait_for_answer(profile: ProxyProfile, env: Mapping[str, str]) -> ProxyState:
    """Poll a running container's port for a short grace period; return the latest state."""
    deadline = time.monotonic() + ANSWER_GRACE_TIMEOUT
    while True:
        state = proxy_state(profile, env)
        if state.healthy or not state.running or state.error or time.monotonic() >= deadline:
            return state
        time.sleep(READY_POLL_INTERVAL)


def ensure_running(profile: ProxyProfile = AGENT_PROFILE, env: Mapping[str, str] | None = None) -> str:
    """Make sure ``profile``'s proxy is running and answers; never recreate a running one.

    Returns ``"running"`` when the proxy is healthy, ``"started"`` after one start attempt. Otherwise
    raises :class:`EgressProxyError` with a clear cause (the step fails ``environment``). A running
    container's port gets a short grace period to answer; check-then-start is serialised per profile by
    a file lock so concurrent sandboxed steps cannot remove each other's freshly started proxy."""
    env = os.environ if env is None else env
    state = proxy_state(profile, env)
    if state.healthy:
        return "running"
    waited = state.running
    if waited:
        state = _wait_for_answer(profile, env)
        if state.healthy:
            return "running"
    with _proxy_lock(profile):
        state = proxy_state(profile, env)
        if state.healthy:
            return "running"
        if state.running:
            if not waited:
                state = _wait_for_answer(profile, env)
                if state.healthy:
                    return "running"
            if state.running:
                raise EgressProxyError(
                    t(
                        "egress.proxy_not_answering",
                        v1=profile.container,
                        v2=state.port,
                        v3=state.error or "port closed",
                    )
                )
        try:
            start(EgressConfig.from_env(env=env, profile=profile))
        except (RuntimeError, OSError) as e:
            raise EgressProxyError(t("egress.proxy_not_running", v1=profile.container, v2=e)) from e
    return "started"


def ensure_sandbox_proxy(profile: ProxyProfile = AGENT_PROFILE) -> None:
    """Preflight before a sandboxed execution: ensure ``profile``'s proxy on local Docker/Podman.

    No-op while the sandbox is off, for Kubernetes (its step chart manages the proxy), or when the operator
    configured their own sandbox network or proxy URL (:func:`uses_local_proxy`). Raises
    :class:`EgressProxyError` when the proxy is down and cannot be started."""
    from . import sandbox  # local: sandbox imports egress
    from .execution.registry import configured_runtime

    if sandbox.sandbox_enabled() and configured_runtime() in LOCAL_RUNTIMES and uses_local_proxy(profile):
        ensure_running(profile)


def _filter_patterns(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.strip()}


def _running_filter_path(cfg: EgressConfig) -> Path | None:
    """Host path of the filter file mounted into the running proxy container (Docker's own mount record),
    or ``None`` if the container has no such mount / cannot be inspected."""
    r = _docker(
        "inspect",
        "-f",
        f'{{{{range .Mounts}}}}{{{{if eq .Destination "{FILTER_PATH}"}}}}{{{{.Source}}}}{{{{end}}}}{{{{end}}}}',
        cfg.profile.container,
    )
    src = r.stdout.strip()
    return Path(src) if r.returncode == 0 and src else None


def _read_filter(path: Path) -> set[str] | None:
    try:
        return _filter_patterns(path.read_text())
    except OSError:
        return None


def running_filter(cfg: EgressConfig) -> set[str] | None:
    """Filter patterns the running proxy was started with (its mounted filter file), or ``None`` if unreadable."""
    path = _running_filter_path(cfg)
    return None if path is None else _read_filter(path)


def status(profile: ProxyProfile = AGENT_PROFILE) -> str:
    """Human-readable status (CLI `fabrikant egress status`).

    Reports the filter the running proxy actually reads (its mounted filter file), not the current
    configuration, and calls out when the two differ."""
    if not is_running(profile):
        return t("egress.is_not_running_fabrikant_egress", v1=profile.container)
    cfg = EgressConfig.from_env(profile=profile)
    path = _running_filter_path(cfg)
    running = None if path is None else _read_filter(path)
    if running is None:
        return t(
            "egress.running_filter_unreadable",
            v1=profile.container,
            v2=cfg.port,
            v3=profile.egress_net,
            v4=profile.sandbox_net,
            v5=path if path is not None else FILTER_PATH,
            v6=len(cfg.allowlist),
        )
    text = t(
        "egress.running_on_127_0_0",
        v1=profile.container,
        v2=cfg.port,
        v3=profile.egress_net,
        v4=profile.sandbox_net,
        v5=len(running),
    )
    if running != _filter_patterns(render_filter_file(cfg)):
        text += "\n" + t(
            "egress.running_filter_differs",
            v1=len(cfg.allowlist),
            v2=len(running),
        )
    return text


def chat_proxy_wanted(env: Mapping[str, str] | None = None) -> bool:
    """Whether the chat copilot's proxy belongs to this deployment (`FABRIKANT_CHAT_MCP_URL` is set)."""
    return bool(chat_mcp_host(env))


# ------------------------------------------------------------- Denied-Log
def _clean_target(raw: str) -> str:
    """The target comes from the agent (untrusted): control characters removed, length limited — before it
    lands in alerts/triage prompts."""
    return _CTRL_RE.sub("", raw)[:_MAX_TARGET_LEN]


def parse_denied(lines: list[str]) -> list[DeniedEvent]:
    """Tinyproxy log lines → denied events (other lines are ignored).

    The source IP is assigned best effort via the file descriptor (last
    request line before the "refused" line); with heavily interleaved lines it may be missing."""
    out: list[DeniedEvent] = []
    fd_source: dict[str, str] = {}
    last_fd = ""
    for line in lines:
        if m := _CONNECT_RE.match(line):
            fd_source[m.group(2)] = m.group(3)
        elif m := _REQUEST_RE.match(line):
            last_fd = m.group(1)
        elif m := _REFUSED_RE.match(line):
            out.append(DeniedEvent(ts=m.group(1), source=fd_source.get(last_fd, ""), target=_clean_target(m.group(2))))
    return out


def _read_offset(state_file: Path) -> int:
    try:
        return max(0, int(state_file.read_text().strip() or 0))
    except (OSError, ValueError):
        return 0


def collect_denied(log_path: Path, state_file: Path, max_events: int = 50) -> list[DeniedEvent]:
    """New denied events since the last reconciliation (byte offset in `state_file`), deduplicated
    per (source IP, target) within the reconciliation. Without a log file: empty.

    Only complete lines are consumed (a half-written line stays for the
    next reconciliation). An unreadable log is an error (OSError), not a silent
    "nothing happened"."""
    offset = _read_offset(state_file)
    events: list[DeniedEvent] = []
    if log_path.is_file():
        if log_path.stat().st_size < offset:  # log rotated/trimmed
            offset = 0
        with log_path.open("rb") as f:
            f.seek(offset)
            data = f.read()
        complete = data[: data.rfind(b"\n") + 1]
        offset += len(complete)
        events = parse_denied(complete.decode(errors="replace").splitlines())
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(str(offset))
    tmp.replace(state_file)
    seen: set[tuple[str, str]] = set()
    deduped: list[DeniedEvent] = []
    for e in events:
        key = (e.source, e.target)
        if key not in seen:
            seen.add(key)
            deduped.append(e)
    return deduped[-max_events:]


# ------------------------------------------------------------- Metrics
# Per-host egress requests for `/api/metrics`, parsed from the proxy log: proxied
# (allowed) requests and refusals. No byte counts: the tinyproxy log has no transfer
# sizes (ADR 0088).


CONNECTION_SECONDS_BUCKETS = (0.1, 0.5, 1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0)


def connection_seconds_histogram() -> metrics.Histogram:
    """An empty ``fabrikant_egress_connection_seconds`` histogram (one per parsed log, merged across logs)."""
    return metrics.Histogram(
        "fabrikant_egress_connection_seconds",
        "Egress proxy connection lifetimes (accept to close, paired by file descriptor)",
        [],
        CONNECTION_SECONDS_BUCKETS,
    )


@dataclass
class EgressCounts:
    """Per-host egress counts and connection-lifecycle data parsed from proxy log lines."""

    requests: dict[str, int] = field(default_factory=dict)
    denied: dict[str, int] = field(default_factory=dict)
    max_clients_refused: int = 0
    idle_timeouts: int = 0
    # Lifetimes are binned on parse (O(buckets) per log, not one float per connection).
    connection_seconds: metrics.Histogram = field(default_factory=connection_seconds_histogram)

    def add(self, other: EgressCounts) -> None:
        """Adds ``other`` (e.g. the second proxy's log) into this one."""
        for host, n in other.requests.items():
            self.requests[host] = self.requests.get(host, 0) + n
        for host, n in other.denied.items():
            self.denied[host] = self.denied.get(host, 0) + n
        self.max_clients_refused += other.max_clients_refused
        self.idle_timeouts += other.idle_timeouts
        self.connection_seconds.merge(other.connection_seconds)


# Connection lifecycle (tinyproxy 1.11 log): "Connect (file descriptor N)" opens, "Closed connection between
# local client (fd:N)" closes; fds are reused, so a new Connect on an open fd replaces the unpaired one.
# The stamp is "Mon DD HH:MM:SS.mmm" without a year. Parsed with an explicit month map, not `strptime`:
# locale-independent, cheap on every re-parse, and a malformed stamp just leaves the line unpaired.
_LOG_STAMP_RE = re.compile(r"^\S++\s++([A-Za-z]{3}) (\d{1,2}) (\d{1,2}):(\d{1,2}):(\d{1,2})\.(\d{1,3}) \[\d+\]: (.*)")
_LIFECYCLE_CONNECT_RE = re.compile(r"^Connect \(file descriptor (\d+)\):")
_LIFECYCLE_CLOSE_RE = re.compile(r"^Closed connection between local client \(fd:(\d+)\)")
_IDLE_TIMEOUT_MARK = "Idle Timeout"
_MAX_CLIENTS_MARK = "Maximum number of connections reached"
_PROXY_START_MARK = "Initializing tinyproxy"  # a restart: fds of the previous process never close
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# Leap-year layout (Feb 29 is valid): a connection spanning the end of February of a non-leap year is
# over-counted by one day, the price of a year-less stamp.
_MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_MONTH_START_DAY = {m: sum(_MONTH_DAYS[:i]) for i, m in enumerate(_MONTHS)}
_MONTH_LEN = dict(zip(_MONTHS, _MONTH_DAYS, strict=True))
_MS_PER_DAY = 86_400_000
_MS_PER_YEAR = sum(_MONTH_DAYS) * _MS_PER_DAY
# Only a Dec→Jan wrap makes a close stamp more than half a year "earlier" than its accept; smaller negative
# deltas (NTP step back, out-of-order lines) are dropped instead of inflating the histogram by a year.
_YEAR_WRAP_THRESHOLD_MS = -(_MS_PER_YEAR // 2)


def _stamp_ms(month: str, day: str, hh: str, mm: str, ss: str, frac: str) -> int | None:
    """Milliseconds since Jan 1 00:00 (leap-year layout) for a log stamp, ``None`` if it is not a real time."""
    month = month.capitalize()
    d, h, m, sec = int(day), int(hh), int(mm), int(ss)
    if month not in _MONTH_LEN or not 1 <= d <= _MONTH_LEN[month] or h > 23 or m > 59 or sec > 59:
        return None
    ms = int(frac.ljust(3, "0"))
    return (((_MONTH_START_DAY[month] + d - 1) * 24 + h) * 60 + m) * 60_000 + sec * 1000 + ms


def _lifetime_ms(start: int, end: int) -> int | None:
    """``end - start`` with a Dec→Jan year wrap; ``None`` for any other negative delta."""
    delta = end - start
    if delta >= 0:
        return delta
    return delta + _MS_PER_YEAR if delta < _YEAR_WRAP_THRESHOLD_MS else None


def _parse_lifecycle(line: str, open_fds: dict[str, int], counts: EgressCounts) -> None:
    """Feeds one log line into the connection-lifecycle state (``open_fds``: fd → accept time in ms)."""
    if not (m := _LOG_STAMP_RE.match(line)):
        return
    message = m.group(7)
    if _MAX_CLIENTS_MARK in message:
        counts.max_clients_refused += 1
    elif _IDLE_TIMEOUT_MARK in message:
        counts.idle_timeouts += 1
    elif _PROXY_START_MARK in message:
        open_fds.clear()
    elif opened := _LIFECYCLE_CONNECT_RE.match(message):
        fd = opened.group(1)
        open_fds.pop(fd, None)  # fd reuse: the unpaired previous accept is stale
        if (ms := _stamp_ms(*m.groups()[:6])) is not None:
            open_fds[fd] = ms
    elif closed := _LIFECYCLE_CLOSE_RE.match(message):
        start = open_fds.pop(closed.group(1), None)
        end = _stamp_ms(*m.groups()[:6])
        if start is not None and end is not None and (lifetime := _lifetime_ms(start, end)) is not None:
            counts.connection_seconds.observe(lifetime / 1000)


def _request_host(target: str) -> str:
    """Host of a proxied request target (`example.org:443` or `http://host/path`); ``""`` if none.

    The target comes from the agent (untrusted): cleaned like denied targets."""
    if "://" in target:
        host = urlsplit(target).hostname or ""
    else:
        host = target.split("/", 1)[0]
        if host.count(":") == 1 and host.rsplit(":", 1)[1].isdigit():
            host = host.rsplit(":", 1)[0]
    return _clean_target(host.lower())


def parse_egress_counts(lines: Iterable[str]) -> EgressCounts:
    """Proxy log lines → per-host proxied-request and denied counts plus connection-lifecycle data
    (MaxClients refusals, idle-timeout closes, paired connection lifetimes); other lines are ignored.

    A refused CONNECT emits both a ``Request``
    line and a ``Proxying refused`` line, so denied hosts are subtracted from the
    request counts: ``requests`` counts only proxied (allowed) requests, ``denied``
    the refused attempts.
    """
    counts = EgressCounts()
    open_fds: dict[str, int] = {}
    for line in lines:
        _parse_lifecycle(line, open_fds, counts)
        if m := _REQUEST_TARGET_RE.search(line):
            if host := _request_host(m.group(1)):
                counts.requests[host] = counts.requests.get(host, 0) + 1
        elif m := _REFUSED_RE.match(line):
            host = _clean_target(m.group(2).lower())
            counts.denied[host] = counts.denied.get(host, 0) + 1
    for host, n in counts.denied.items():
        remaining = counts.requests.get(host, 0) - n
        if remaining > 0:
            counts.requests[host] = remaining
        else:
            counts.requests.pop(host, None)
    return counts


# The host label comes from untrusted agent traffic: only the first hosts seen by this
# process keep their own series, all further ones are summed as "other". Requests and
# denied hosts have separate quotas, so request hosts cannot crowd out denied hosts
# (the injection signal); each family stays bounded at LIMIT + 1 series.
EGRESS_HOST_LABEL_LIMIT = 100
EGRESS_OTHER_HOST_LABEL = "other"
_request_host_labels: set[str] = set()
_denied_host_labels: set[str] = set()


def _bounded_by_host(counts: Mapping[str, int], labels: set[str]) -> dict[str, int]:
    """`counts` with hosts beyond :data:`EGRESS_HOST_LABEL_LIMIT` summed as "other" (`labels` is the family's quota).

    A host keeps the label it was first given, so its counter never moves to "other"
    later. Not locked: :func:`prometheus_text` serializes the scrapes."""
    out: dict[str, int] = {}
    for host, n in counts.items():
        if host not in labels and len(labels) < EGRESS_HOST_LABEL_LIMIT:
            labels.add(host)
        label = host if host in labels else EGRESS_OTHER_HOST_LABEL
        out[label] = out.get(label, 0) + n
    return out


def render_prometheus(log_paths: Iterable[Path]) -> str:
    """Egress request/denied counters per host plus the connection-lifecycle families over the given proxy
    logs (missing/unreadable logs are skipped)."""
    total = EgressCounts()
    for path in log_paths:
        try:
            if not path.is_file():
                continue
            # One streaming pass: the proxy log can be large, never hold it whole.
            with path.open(errors="replace") as fh:
                found = parse_egress_counts(fh)
        except OSError:
            continue
        total.add(found)
    requests = _bounded_by_host(total.requests, _request_host_labels)
    denied = _bounded_by_host(total.denied, _denied_host_labels)
    return "\n".join(
        [
            metrics.render_samples(
                "fabrikant_egress_requests_total",
                "Egress proxy requests proxied per host (allowed only, refused counted separately)",
                "counter",
                ["host"],
                [((h,), n) for h, n in sorted(requests.items())],
            ),
            metrics.render_samples(
                "fabrikant_egress_denied_total",
                "Egress proxy requests refused by the allowlist per host",
                "counter",
                ["host"],
                [((h,), n) for h, n in sorted(denied.items())],
            ),
            metrics.render_samples(
                "fabrikant_egress_max_clients_refused_total",
                "Egress proxy refusals because MaxClients connections were open",
                "counter",
                [],
                [((), total.max_clients_refused)],
            ),
            metrics.render_samples(
                "fabrikant_egress_idle_timeouts_total",
                "Egress proxy connections closed by the idle timeout",
                "counter",
                [],
                [((), total.idle_timeouts)],
            ),
            total.connection_seconds.render(),
        ]
    )


def _default_log_paths() -> list[Path]:
    """The proxy log paths of both profiles (agent + chat) in the current deployment.

    Built directly from ``config.STATE_DIR`` — deliberately not via
    :meth:`EgressConfig.from_env`, whose env validation must not be able to
    fail a ``/api/metrics`` scrape."""
    return [config.STATE_DIR / p.conf_subdir / "log" / LOG_NAME for p in (AGENT_PROFILE, CHAT_PROFILE)]


# Scrapes would re-read the whole proxy log every time; a short TTL cache caps the load (like the KPI export).
PROMETHEUS_CACHE_TTL_S = 15.0
_prom_cache: tuple[float, str] | None = None
_prom_lock = threading.Lock()


def reset_prometheus_cache() -> None:
    """Discard the cached egress Prometheus text and host labels (tests, admin hooks)."""
    global _prom_cache
    with _prom_lock:
        _prom_cache = None
        _request_host_labels.clear()
        _denied_host_labels.clear()


def prometheus_text() -> str:
    """Per-host egress counters of both proxies for ``GET /api/metrics`` (cached like the KPI export)."""
    global _prom_cache
    with _prom_lock:
        now = time.monotonic()
        if _prom_cache is None or now - _prom_cache[0] >= PROMETHEUS_CACHE_TTL_S:
            _prom_cache = (now, render_prometheus(_default_log_paths()))
        return _prom_cache[1]
