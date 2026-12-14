"""Egress default-deny — agent internet access only via the allowlist proxy (ADR 0051).

A prompt injection (OWASP ASI01/ASI05) can make the agent process exfiltrate data
(HTTP/DNS tunneling), call arbitrary APIs or read cloud metadata
(`169.254.169.254`). The control is not in the prompt but in the platform:
the agent container is attached to `fabrikant-sandbox` (Docker `internal` — no direct
internet access), and all egress goes through the egress proxy container
(:mod:`fabrikant.egress_proxy`, a stdlib-only default-deny proxy that also counts the
relayed bytes per host for `/api/metrics`) with a default-deny domain filter. Every
denied request is logged and is an injection signal → alert (see `collect_denied`).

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
import subprocess
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import config, metrics
from .i18n import t

# ------------------------------------------------------------- Konstanten
PROXY_CONTAINER = "fabrikant-egress-proxy"
EGRESS_NET = "fabrikant-egress"  # Bridge with internet (the proxy container lives here)
SANDBOX_NET = "fabrikant-sandbox"  # internal: no direct internet access (agent containers)
PROXY_PORT_IN_CONTAINER = 8888
PROXY_MEMORY = "256m"
PROXY_PIDS_LIMIT = 128

# Pinned subnets (fixed at `docker network create --subnet` — the
# rendered `Allow` lines reference exactly these values).
EGRESS_SUBNET = "172.27.0.0/16"  # bridge: host clients via a published port come from this network
SANDBOX_SUBNET = "172.28.0.0/16"  # internal: Agent-Container


# Tinyproxy-Konfiguration (Pfade im Proxy-Container; linuxserver-Bild-Konvention /log).
CONF_PATH = "/etc/tinyproxy/tinyproxy.conf"
FILTER_PATH = "/etc/tinyproxy/filter.txt"
LOG_PATH = "/log/tinyproxy.log"
LOG_NAME = "tinyproxy.log"
# The builtin proxy (`egress_proxy.py`, stdlib-only) runs from this single-file mount inside a bare python
# image — no package installation needed in the proxy container. The log keeps the tinyproxy
# file/line format (see the metrics section below), so the denied-log parsing is unchanged.
PROXY_SCRIPT_PATH = "/egress_proxy.py"
PROXY_SCRIPT_NAME = "egress_proxy.py"

# API hosts of the agent CLIs, named once: the built-in allowlists below and the backends' refusal hints use them.
ANTHROPIC_API_HOST = "api.anthropic.com"  # claude-code / claude
OPENAI_API_HOST = "api.openai.com"  # codex
COPILOT_API_HOST = "api.githubcopilot.com"  # copilot (business/enterprise plans: add their host via the env list)
COPILOT_INDIVIDUAL_API_HOST = "api.individual.githubcopilot.com"
OPENCODE_API_HOST = "opencode.ai"  # opencode's built-in provider (free models)

# Base allowlist (safe minimal default; deployments may extend it).
BUILTIN_ALLOWLIST: tuple[str, ...] = (
    "github.com",  # API, clone, releases (incl. api.github.com as subdomain)
    "models.dev",  # opencode: Model-Metadaten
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

PORT_VAR = "FABRIKANT_EGRESS_PORT"
IMAGE_VAR = "FABRIKANT_EGRESS_IMAGE"
ALLOWLIST_VAR = "FABRIKANT_EGRESS_ALLOWLIST"
ALLOWLIST_FILE_VAR = "FABRIKANT_EGRESS_ALLOWLIST_FILE"
EGRESS_SUBNET_VAR = "FABRIKANT_EGRESS_SUBNET"
SANDBOX_SUBNET_VAR = "FABRIKANT_SANDBOX_SUBNET"
DEFAULT_PORT = 8899
CHAT_PROXY_CONTAINER = "fabrikant-chat-egress-proxy"
CHAT_SANDBOX_NET = "fabrikant-chat-sandbox"  # internal: chat CLI containers only
CHAT_SANDBOX_SUBNET = "172.29.0.0/16"
CHAT_SANDBOX_SUBNET_VAR = "FABRIKANT_CHAT_SANDBOX_SUBNET"
# The chat proxy's own bridge to the outside: the host side of this bridge (its gateway, the first address) is the
# only place besides loopback where the chat MCP listener needs to listen, and only the chat proxy sits on it.
CHAT_EGRESS_NET = "fabrikant-chat-egress"
CHAT_EGRESS_SUBNET = "172.30.0.0/16"
CHAT_EGRESS_SUBNET_VAR = "FABRIKANT_CHAT_EGRESS_SUBNET"
CHAT_PORT_VAR = "FABRIKANT_CHAT_EGRESS_PORT"
CHAT_DEFAULT_PORT = 8898
CHAT_ALLOWLIST_VAR = "FABRIKANT_CHAT_EGRESS_ALLOWLIST"
# Bare python image for the builtin egress proxy (`egress_proxy.py`, stdlib-only, mounted in by `start`).
# A tag, not a digest: no digest is fabricated here — operators who need pinning set `FABRIKANT_EGRESS_IMAGE`
# to a digest-pinned python image (ADR 0051 amendment 2026-12-14; the proxy *code* is fabrikant's own,
# versioned and reviewed with every release, unlike the tinyproxy binary it replaced).
DEFAULT_IMAGE = "python:3.12-slim"
DOCKER_TIMEOUT = 60  # s, per docker call
READY_TIMEOUT = 15.0  # s, how long `start` waits for the proxy port
READY_POLL_INTERVAL = 0.25  # s

# Real Tinyproxy log format (1.11): the source IP is in the "Connect" line, the domain in the
# "refused" line; both are linked via the file descriptor of the "Request" line.
_CONNECT_RE = re.compile(r"^CONNECT\s+(.+?) \[\d+\]: Connect \(file descriptor (\d+)\): (\S+)")
_REQUEST_RE = re.compile(r"^CONNECT\s+.+? \[\d+\]: Request \(file descriptor (\d+)\):")
# A proxied request line: `... Request (file descriptor 5): CONNECT example.org:443 HTTP/1.1`
# or `... GET http://169.254.169.254/ HTTP/1.1` — the per-host egress volume source.
_REQUEST_TARGET_RE = re.compile(r": Request \(file descriptor \d+\): [A-Z]+ (\S+)")
_REFUSED_RE = re.compile(r'^NOTICE\s+(.+?) \[\d+\]: Proxying refused on filtered domain "([^"]*)"')
# The builtin proxy's port refusal (allowed host, disallowed port — `egress_proxy`): a denial like a
# filtered domain, so the request must not be exported as proxied and carries no byte counts.
_REFUSED_PORT_RE = re.compile(r'^NOTICE\s+(.+?) \[\d+\]: Proxying refused on disallowed port for host "([^"]*)"')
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
# TLD-only entries like `com` — those would allow entire TLDs).
_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")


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
    conf_dir: Path = field(default_factory=lambda: config.STATE_DIR / "egress")
    profile: ProxyProfile = AGENT_PROFILE

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, profile: ProxyProfile = AGENT_PROFILE) -> EgressConfig:
        env = os.environ if env is None else env
        raw_port = env.get(profile.port_var, "") or str(profile.port)
        try:
            port = int(raw_port)
        except ValueError:
            raise RuntimeError(t("egress.must_be_a_number_currently", v1=profile.port_var, raw_port=raw_port)) from None
        if not 1 <= port <= 65535:
            raise RuntimeError(t("egress.outside_1_65535_currently", v1=profile.port_var, port=port))
        sandbox_subnet = env.get(profile.sandbox_subnet_var, "") or profile.sandbox_subnet
        cfg = cls(
            port=port,
            image=env.get(IMAGE_VAR, "") or DEFAULT_IMAGE,
            allowlist=tuple(load_allowlist(env, profile)),
            egress_subnet=_validated_subnet(
                profile.egress_subnet_var, env.get(profile.egress_subnet_var, "") or profile.egress_subnet
            ),
            sandbox_subnet=_validated_subnet(profile.sandbox_subnet_var, sandbox_subnet),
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
    return f"http://{profile.container}:{PROXY_PORT_IN_CONTAINER}"


def agent_proxy_url() -> str:
    """`HTTP(S)_PROXY` for agent containers: the proxy container in the sandbox network."""
    return proxy_url(AGENT_PROFILE)


def chat_mcp_host(env: Mapping[str, str] | None = None) -> str:
    """Host of `FABRIKANT_CHAT_MCP_URL` ("" when unset): the chat proxy lets its containers reach it."""
    env = os.environ if env is None else env
    return (urlsplit(env.get(CHAT_MCP_URL_VAR, "").strip()).hostname or "").lower()


def _validated_subnet(var: str, value: str) -> str:
    try:
        return str(ipaddress.ip_network(value.strip(), strict=True))
    except ValueError as e:
        raise RuntimeError(t("egress.is_not_a_valid_cidr", var=var, value=value, e=e)) from None


def normalize_domain(raw: str) -> str:
    """Allowlist entry → validated, lowercase hostname. A `*.`/`.` prefix is
    tolerated (subdomains are included anyway). Raises RuntimeError on invalid entries
    — fail-closed at start instead of silently too wide or ineffective filters."""
    host = raw.strip().lower()
    host = host.removeprefix("*.").removeprefix(".")
    if not _HOST_RE.match(host):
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


# Error texts of the sandboxed CLIs when the proxy refused a connection (Node/undici reports
# ``ERR_PROXY_TUNNEL: 403 Filtered``; Tinyproxy itself logs "Proxying refused").
_PROXY_REFUSAL_RE = re.compile(r"ERR_PROXY_TUNNEL|403\s+Filtered|Proxying refused", re.IGNORECASE)


def mentions_proxy_refusal(text: str) -> bool:
    """Whether an error text shows a connection the egress proxy refused by its filter."""
    return bool(text) and _PROXY_REFUSAL_RE.search(text) is not None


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


def annotate_proxy_refusal(
    text: str, host: str = "", profile: ProxyProfile = AGENT_PROFILE, *, kubernetes: bool = False
) -> str:
    """Error text that shows a proxy-refused connection → the text plus :func:`proxy_refusal_hint`.
    Other texts pass through unchanged."""
    if not mentions_proxy_refusal(text):
        return text
    return f"{text}\n{proxy_refusal_hint(host, profile, kubernetes=kubernetes)}"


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
    """Proxy config (tinyproxy format, read by the builtin proxy in `egress_proxy`). Default deny =
    `FilterDefaultDeny Yes` + filter file (without both, the proxy would allow EVERYTHING — it refuses
    to start without them). The filter patterns are anchored EREs per `_filter_pattern`; the builtin
    proxy derives each allowed domain from its pattern (`egress_proxy.domain_from_filter_pattern`).
    `Allow` restricts the *clients* to the pinned bridge subnets.

    On Kubernetes (ADR 0075) there are no pinned subnets and the log goes to stdout:
    ``log_file=None``, ``client_subnets=()`` (a NetworkPolicy restricts the clients there)."""
    subnets = cfg.client_subnets if client_subnets is None else client_subnets
    lines = [
        f"Port {PROXY_PORT_IN_CONTAINER}",
        "Listen 0.0.0.0",
        "Timeout 600",
        *([f'LogFile "{log_file}"'] if log_file else []),
        "MaxClients 50",
        "ConnectPort 443",
        "ConnectPort 80",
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
    flt = cfg.conf_dir / "filter.txt"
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


def _ensure_network(name: str, subnet: str, *, internal: bool) -> None:
    """Create a network; if it already exists, it MUST match subnet and `internal` —
    otherwise the isolation (or the `Allow` lines) would rest on a foreign network."""
    flags = ["--internal"] if internal else []
    r = _docker("network", "create", *flags, "--subnet", subnet, name)
    if r.returncode == 0:
        return
    if "already exists" not in r.stderr:
        raise RuntimeError(f"docker network create {name} fehlgeschlagen: {r.stderr.strip()}")
    r = _docker("network", "inspect", "-f", "{{.Internal}} {{range .IPAM.Config}}{{.Subnet}} {{end}}", name)
    if r.returncode != 0:
        raise RuntimeError(f"docker network inspect {name} fehlgeschlagen: {r.stderr.strip()}")
    is_internal, *subnets = r.stdout.split()
    if (is_internal == "true") != internal or subnet not in subnets:
        raise RuntimeError(
            t(
                "egress.network_exists_with_a_different",
                name=name,
                is_internal=is_internal,
                subnets=subnets,
                v4=str(internal).lower(),
                subnet=subnet,
            )
        )


def ensure_networks(cfg: EgressConfig) -> None:
    """Create or check `fabrikant-egress` (bridge) + `fabrikant-sandbox` (internal).
    Subnets are PINNED — the `Allow` lines in the proxy config reference
    exactly these values (without a pin Docker allocates from the default pool, and
    rendered `Allow` lines would never hit the real container IPs)."""
    _ensure_network(cfg.profile.egress_net, cfg.egress_subnet, internal=False)
    _ensure_network(cfg.profile.sandbox_net, cfg.sandbox_subnet, internal=True)


def proxy_script_path() -> Path:
    """Path of the builtin proxy script next to this module (single-file mount into the proxy container)."""
    return Path(__file__).with_name(PROXY_SCRIPT_NAME)


def start(cfg: EgressConfig) -> str:
    """Proxy-Container starten (bestehenden ersetzen) → Container-Name."""
    ensure_networks(cfg)
    conf, flt, log_dir = write_proxy_config(cfg)
    script = proxy_script_path()
    if not script.is_file():
        raise RuntimeError(f"egress proxy script missing: {script}")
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
        f"127.0.0.1:{cfg.port}:{PROXY_PORT_IN_CONTAINER}",
        "-v",
        f"{conf}:{CONF_PATH}:ro",
        "-v",
        f"{flt}:{FILTER_PATH}:ro",
        "-v",
        f"{log_dir}:/log",
        "-v",
        f"{script}:{PROXY_SCRIPT_PATH}:ro",
        cfg.image,
        "python3",
        PROXY_SCRIPT_PATH,
        "--config",
        CONF_PATH,
        "--log-file",
        LOG_PATH,
    )
    if r.returncode != 0:
        raise RuntimeError(f"docker run {name} fehlgeschlagen: {r.stderr.strip()}")
    # Second network afterwards (`docker run` takes only one --network): the proxy also listens in the sandbox network.
    r = _docker("network", "connect", sandbox_net, name)
    if r.returncode != 0:
        _docker("rm", "-f", name)
        raise RuntimeError(f"docker network connect {sandbox_net} fehlgeschlagen: {r.stderr.strip()}")
    _wait_ready(cfg)
    return name


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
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


def status(profile: ProxyProfile = AGENT_PROFILE) -> str:
    """Menschenlesbarer Status (CLI `fabrikant egress status`)."""
    if is_running(profile):
        cfg = EgressConfig.from_env(profile=profile)
        return t(
            "egress.running_on_127_0_0",
            v1=profile.container,
            v2=cfg.port,
            v3=profile.egress_net,
            v4=profile.sandbox_net,
            v5=len(cfg.allowlist),
        )
    return t("egress.is_not_running_fabrikant_egress", v1=profile.container)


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
        elif m := _REFUSED_RE.match(line) or _REFUSED_PORT_RE.match(line):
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
        if log_path.stat().st_size < offset:  # Log rotiert/geschnitten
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
# Per-host egress volume for `/api/metrics`, parsed from the proxy log: proxied
# (allowed) requests and refusals from the tinyproxy-format lines, plus the relayed
# byte counts the builtin proxy logs on every established connection's close
# (`Closed connection to host "…": N bytes received, M bytes sent`) — counted in the
# proxy's relay loop, not estimated from request counts (ADR 0083).
_CLOSED_BYTES_RE = re.compile(r': Closed connection to host "([^"]*)": (\d+) bytes received, (\d+) bytes sent')


@dataclass
class EgressCounts:
    """Per-host egress counts parsed from proxy log lines."""

    requests: dict[str, int] = field(default_factory=dict)
    denied: dict[str, int] = field(default_factory=dict)
    bytes_in: dict[str, int] = field(default_factory=dict)  # received from the host (download direction)
    bytes_out: dict[str, int] = field(default_factory=dict)  # sent to the host (upload/request direction)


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
    """Proxy log lines → per-host proxied-request, denied and relayed-byte counts (other lines ignored).

    A refused CONNECT (filtered domain or disallowed port) emits both a ``Request``
    line and a ``Proxying refused`` line, so denied hosts are subtracted from the
    request counts: ``requests`` counts only proxied (allowed) requests, ``denied``
    the refused attempts.
    Byte counts come from the ``Closed connection`` lines the builtin proxy logs
    per established connection; refused hosts never establish one, so they carry
    no byte counts.
    """
    counts = EgressCounts()
    for line in lines:
        if m := _REQUEST_TARGET_RE.search(line):
            if host := _request_host(m.group(1)):
                counts.requests[host] = counts.requests.get(host, 0) + 1
        elif m := _CLOSED_BYTES_RE.search(line):
            host = _clean_target(m.group(1).lower())
            counts.bytes_in[host] = counts.bytes_in.get(host, 0) + int(m.group(2))
            counts.bytes_out[host] = counts.bytes_out.get(host, 0) + int(m.group(3))
        elif m := _REFUSED_RE.match(line) or _REFUSED_PORT_RE.match(line):
            host = _clean_target(m.group(2).lower())
            counts.denied[host] = counts.denied.get(host, 0) + 1
    for host, n in counts.denied.items():
        remaining = counts.requests.get(host, 0) - n
        if remaining > 0:
            counts.requests[host] = remaining
        else:
            counts.requests.pop(host, None)
    return counts


def render_prometheus(log_paths: Iterable[Path]) -> str:
    """Egress request/denied/byte counters per host over the given proxy logs (missing/unreadable logs are skipped)."""
    total = EgressCounts()
    for path in log_paths:
        try:
            lines = path.read_text(errors="replace").splitlines() if path.is_file() else []
        except OSError:
            continue
        found = parse_egress_counts(lines)
        for host, n in found.requests.items():
            total.requests[host] = total.requests.get(host, 0) + n
        for host, n in found.denied.items():
            total.denied[host] = total.denied.get(host, 0) + n
        for host, n in found.bytes_in.items():
            total.bytes_in[host] = total.bytes_in.get(host, 0) + n
        for host, n in found.bytes_out.items():
            total.bytes_out[host] = total.bytes_out.get(host, 0) + n
    byte_samples = [((h, "in"), n) for h, n in total.bytes_in.items()] + [
        ((h, "out"), n) for h, n in total.bytes_out.items()
    ]
    return "\n".join(
        [
            metrics.render_samples(
                "fabrikant_egress_requests_total",
                "Egress proxy requests proxied per host (allowed only, refused counted separately)",
                "counter",
                ["host"],
                [((h,), n) for h, n in sorted(total.requests.items())],
            ),
            metrics.render_samples(
                "fabrikant_egress_denied_total",
                "Egress proxy requests refused by the allowlist per host",
                "counter",
                ["host"],
                [((h,), n) for h, n in sorted(total.denied.items())],
            ),
            metrics.render_samples(
                "fabrikant_egress_bytes_total",
                "Egress proxy bytes relayed per host and direction "
                "(in = received from host, out = sent to host; counted by the proxy)",
                "counter",
                ["host", "direction"],
                sorted(byte_samples),
            ),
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
    """Discard the cached egress Prometheus text (tests, admin hooks)."""
    global _prom_cache
    with _prom_lock:
        _prom_cache = None


def prometheus_text() -> str:
    """Per-host egress counters of both proxies for ``GET /api/metrics`` (cached like the KPI export)."""
    global _prom_cache
    with _prom_lock:
        now = time.monotonic()
        if _prom_cache is None or now - _prom_cache[0] >= PROMETHEUS_CACHE_TTL_S:
            _prom_cache = (now, render_prometheus(_default_log_paths()))
        return _prom_cache[1]
