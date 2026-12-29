"""Egress default-deny (ADR 0051): allowlist, proxy config, Docker orchestration, denied log."""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from fabrikant import egress, sandbox


def test_parse_allowlist_strips_comments_and_dedupes():
    text = "github.com\n# comment\n\napi.github.com\ngithub.com\n  huggingface.co  \n"
    assert egress.parse_allowlist(text) == ["github.com", "api.github.com", "huggingface.co"]


def test_load_allowlist_builtin_plus_env_and_file(tmp_path, monkeypatch):
    f = tmp_path / "allow.txt"
    f.write_text("huggingface.co\n# none\n")
    env = {egress.ALLOWLIST_FILE_VAR: str(f), egress.ALLOWLIST_VAR: "example.org, github.com"}
    hosts = egress.load_allowlist(env)
    assert hosts[: len(egress.BUILTIN_ALLOWLIST)] == list(egress.BUILTIN_ALLOWLIST)
    assert hosts[len(egress.BUILTIN_ALLOWLIST) :] == ["huggingface.co", "example.org"]  # duplicate removed


# ---------------------------------------------------------------- Proxy-Config
def test_render_proxy_config_is_default_deny():
    cfg = egress.EgressConfig(allowlist=("github.com", "example.org"))
    text = egress.render_proxy_config(cfg)
    assert f"Port {egress.PROXY_PORT_IN_CONTAINER}" in text
    # Default-deny semantics: filter FILE + FilterDefaultDeny (without both, Tinyproxy would allow EVERYTHING)
    assert f'Filter "{egress.FILTER_PATH}"' in text
    assert "FilterDefaultDeny Yes" in text
    # Patterns are ERE; without FilterType ere, Tinyproxy uses BRE and blocks everything
    assert egress.FILTER_TYPE_LINE in text.splitlines()
    # An inline filter would be a (wrong) file path; DefaultPort/StartServers are not Tinyproxy directives
    assert 'Filter "github.com"' not in text
    assert "DefaultPort" not in text
    assert "StartServers" not in text
    # Clients: only the pinned subnets (sandbox = agents, egress = host via published port)
    assert "Allow 172.28.0.0/16" in text
    assert "Allow 172.27.0.0/16" in text
    assert "Allow 127.0.0.1" not in text  # useless: published-port connections come from the bridge
    # The metadata endpoint must not be reachable: no Allow, no filter line for it.
    assert "169.254.169.254" not in text


def test_render_proxy_config_max_clients_from_cfg():
    """MaxClients is parameterized (``MAX_CLIENTS_VAR`` / chart ``egressProxy.maxClients``), not hardcoded."""
    default = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",)))
    assert f"MaxClients {egress.DEFAULT_MAX_CLIENTS}" in default
    custom = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",), max_clients=256))
    assert "MaxClients 256" in custom
    assert f"MaxClients {egress.DEFAULT_MAX_CLIENTS}" not in custom


def test_render_proxy_config_idle_timeout_from_cfg():
    """``Timeout`` is parameterized (``IDLE_TIMEOUT_VAR`` / chart ``egressProxy.idleTimeout``); default unchanged."""
    default = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",)))
    assert "Timeout 600" in default
    custom = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",), idle_timeout=120))
    assert "Timeout 120" in custom
    assert "Timeout 600" not in custom


def test_render_proxy_config_https_only_omits_port_80():
    """``https_only`` drops the CONNECT tunnel to port 80: only ``ConnectPort 443`` is rendered; the default keeps both."""
    default = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",)))
    assert "ConnectPort 443" in default and "ConnectPort 80" in default
    secure = egress.render_proxy_config(egress.EgressConfig(allowlist=("example.org",), https_only=True))
    assert "ConnectPort 443" in secure
    assert "ConnectPort 80" not in secure


def test_render_filter_file_anchors_patterns():
    text = egress.render_filter_file(egress.EgressConfig(allowlist=("github.com", "example.org")))
    assert "^([a-z0-9-]+\\.)*github\\.com$" in text
    assert "^([a-z0-9-]+\\.)*example\\.org$" in text
    # No bare domains (Tinyproxy matching is substring → without anchors it would match github.com.attacker.net)
    assert text.count("github") == 1


def test_filter_pattern_semantics():
    import re

    pat = re.compile(egress._filter_pattern("github.com"))
    assert pat.search("github.com")
    assert pat.search("api.github.com")
    assert pat.search("a.b.github.com")
    assert not pat.search("github.com.attacker.net")  # suffix overreach
    assert not pat.search("evilgithub.com")  # prefix overreach


@pytest.mark.skipif(shutil.which("grep") is None, reason="grep missing")
def test_filter_file_matches_with_posix_ere(tmp_path):
    """Patterns against real POSIX ERE (grep -E ≈ regcomp(REG_EXTENDED) in Tinyproxy)."""
    flt = tmp_path / "filter.txt"
    flt.write_text(egress.render_filter_file(egress.EgressConfig(allowlist=("github.com",))))
    hosts = ["github.com", "api.github.com", "github.com.attacker.net", "evilgithub.com"]
    r = subprocess.run(
        ["grep", "-E", "-i", "-f", str(flt)], input="\n".join(hosts) + "\n", capture_output=True, text=True
    )
    assert r.stdout.split() == ["github.com", "api.github.com"]


def test_from_env_reads_port_image_allowlist(monkeypatch):
    monkeypatch.setenv(egress.PORT_VAR, "9911")
    monkeypatch.setenv(egress.IMAGE_VAR, "my/proxy:1")
    monkeypatch.setenv(egress.ALLOWLIST_VAR, "example.org")
    cfg = egress.EgressConfig.from_env()
    assert cfg.port == 9911
    assert cfg.image == "my/proxy:1"
    assert {"example.org", "github.com"} <= set(cfg.allowlist)  # the builtins remain


def test_from_env_invalid_port_raises_cleanly(monkeypatch):
    monkeypatch.setenv(egress.PORT_VAR, "eighteen")
    with pytest.raises(RuntimeError, match=egress.PORT_VAR):
        egress.EgressConfig.from_env()
    monkeypatch.setenv(egress.PORT_VAR, "70000")
    with pytest.raises(RuntimeError, match=egress.PORT_VAR):
        egress.EgressConfig.from_env()


def test_from_env_reads_max_clients(monkeypatch):
    monkeypatch.setenv(egress.MAX_CLIENTS_VAR, "256")
    assert egress.EgressConfig.from_env().max_clients == 256
    monkeypatch.delenv(egress.MAX_CLIENTS_VAR)
    assert egress.EgressConfig.from_env().max_clients == egress.DEFAULT_MAX_CLIENTS


def test_max_clients_validation():
    assert egress.max_clients_from_env({}) == egress.DEFAULT_MAX_CLIENTS
    assert egress.max_clients_from_env({egress.MAX_CLIENTS_VAR: " 256 "}) == 256
    with pytest.raises(RuntimeError, match=egress.MAX_CLIENTS_VAR):
        egress.max_clients_from_env({egress.MAX_CLIENTS_VAR: "many"})
    with pytest.raises(RuntimeError, match=egress.MAX_CLIENTS_VAR):
        egress.max_clients_from_env({egress.MAX_CLIENTS_VAR: "0"})
    with pytest.raises(RuntimeError, match=egress.MAX_CLIENTS_VAR):
        egress.max_clients_from_env({egress.MAX_CLIENTS_VAR: str(egress.MAX_CLIENTS_LIMIT + 1)})


def test_from_env_reads_idle_timeout_for_both_profiles(monkeypatch):
    monkeypatch.setenv(egress.IDLE_TIMEOUT_VAR, "300")
    assert egress.EgressConfig.from_env().idle_timeout == 300
    assert egress.EgressConfig.from_env(profile=egress.CHAT_PROFILE).idle_timeout == 300
    monkeypatch.delenv(egress.IDLE_TIMEOUT_VAR)
    assert egress.EgressConfig.from_env().idle_timeout == egress.DEFAULT_IDLE_TIMEOUT


@pytest.mark.parametrize("raw", ["", "   "])
def test_idle_timeout_empty_or_whitespace_means_default(raw):
    assert egress.idle_timeout_from_env({egress.IDLE_TIMEOUT_VAR: raw}) == egress.DEFAULT_IDLE_TIMEOUT


@pytest.mark.parametrize("raw", ["soon", "1.5", "0", "-1", str(egress.IDLE_TIMEOUT_LIMIT + 1)])
def test_idle_timeout_validation_rejects(raw):
    with pytest.raises(RuntimeError, match=egress.IDLE_TIMEOUT_VAR):
        egress.idle_timeout_from_env({egress.IDLE_TIMEOUT_VAR: raw})


def test_https_only_from_env_and_from_env(monkeypatch):
    """``HTTPS_ONLY_VAR`` is parsed as a boolean: empty/false values mean off, true values on, junk raises."""
    assert egress.https_only_from_env({}) is False
    assert egress.https_only_from_env({egress.HTTPS_ONLY_VAR: " "}) is False
    for raw in ("1", "true", "TRUE", "yes", "on"):
        assert egress.https_only_from_env({egress.HTTPS_ONLY_VAR: raw}) is True
    for raw in ("0", "false", "no", "off"):
        assert egress.https_only_from_env({egress.HTTPS_ONLY_VAR: raw}) is False
    with pytest.raises(RuntimeError, match=egress.HTTPS_ONLY_VAR):
        egress.https_only_from_env({egress.HTTPS_ONLY_VAR: "maybe"})
    monkeypatch.setenv(egress.HTTPS_ONLY_VAR, "true")
    assert egress.EgressConfig.from_env().https_only is True
    assert egress.EgressConfig.from_env(profile=egress.CHAT_PROFILE).https_only is True
    monkeypatch.delenv(egress.HTTPS_ONLY_VAR)
    assert egress.EgressConfig.from_env().https_only is False


def test_idle_timeout_bounds_are_inclusive():
    assert egress.idle_timeout_from_env({egress.IDLE_TIMEOUT_VAR: "1"}) == 1
    limit = str(egress.IDLE_TIMEOUT_LIMIT)
    assert egress.idle_timeout_from_env({egress.IDLE_TIMEOUT_VAR: f" {limit} "}) == egress.IDLE_TIMEOUT_LIMIT


@pytest.mark.parametrize(
    "entry", ["com", "169.254.169.254", "localhost", "a/b.com", "git hub.com", "-x.com", "a[b]c.com", "x.123", ""]
)
def test_normalize_domain_rejects_broad_or_malformed_entries(entry):
    """`com` would allow entire TLDs; IP literals/brackets distort the filter."""
    with pytest.raises(RuntimeError):
        egress.normalize_domain(entry)


def test_normalize_domain_accepts_hosts_and_tolerates_wildcard_prefix():
    assert egress.normalize_domain(" API.GitHub.com ") == "api.github.com"
    assert egress.normalize_domain("*.github.com") == "github.com"
    assert egress.normalize_domain(".github.com") == "github.com"


@pytest.mark.parametrize(
    "entry",
    [
        "a" * 64 + ".com",  # label > 63 chars
        "x-.com",  # trailing hyphen
        ("a" * 63 + ".") * 4 + "com",  # > 253 total chars
        "a\u00e9.com",  # non-ASCII (lower() keeps it out of LDH)
    ],
)
def test_normalize_domain_rejects_label_and_length_edges(entry):
    with pytest.raises(RuntimeError):
        egress.normalize_domain(entry)


def test_load_allowlist_rejects_invalid_env_entry_and_missing_file(tmp_path):
    with pytest.raises(RuntimeError, match="Ungültiger"):
        egress.load_allowlist({egress.ALLOWLIST_VAR: "ok.example,com"})
    with pytest.raises(RuntimeError, match=egress.ALLOWLIST_FILE_VAR):
        egress.load_allowlist({egress.ALLOWLIST_FILE_VAR: str(tmp_path / "missing.txt")})


def test_from_env_validates_subnets():
    with pytest.raises(RuntimeError, match=egress.EGRESS_SUBNET_VAR):
        egress.EgressConfig.from_env({egress.EGRESS_SUBNET_VAR: "10.0.0.0/8\nAllow 0.0.0.0/0"})
    with pytest.raises(RuntimeError, match="überlappen"):
        egress.EgressConfig.from_env(
            {egress.EGRESS_SUBNET_VAR: "10.0.0.0/16", egress.SANDBOX_SUBNET_VAR: "10.0.1.0/24"}
        )


def test_agent_proxy_url_points_at_proxy_container():
    assert egress.EgressConfig().agent_proxy_url == f"http://{egress.PROXY_CONTAINER}:{egress.PROXY_PORT_IN_CONTAINER}"


def test_custom_subnets_flow_into_allow_and_network_create(tmp_path, monkeypatch):
    """Overridden subnets must end up in `Allow` lines AND in `network create
    --subnet` — otherwise the config allows/pins different networks than the
    agent containers actually have."""
    env = {egress.EGRESS_SUBNET_VAR: "10.44.0.0/24", egress.SANDBOX_SUBNET_VAR: "10.45.0.0/24"}
    cfg = egress.EgressConfig.from_env(env)
    assert cfg.client_subnets == ("10.45.0.0/24", "10.44.0.0/24")
    text = egress.render_proxy_config(cfg)
    assert "Allow 10.44.0.0/24" in text and "Allow 10.45.0.0/24" in text
    calls = _capture(monkeypatch)
    egress.ensure_networks(cfg)
    assert calls[0] == ["network", "create", "--subnet", "10.44.0.0/24", egress.EGRESS_NET]
    assert calls[1] == ["network", "create", "--internal", "--subnet", "10.45.0.0/24", egress.SANDBOX_NET]


def test_write_proxy_config_writes_conf_filter_and_logdir(tmp_path):
    cfg = egress.EgressConfig(conf_dir=tmp_path / "egress")
    conf, flt, log_dir = egress.write_proxy_config(cfg)
    assert conf.is_file() and flt.is_file() and log_dir.is_dir()
    assert oct(conf.stat().st_mode & 0o777) == "0o600"
    assert oct(flt.stat().st_mode & 0o777) == "0o600"
    assert oct(log_dir.stat().st_mode & 0o777) == "0o700"
    # Log file created upfront (owner = host user; the proxy runs with the same uid).
    log_file = log_dir / egress.LOG_NAME
    assert log_file.is_file() and oct(log_file.stat().st_mode & 0o777) == "0o600"
    assert "FilterDefaultDeny Yes" in conf.read_text()
    assert "github" in flt.read_text()


def test_log_path_matches_container_mount(tmp_path):
    """The in-container log path must map to `cfg.log_path` (mount
    `{conf_dir}/log:/log`) — otherwise `collect_denied` never finds the file and
    the denied evaluation (injection signal) stays silently dead."""
    cfg = egress.EgressConfig(conf_dir=tmp_path / "egress")
    host_log = cfg.log_path
    container_log = egress.LOG_PATH
    assert container_log == "/log/" + host_log.relative_to(cfg.conf_dir / "log").as_posix()
    egress.write_proxy_config(cfg)
    assert host_log.parent.is_dir(), "log directory must exist before the proxy starts"


# ---------------------------------------------------------------- Docker
def _capture(monkeypatch):
    calls: list[list[str]] = []

    class R:
        returncode = 0
        stdout = "true"
        stderr = ""

    monkeypatch.setattr(egress, "_docker", lambda *args: calls.append(list(args)) or R())
    return calls


def test_start_pins_subnets_hardens_proxy_and_mounts(tmp_path, monkeypatch):
    calls = _capture(monkeypatch)
    monkeypatch.setattr(egress, "_docker_rootless", lambda: False)
    monkeypatch.setattr(egress, "_port_open", lambda port: True)
    cfg = egress.EgressConfig(conf_dir=tmp_path)
    assert egress.start(cfg) == egress.PROXY_CONTAINER
    # Subnets are PINNED (without pinning, the Allow lines would never match the real container IPs)
    assert calls[0] == ["network", "create", "--subnet", egress.EGRESS_SUBNET, egress.EGRESS_NET]
    assert calls[1] == ["network", "create", "--internal", "--subnet", egress.SANDBOX_SUBNET, egress.SANDBOX_NET]
    assert calls[2] == ["rm", "-f", egress.PROXY_CONTAINER]
    run = calls[3]
    assert run[0] == "run" and "-d" in run
    assert run[run.index("--network") + 1] == egress.EGRESS_NET
    assert calls[4] == ["network", "connect", egress.SANDBOX_NET, egress.PROXY_CONTAINER]
    # Hardening of the proxy (which processes untrusted traffic)
    assert run[run.index("--cap-drop") + 1] == "ALL"
    assert "--cap-add" not in run
    assert run[run.index("-u") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert run[run.index("--security-opt") + 1] == "no-new-privileges"
    assert "--read-only" in run and "--memory" in run and "--pids-limit" in run
    assert f"127.0.0.1:{cfg.port}:{egress.PROXY_PORT_IN_CONTAINER}" in run
    assert f"{tmp_path}/tinyproxy.conf:{egress.CONF_PATH}:ro" in run
    assert f"{tmp_path}/filter.txt:{egress.FILTER_PATH}:ro" in run
    assert f"{tmp_path}/log:/log" in run
    assert run[-1] == cfg.image


def test_start_fails_loud_and_removes_container_when_proxy_dead(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "_port_open", lambda port: False)
    monkeypatch.setattr(egress, "READY_TIMEOUT", 0)
    calls = _capture(monkeypatch)
    with pytest.raises(RuntimeError, match="nicht erreichbar"):
        egress.start(egress.EgressConfig(conf_dir=tmp_path))
    assert calls[-1] == ["rm", "-f", egress.PROXY_CONTAINER]
    assert any(c[:1] == ["logs"] for c in calls)


def test_start_fails_when_container_exited(tmp_path, monkeypatch):
    monkeypatch.setattr(egress, "_port_open", lambda port: True)
    monkeypatch.setattr(egress, "is_running", lambda *_: False)
    _capture(monkeypatch)
    with pytest.raises(RuntimeError, match="nicht erreichbar"):
        egress.start(egress.EgressConfig(conf_dir=tmp_path))


def test_wait_ready_polls_until_port_opens(monkeypatch):
    answers = iter([False, False, True])
    monkeypatch.setattr(egress, "is_running", lambda *_: True)
    monkeypatch.setattr(egress, "_port_open", lambda port: next(answers))
    monkeypatch.setattr(egress, "READY_POLL_INTERVAL", 0)
    egress._wait_ready(egress.EgressConfig())


def test_port_open_probes_loopback_and_reports_refusal(monkeypatch):
    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls: list[tuple] = []

    def connect(address, timeout):
        calls.append((address, timeout))
        return _Connection()

    monkeypatch.setattr(egress.socket, "create_connection", connect)
    assert egress._port_open(12345) is True
    assert calls == [(("127.0.0.1", 12345), 1)]

    def refuse(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(egress.socket, "create_connection", refuse)
    assert egress._port_open(12345) is False


def test_default_image_is_pinned_by_digest():
    assert "@sha256:" in egress.DEFAULT_IMAGE


def _fake_docker(monkeypatch, responses):
    """`_docker` with a script: (returncode, stdout, stderr) per call, in order."""
    calls: list[list[str]] = []
    queue = list(responses)

    def run(*args):
        calls.append(list(args))
        rc, out, err = queue.pop(0)
        return type("R", (), {"returncode": rc, "stdout": out, "stderr": err})()

    monkeypatch.setattr(egress, "_docker", run)
    return calls


def test_existing_network_with_wrong_config_is_rejected(monkeypatch):
    """An existing `fabrikant-sandbox` WITHOUT internal would be a silent isolation gap."""
    _fake_docker(
        monkeypatch, [(1, "", "network with name fabrikant-egress already exists"), (0, "false 172.27.0.0/16 ", "")]
    )
    egress._ensure_network(
        egress.EGRESS_NET, egress.EGRESS_SUBNET, internal=False, subnet_var=egress.EGRESS_SUBNET_VAR
    )  # matches → ok
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "false 172.28.0.0/16 ", "")])
    with pytest.raises(RuntimeError, match="anderer Konfiguration") as exc:
        egress._ensure_network(
            egress.SANDBOX_NET, egress.SANDBOX_SUBNET, internal=True, subnet_var=egress.SANDBOX_SUBNET_VAR
        )
    assert egress.SANDBOX_SUBNET_VAR not in str(exc.value)
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "true 10.9.0.0/16 ", "")])
    with pytest.raises(RuntimeError, match="10.9.0.0/16"):
        egress._ensure_network(
            egress.SANDBOX_NET, egress.SANDBOX_SUBNET, internal=True, subnet_var=egress.SANDBOX_SUBNET_VAR
        )
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "true 172.28.0.0/16 ", "")])
    egress._ensure_network(
        egress.SANDBOX_NET, egress.SANDBOX_SUBNET, internal=True, subnet_var=egress.SANDBOX_SUBNET_VAR
    )  # matches → ok


def test_existing_network_with_only_a_different_subnet_names_variable(monkeypatch):
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "true 10.9.0.0/16 ", "")])
    with pytest.raises(RuntimeError) as exc:
        egress._ensure_network(
            egress.SANDBOX_NET, egress.SANDBOX_SUBNET, internal=True, subnet_var=egress.SANDBOX_SUBNET_VAR
        )
    msg = str(exc.value)
    assert egress.SANDBOX_NET in msg
    assert "10.9.0.0/16" in msg and egress.SANDBOX_SUBNET in msg
    assert f"{egress.SANDBOX_SUBNET_VAR}=10.9.0.0/16" in msg
    assert f"docker network rm {egress.SANDBOX_NET}" in msg
    assert "andere Instanz" in msg


def test_setting_named_subnet_variable_accepts_existing_network(monkeypatch):
    cfg = egress.EgressConfig.from_env({egress.SANDBOX_SUBNET_VAR: "10.9.0.0/16"})
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "true 10.9.0.0/16 ", "")])
    egress._ensure_network(
        cfg.profile.sandbox_net,
        cfg.sandbox_subnet,
        internal=True,
        subnet_var=cfg.profile.sandbox_subnet_var,
    )


def test_network_with_several_or_no_subnets_gets_correct_message(monkeypatch):
    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "false 10.9.0.0/16 10.10.0.0/16 ", "")])
    with pytest.raises(RuntimeError) as exc:
        egress._ensure_network(
            egress.EGRESS_NET, egress.EGRESS_SUBNET, internal=False, subnet_var=egress.EGRESS_SUBNET_VAR
        )
    msg = str(exc.value)
    assert "10.9.0.0/16" in msg and "10.10.0.0/16" in msg and egress.EGRESS_SUBNET in msg
    assert egress.EGRESS_SUBNET_VAR in msg and f"docker network rm {egress.EGRESS_NET}" in msg

    _fake_docker(monkeypatch, [(1, "", "already exists"), (0, "false ", "")])
    with pytest.raises(RuntimeError) as exc:
        egress._ensure_network(
            egress.EGRESS_NET, egress.EGRESS_SUBNET, internal=False, subnet_var=egress.EGRESS_SUBNET_VAR
        )
    msg = str(exc.value)
    assert egress.EGRESS_NET in msg and egress.EGRESS_SUBNET in msg
    assert egress.EGRESS_SUBNET_VAR not in msg
    assert f"docker network rm {egress.EGRESS_NET}" in msg


@pytest.mark.parametrize(
    ("inspect_stdout", "net", "var", "prior"),
    [
        ("false 10.0.0.0/16 ", egress.CHAT_EGRESS_NET, egress.CHAT_EGRESS_SUBNET_VAR, []),
        ("true 10.1.0.0/16 ", egress.CHAT_SANDBOX_NET, egress.CHAT_SANDBOX_SUBNET_VAR, [(0, "", "")]),
    ],
)
def test_chat_already_existing_network_names_chat_variable(monkeypatch, inspect_stdout, net, var, prior):
    cfg = egress.EgressConfig(
        profile=egress.CHAT_PROFILE,
        egress_subnet=egress.CHAT_EGRESS_SUBNET,
        sandbox_subnet=egress.CHAT_SANDBOX_SUBNET,
    )
    _fake_docker(monkeypatch, [*prior, (1, "", "already exists"), (0, inspect_stdout, "")])
    with pytest.raises(RuntimeError) as exc:
        egress.ensure_networks(cfg)
    msg = str(exc.value)
    assert net in msg and var in msg
    assert f"docker network rm {net}" in msg


def test_docker_missing_or_hanging_raises_runtime_error(monkeypatch):
    def boom(exc):
        def run(*a, **k):
            raise exc

        return run

    monkeypatch.setattr(egress.subprocess, "run", boom(FileNotFoundError()))
    with pytest.raises(RuntimeError, match="docker nicht gefunden"):
        egress._docker("ps")
    monkeypatch.setattr(egress.subprocess, "run", boom(subprocess.TimeoutExpired("docker", 1)))
    with pytest.raises(RuntimeError, match="timed out"):
        egress._docker("ps")


def test_is_running_reads_container_state(monkeypatch):
    calls = _capture(monkeypatch)
    assert egress.is_running() is True
    assert calls[0] == ["inspect", "-f", "{{.State.Running}}", egress.PROXY_CONTAINER]


def _fake_filter_mount(monkeypatch, source: str, *, rc: int = 0):
    """`_docker` answering the container-inspect of the mounted filter file with `source` as method."""
    calls: list[list[str]] = []

    class R:
        returncode = rc
        stdout = source
        stderr = "" if rc == 0 else "no such container"

    def run(*args):
        calls.append(list(args))
        assert args[:2] == ("inspect", "-f") and args[-1] == egress.PROXY_CONTAINER
        return R()

    monkeypatch.setattr(egress, "_docker", run)
    return calls


def _running_cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(egress.config, "STATE_DIR", tmp_path)
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv(egress.ALLOWLIST_VAR, raising=False)
    monkeypatch.delenv(egress.ALLOWLIST_FILE_VAR, raising=False)
    monkeypatch.setattr(egress, "is_running", lambda *_: True)
    cfg = egress.EgressConfig.from_env()
    cfg.conf_dir.mkdir(parents=True)
    return cfg


def test_status_reads_filter_from_the_running_containers_mount_not_the_cli_state_dir(tmp_path, monkeypatch):
    cfg = _running_cfg(tmp_path, monkeypatch)
    # The CLI's own installation holds a stale filter; the proxy was started from another home.
    stale = egress.EgressConfig(allowlist=("a.example.com", "b.example.com", "c.example.com"), conf_dir=cfg.conf_dir)
    (cfg.conf_dir / egress.FILTER_NAME).write_text(egress.render_filter_file(stale))
    other_home = tmp_path / "other-home" / "egress"
    other_home.mkdir(parents=True)
    running = egress.EgressConfig(allowlist=("github.com", "example.org"), conf_dir=other_home)
    (other_home / egress.FILTER_NAME).write_text(egress.render_filter_file(running))
    calls = _fake_filter_mount(monkeypatch, str(other_home / egress.FILTER_NAME))

    out = egress.status()

    assert calls[0][:2] == ["inspect", "-f"] and egress.FILTER_PATH in calls[0][2]
    assert "allowlist: 2 domains" in out
    assert f"({len(cfg.allowlist)} configured, 2 running)" in out
    assert "different allowlist" in out and "fabrikant egress start" in out
    assert egress.running_filter(cfg) == egress._filter_patterns(egress.render_filter_file(running))


def test_status_does_not_flag_an_equivalent_filter(tmp_path, monkeypatch):
    cfg = _running_cfg(tmp_path, monkeypatch)
    # Same patterns in a different order with blank lines still filter the same allowlist.
    lines = list(reversed(egress.render_filter_file(cfg).splitlines()))
    (cfg.conf_dir / egress.FILTER_NAME).write_text("\n\n" + "\n".join(lines) + "\n")
    _fake_filter_mount(monkeypatch, str(cfg.conf_dir / egress.FILTER_NAME))
    out = egress.status()
    assert f"allowlist: {len(cfg.allowlist)} domains" in out
    assert "different allowlist" not in out


def test_status_reports_an_unreadable_running_filter(tmp_path, monkeypatch):
    cfg = _running_cfg(tmp_path, monkeypatch)
    missing = tmp_path / "other-home" / "egress" / egress.FILTER_NAME
    _fake_filter_mount(monkeypatch, str(missing))
    out = egress.status()
    assert "filter file unreadable" in out
    assert str(missing) in out
    assert str(cfg.conf_dir / egress.FILTER_NAME) not in out
    assert f"configured allowlist: {len(cfg.allowlist)} domains" in out
    assert egress.running_filter(cfg) is None


def test_status_when_the_filter_mount_cannot_be_resolved(tmp_path, monkeypatch):
    cfg = _running_cfg(tmp_path, monkeypatch)
    _fake_filter_mount(monkeypatch, "")
    out = egress.status()
    assert "filter file unreadable" in out
    assert egress.FILTER_PATH in out
    assert egress.running_filter(cfg) is None
    _fake_filter_mount(monkeypatch, "/some/source", rc=1)
    assert egress.running_filter(cfg) is None


def test_status_when_not_running_names_the_container(monkeypatch):
    monkeypatch.setattr(egress, "is_running", lambda *_: False)
    assert egress.PROXY_CONTAINER in egress.status()


# ---------------------------------------------------------------- Denied-Log
# Lines from a real run of tinyproxy 1.11.0 (source IP = bridge gateway with a published port).
_LOG = [
    "CONNECT   Nov 07 22:51:04.029 [1]: Connect (file descriptor 5): 172.28.0.2",
    "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT example.org:443 HTTP/1.1",
    'NOTICE    Nov 07 22:51:04.030 [1]: Proxying refused on filtered domain "example.org"',
    "CONNECT   Nov 07 22:51:04.041 [1]: Connect (file descriptor 6): 172.28.0.3",
    "CONNECT   Nov 07 22:51:04.041 [1]: Request (file descriptor 6): CONNECT github.com:443 HTTP/1.1",
    'INFO      Nov 07 22:51:04.045 [1]: Established connection to host "github.com"',
    "CONNECT   Nov 07 22:51:04.050 [1]: Connect (file descriptor 5): 172.28.0.4",
    "CONNECT   Nov 07 22:51:04.051 [1]: Request (file descriptor 5): GET http://169.254.169.254/ HTTP/1.1",
    'NOTICE    Nov 07 22:51:04.052 [1]: Proxying refused on filtered domain "169.254.169.254"',
]


def test_parse_denied_reads_real_tinyproxy_format_and_ignores_allowed_traffic():
    ev = egress.parse_denied(_LOG)
    assert [(e.source, e.target) for e in ev] == [("172.28.0.2", "example.org"), ("172.28.0.4", "169.254.169.254")]
    assert ev[0].ts == "Nov 07 22:51:04.030"


def test_parse_denied_sanitizes_attacker_controlled_target():
    line = 'NOTICE    Nov 07 22:51:04.030 [1]: Proxying refused on filtered domain "a\x1b[31m\tb' + "x" * 400 + '"'
    (ev,) = egress.parse_denied([line])
    assert "\x1b" not in ev.target and "\t" not in ev.target and len(ev.target) == 253


def test_collect_denied_dedupes_within_batch_and_tracks_offset(tmp_path):
    log = tmp_path / "tinyproxy.log"
    state = tmp_path / "offset"
    log.write_text("\n".join(_LOG + _LOG) + "\n")
    assert len(egress.collect_denied(log, state)) == 2  # duplicates in the same collection are dropped
    assert state.read_text().strip() == str(log.stat().st_size)
    assert egress.collect_denied(log, state) == []  # nothing new
    with log.open("a") as f:
        f.write("\n".join(_LOG[:3]) + "\n")
    ev = egress.collect_denied(log, state)
    assert [(e.source, e.target) for e in ev] == [("172.28.0.2", "example.org")]  # a new collection reports again


def test_collect_denied_leaves_partial_last_line_for_next_poll(tmp_path):
    log = tmp_path / "tinyproxy.log"
    state = tmp_path / "offset"
    full = "\n".join(_LOG[:3]) + "\n"
    log.write_text(full + _LOG[3][:20])  # the proxy is writing right now
    egress.collect_denied(log, state)
    assert state.read_text() == str(len(full.encode()))
    with log.open("a") as f:
        f.write(_LOG[3][20:] + "\n" + "\n".join(_LOG[4:]) + "\n")
    assert [e.target for e in egress.collect_denied(log, state)] == ["169.254.169.254"]


def test_collect_denied_without_log_is_empty(tmp_path):
    assert egress.collect_denied(tmp_path / "missing.log", tmp_path / "offset") == []


def test_collect_denied_unreadable_log_is_an_error_not_silence(tmp_path):
    """An unreadable log (e.g. root:0600) must not silently kill the evaluation."""
    log = tmp_path / "tinyproxy.log"
    log.write_text("x\n")
    log.chmod(0)
    if os.access(log, os.R_OK):  # root reads anyway
        pytest.skip("running as root")
    with pytest.raises(PermissionError):
        egress.collect_denied(log, tmp_path / "offset")


def test_collect_denied_resets_offset_on_log_rotation(tmp_path):
    """Log rotated/truncated (new file is shorter) → offset reset to 0,
    new entries are NOT skipped over."""
    log = tmp_path / "tinyproxy.log"
    state = tmp_path / "offset"
    log.write_text("\n".join(_LOG) + "\n")
    egress.collect_denied(log, state)  # offset = full size
    log.write_text("\n".join(_LOG[6:]) + "\n")
    ev = egress.collect_denied(log, state)
    assert [e.target for e in ev] == ["169.254.169.254"]
    assert state.read_text().strip() == str(log.stat().st_size)


def test_proxy_user_is_container_root_under_rootless_docker(monkeypatch):
    # rootless: container root = host user (user namespace); the host uid in the container would be a subuid
    # without access to the 0600 config.
    assert egress.proxy_user(rootless=True) == "0:0"
    assert egress.proxy_user(rootless=False) == f"{os.getuid()}:{os.getgid()}"
    monkeypatch.setattr(egress, "_docker_rootless", lambda: True)
    assert egress.proxy_user() == "0:0"


def test_docker_rootless_detection(monkeypatch):
    class P:
        def __init__(self, rc, out):
            self.returncode, self.stdout = rc, out

    monkeypatch.setattr(egress.subprocess, "run", lambda *a, **k: P(0, '["name=seccomp","name=rootless"]'))
    assert egress._docker_rootless() is True
    monkeypatch.setattr(egress.subprocess, "run", lambda *a, **k: P(0, '["name=seccomp"]'))
    assert egress._docker_rootless() is False
    monkeypatch.setattr(egress.subprocess, "run", lambda *a, **k: P(1, "rootless"))
    assert egress._docker_rootless() is False

    def missing(*a, **k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(egress.subprocess, "run", missing)
    assert egress._docker_rootless() is False


# ---------------------------------------------------------------- chat profile (ADR 0078, "Chat copilot")
def test_chat_allowlist_is_the_chat_clis_and_the_mcp_host_only(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("huggingface.co\n")
    env = {
        egress.CHAT_MCP_URL_VAR: "http://host.docker.internal:8765",
        egress.CHAT_ALLOWLIST_VAR: "api.business.githubcopilot.com",
        egress.ALLOWLIST_VAR: "example.org",  # the agents' list does not reach chat containers
        egress.ALLOWLIST_FILE_VAR: str(f),
    }
    hosts = egress.load_allowlist(env, egress.CHAT_PROFILE)
    assert hosts == [*egress.CHAT_BUILTIN_ALLOWLIST, "host.docker.internal", "api.business.githubcopilot.com"]
    assert "github.com" not in hosts
    # opencode's built-in provider (chosen explicitly in the chat): its model sees only masked fabrikant data.
    assert {"api.anthropic.com", "api.githubcopilot.com", "opencode.ai"} <= set(hosts)


def test_chat_proxy_is_wanted_only_with_an_mcp_url():
    assert egress.chat_proxy_wanted({egress.CHAT_MCP_URL_VAR: "https://fabrikant.example:8443"})
    assert not egress.chat_proxy_wanted({})


def test_chat_config_from_env(monkeypatch, tmp_path):
    env = {egress.CHAT_MCP_URL_VAR: "http://host.docker.internal:8765", egress.CHAT_PORT_VAR: "9001"}
    cfg = egress.EgressConfig.from_env(env, profile=egress.CHAT_PROFILE)
    assert cfg.port == 9001
    assert cfg.sandbox_subnet == egress.CHAT_SANDBOX_SUBNET
    assert cfg.egress_subnet == egress.CHAT_EGRESS_SUBNET and cfg.host_gateway_ip == "172.30.0.1"
    own = egress.EgressConfig.from_env(
        {**env, egress.CHAT_EGRESS_SUBNET_VAR: "10.9.0.0/24"}, profile=egress.CHAT_PROFILE
    )
    assert own.host_gateway_ip == "10.9.0.1"
    assert egress.EgressConfig.from_env(env).egress_subnet == egress.EGRESS_SUBNET  # the agents' bridge is unchanged
    assert cfg.conf_dir.name == "egress-chat"
    assert cfg.agent_proxy_url == f"http://{egress.CHAT_PROXY_CONTAINER}:{egress.PROXY_PORT_IN_CONTAINER}"


def test_start_chat_proxy_on_its_own_network(tmp_path, monkeypatch):
    calls = _capture(monkeypatch)
    monkeypatch.setattr(egress, "_docker_rootless", lambda: False)
    monkeypatch.setattr(egress, "_port_open", lambda port: True)
    cfg = egress.EgressConfig(
        conf_dir=tmp_path,
        profile=egress.CHAT_PROFILE,
        egress_subnet=egress.CHAT_EGRESS_SUBNET,
        sandbox_subnet=egress.CHAT_SANDBOX_SUBNET,
        port=egress.CHAT_DEFAULT_PORT,
        allowlist=("api.anthropic.com", "host.docker.internal"),
    )
    assert egress.start(cfg) == egress.CHAT_PROXY_CONTAINER
    assert calls[1] == [
        "network",
        "create",
        "--internal",
        "--subnet",
        egress.CHAT_SANDBOX_SUBNET,
        egress.CHAT_SANDBOX_NET,
    ]
    run = calls[3]
    assert run[run.index("--name") + 1] == egress.CHAT_PROXY_CONTAINER
    # Its own bridge, and `host.docker.internal` is the host side of that bridge, not docker0's host-gateway.
    assert calls[0] == ["network", "create", "--subnet", egress.CHAT_EGRESS_SUBNET, egress.CHAT_EGRESS_NET]
    assert run[run.index("--network") + 1] == egress.CHAT_EGRESS_NET != egress.EGRESS_NET
    assert run[run.index("--add-host") + 1] == "host.docker.internal:172.30.0.1"
    assert f"127.0.0.1:{egress.CHAT_DEFAULT_PORT}:{egress.PROXY_PORT_IN_CONTAINER}" in run
    assert calls[4] == ["network", "connect", egress.CHAT_SANDBOX_NET, egress.CHAT_PROXY_CONTAINER]
    assert (tmp_path / "filter.txt").read_text().count("\n") == 2


# ------------------------------------------------------- shared allowlist check (single source of truth)
def test_host_allowed_matches_the_proxy_filter():
    """The worker pre-flight and the proxy filter read the same list: exact host, subdomains, case."""
    env = {egress.ALLOWLIST_VAR: "GitHub.com, example.org"}
    assert egress.host_allowed("github.com", env)
    assert egress.host_allowed("api.github.com", env)  # subdomain of a listed host
    assert egress.host_allowed("EXAMPLE.ORG", env)
    assert not egress.host_allowed("evil.example.org.attacker.net", env)  # no suffix overlap
    assert not egress.host_allowed("attacker.net", env)


def test_host_allowed_fails_closed_on_a_broken_allowlist(monkeypatch):
    monkeypatch.setenv(egress.ALLOWLIST_VAR, "not a host!")
    assert not egress.host_allowed("github.com")


def test_host_allowed_chat_profile_uses_the_chat_list():
    env = {egress.CHAT_ALLOWLIST_VAR: "api.business.githubcopilot.com"}
    assert egress.host_allowed("api.business.githubcopilot.com", env, egress.CHAT_PROFILE)
    assert not egress.host_allowed("github.com", env, egress.CHAT_PROFILE)


def test_allowlist_setting_names_the_controlling_setting_per_runtime():
    setting, apply = egress.allowlist_setting()
    assert setting == f"`{egress.ALLOWLIST_VAR}` or `{egress.ALLOWLIST_FILE_VAR}`" and "fabrikant egress start" in apply
    assert egress.allowlist_setting(egress.CHAT_PROFILE)[0] == f"`{egress.CHAT_ALLOWLIST_VAR}`"
    setting, apply = egress.allowlist_setting(kubernetes=True)
    assert "egressProxy.allowlist" in setting and "helm upgrade" in apply


def test_profile_for_maps_the_session_egress_values():
    """The session's egress value (`sandbox.EGRESS_AGENT`/`EGRESS_CHAT`) → the profile of its allowlist;
    an unknown or empty name falls back to the agent profile."""
    assert egress.profile_for(sandbox.EGRESS_AGENT) is egress.AGENT_PROFILE
    assert egress.profile_for(sandbox.EGRESS_CHAT) is egress.CHAT_PROFILE
    assert egress.profile_for("") is egress.AGENT_PROFILE


def test_mentions_proxy_refusal():
    assert egress.mentions_proxy_refusal("TypeError: ERR_PROXY_TUNNEL: 403 Filtered")
    assert egress.mentions_proxy_refusal("status 403 Filtered")
    assert egress.mentions_proxy_refusal('NOTICE: Proxying refused on filtered domain "x"')
    assert not egress.mentions_proxy_refusal("API Error: 401 unauthorized")
    assert not egress.mentions_proxy_refusal("")


def test_proxy_refusal_hint_names_host_and_setting():
    hint = egress.proxy_refusal_hint("llm.example")
    assert "llm.example" in hint
    assert egress.ALLOWLIST_VAR in hint and "fabrikant egress start" in hint
    assert egress.proxy_refusal_hint() != hint  # without a host: generic text


@pytest.mark.parametrize(
    ("profile", "value", "env_var"),
    [
        (egress.AGENT_PROFILE, "egressProxy.allowlist", egress.ALLOWLIST_VAR),
        (egress.CHAT_PROFILE, "chat.allowlist", egress.CHAT_ALLOWLIST_VAR),
    ],
)
def test_proxy_refusal_hint_on_kubernetes_names_the_chart_value(profile, value, env_var):
    """Issue #239 AC2: on Kubernetes the one setting is the steps chart value, applied by `helm upgrade` — not the
    server env variable, which does nothing there."""
    hint = egress.proxy_refusal_hint("llm.example", profile, kubernetes=True)
    assert value in hint and "helm upgrade" in hint
    assert env_var not in hint and "fabrikant egress start" not in hint


@pytest.mark.parametrize(
    ("host", "profile"),
    [
        (egress.ANTHROPIC_API_HOST, egress.AGENT_PROFILE),
        (egress.OPENAI_API_HOST, egress.AGENT_PROFILE),
        ("eu." + egress.ANTHROPIC_API_HOST, egress.AGENT_PROFILE),  # subdomains of a built-in host pass too
        (egress.OPENCODE_API_HOST, egress.CHAT_PROFILE),
    ],
)
def test_proxy_refusal_hint_never_names_a_builtin_host(host, profile):
    """A host on the profile's built-in allowlist is always let through: something else was refused, so the
    hint must not name it."""
    hint = egress.proxy_refusal_hint(host, profile)
    assert host not in hint
    assert hint == egress.proxy_refusal_hint("", profile)


def test_builtin_allowlists_use_the_named_api_hosts():
    assert {egress.ANTHROPIC_API_HOST, egress.OPENAI_API_HOST} <= set(egress.BUILTIN_ALLOWLIST)
    assert {egress.ANTHROPIC_API_HOST, egress.COPILOT_API_HOST, egress.OPENCODE_API_HOST} <= set(
        egress.CHAT_BUILTIN_ALLOWLIST
    )


def test_annotate_proxy_refusal_appends_the_hint_only_on_a_refusal():
    plain = "API Error: 500"
    assert egress.annotate_proxy_refusal(plain, "llm.example") == plain
    annotated = egress.annotate_proxy_refusal("ERR_PROXY_TUNNEL: 403 Filtered", "llm.example")
    assert annotated.startswith("ERR_PROXY_TUNNEL: 403 Filtered\n")
    assert "llm.example" in annotated and egress.ALLOWLIST_VAR in annotated


def test_mentions_proxy_tunnel_failure():
    assert egress.mentions_proxy_tunnel_failure("ERR_PROXY_TUNNEL: 500 Unable to connect")
    assert egress.mentions_proxy_tunnel_failure("ERR_PROXY_TUNNEL")
    assert not egress.mentions_proxy_tunnel_failure("ERR_PROXY_TUNNEL: 403 Filtered")
    assert not egress.mentions_proxy_tunnel_failure("API Error: 500")
    assert not egress.mentions_proxy_tunnel_failure("")


def test_proxy_tunnel_hint_names_causes_and_no_chart_value_outside_kubernetes():
    hint = egress.proxy_tunnel_hint("llm.example")
    assert "llm.example" in hint
    assert egress.ALLOWLIST_VAR not in hint and "egressProxy" not in hint
    assert egress.proxy_tunnel_hint() != hint
    assert "privateHosts" not in hint


def test_proxy_tunnel_hint_on_kubernetes_names_private_hosts_chart_value():
    hint = egress.proxy_tunnel_hint("llm.example", kubernetes=True)
    assert "egressProxy.privateHosts" in hint and "helm upgrade" in hint
    assert "CIDR" in hint and "192.168.0.10/32" in hint
    assert egress.ALLOWLIST_VAR not in hint


def test_proxy_tunnel_hint_on_kubernetes_chat_profile_names_no_private_hosts_value():
    hint = egress.proxy_tunnel_hint("llm.example", egress.CHAT_PROFILE, kubernetes=True)
    assert "egressProxy.privateHosts" not in hint
    assert "helm upgrade" not in hint
    assert hint == egress.proxy_tunnel_hint("llm.example", egress.CHAT_PROFILE)


def test_annotate_proxy_refusal_separates_tunnel_failure_from_refusal():
    """Issue #1162: `500 Unable to connect` is a tunnel failure, not a filter refusal — the hint must not
    blame the allowlist; `ERR_PROXY_TUNNEL` without a status must not claim the filter let the host through."""
    failure = "ERR_PROXY_TUNNEL: Proxy refused to open a tunnel: 500 Unable to connect"
    annotated = egress.annotate_proxy_refusal(failure, "llm.example")
    assert annotated == f"{failure}\n{egress.proxy_tunnel_hint('llm.example')}"
    assert egress.ALLOWLIST_VAR not in annotated and "403 Filtered" not in annotated
    bare = egress.annotate_proxy_refusal("ERR_PROXY_TUNNEL", "llm.example")
    assert bare == f"ERR_PROXY_TUNNEL\n{egress.proxy_tunnel_hint('llm.example', filter_let_through=False)}"
    assert "The egress proxy refused" not in bare
    assert "filter let the host through" not in bare
    assert egress.t("egress.proxy_tunnel_unknown_host", host="llm.example") in bare


def test_annotate_proxy_refusal_other_403_uses_neutral_tunnel_hint():
    """A 403 other than `403 Filtered` (e.g. a port outside the rendered ConnectPort list) is a refusal, not
    proof the filter let the host through."""
    failure = "ERR_PROXY_TUNNEL: 403 Forbidden"
    annotated = egress.annotate_proxy_refusal(failure, "llm.example")
    assert annotated == f"{failure}\n{egress.proxy_tunnel_hint('llm.example', filter_let_through=False)}"
    assert "filter let the host through" not in annotated
    assert "403 Filtered" not in annotated


def test_annotate_proxy_refusal_chat_on_kubernetes_names_no_private_hosts_value():
    failure = "ERR_PROXY_TUNNEL: 500 Unable to connect"
    annotated = egress.annotate_proxy_refusal(failure, "llm.example", egress.CHAT_PROFILE, kubernetes=True)
    assert annotated == f"{failure}\n{egress.proxy_tunnel_hint('llm.example', egress.CHAT_PROFILE, kubernetes=True)}"
    assert "egressProxy.privateHosts" not in annotated
    assert egress.t("egress.proxy_tunnel_private") in annotated


def test_parse_egress_counts_per_host():
    counts = egress.parse_egress_counts(_LOG)
    # Refused CONNECTs also emit a Request line: they count only as denied,
    # never as proxied requests — only the established github.com request remains.
    assert counts.requests == {"github.com": 1}
    assert counts.denied == {"example.org": 1, "169.254.169.254": 1}


def test_parse_egress_counts_subtracts_denied_per_host():
    lines = [
        "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT example.org:443 HTTP/1.1",
        "CONNECT   Nov 07 22:51:04.030 [1]: Request (file descriptor 6): CONNECT example.org:443 HTTP/1.1",
        'NOTICE    Nov 07 22:51:04.031 [1]: Proxying refused on filtered domain "EXAMPLE.org"',
        "CONNECT   Nov 07 22:51:04.032 [1]: Request (file descriptor 7): GET http://blocked.example/ HTTP/1.1",
        'NOTICE    Nov 07 22:51:04.033 [1]: Proxying refused on filtered domain "blocked.example"',
    ]
    counts = egress.parse_egress_counts(lines)
    assert counts.requests == {"example.org": 1}  # 2 attempts − 1 refused; blocked.example drops out entirely
    assert counts.denied == {"example.org": 1, "blocked.example": 1}


def test_parse_egress_counts_sanitizes_target_and_skips_garbage():
    lines = [
        "garbage",
        # The target comes from the agent (untrusted): strip control characters, lowercase.
        "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT EVIL\x1b.ORG:443 HTTP/1.1",
        "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): GET http://EXAMPLE.com:8080/a?b=1 HTTP/1.1",
        "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT host-no-port HTTP/1.1",
        "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): GET http:///path HTTP/1.1",  # no host
    ]
    counts = egress.parse_egress_counts(lines)
    assert counts.requests == {"evil.org": 1, "example.com": 1, "host-no-port": 1}
    assert counts.denied == {}


def test_render_prometheus_egress_counts_hosts(tmp_path):
    log = tmp_path / "tinyproxy.log"
    log.write_text("\n".join(_LOG) + "\n")
    text = egress.render_prometheus([tmp_path / "missing.log", log])  # a missing log is skipped
    assert "# TYPE fabrikant_egress_requests_total counter" in text
    assert 'fabrikant_egress_requests_total{host="github.com"} 1' in text
    # Refused hosts are proxied requests never: only denied entries, no request series.
    assert 'fabrikant_egress_requests_total{host="169.254.169.254"}' not in text
    assert 'fabrikant_egress_requests_total{host="example.org"}' not in text
    assert 'fabrikant_egress_denied_total{host="example.org"} 1' in text
    assert 'fabrikant_egress_denied_total{host="169.254.169.254"} 1' in text
    # Empty export state: HELP/TYPE without samples.
    # 2 per-host families + 2 lifecycle counters + the lifetime histogram.
    assert egress.render_prometheus([]).count("# HELP") == 5
    assert "fabrikant_egress_requests_total{" not in egress.render_prometheus([])


def test_render_prometheus_egress_skips_unreadable_log(tmp_path):
    log = tmp_path / "tinyproxy.log"
    log.write_text("x\n")
    log.chmod(0)
    if os.access(log, os.R_OK):  # root reads anyway
        pytest.skip("running as root")
    assert "fabrikant_egress_requests_total{" not in egress.render_prometheus([log])


def test_egress_prometheus_text_cached_within_ttl(tmp_path, monkeypatch):
    log = tmp_path / "tinyproxy.log"
    log.write_text("\n".join(_LOG) + "\n")
    monkeypatch.setattr(egress, "_default_log_paths", lambda: [log])
    egress.reset_prometheus_cache()
    first = egress.prometheus_text()
    log.write_text("\n".join(_LOG + _LOG) + "\n")
    assert egress.prometheus_text() == first  # TTL cache
    egress.reset_prometheus_cache()
    assert 'fabrikant_egress_requests_total{host="github.com"} 2' in egress.prometheus_text()
    monkeypatch.setattr(egress, "PROMETHEUS_CACHE_TTL_S", 0.0)  # expired cache → re-read
    log.write_text("\n".join(_LOG * 3) + "\n")
    assert 'fabrikant_egress_requests_total{host="github.com"} 3' in egress.prometheus_text()
    egress.reset_prometheus_cache()


def test_default_log_paths_cover_both_profiles(runs_dir):
    paths = egress._default_log_paths()
    assert [p.name for p in paths] == ["tinyproxy.log", "tinyproxy.log"]
    assert paths[0].parent.parent.name == "egress" and paths[1].parent.parent.name == "egress-chat"


def test_default_log_paths_ignore_broken_egress_env(runs_dir, monkeypatch):
    """A misconfigured egress env must not break the log-path derivation (and thus /api/metrics)."""
    monkeypatch.setenv(egress.PORT_VAR, "broken")
    monkeypatch.setenv(egress.CHAT_PORT_VAR, "broken")
    monkeypatch.setenv(egress.ALLOWLIST_FILE_VAR, "/nonexistent/allowlist.txt")
    paths = egress._default_log_paths()
    assert [p.name for p in paths] == ["tinyproxy.log", "tinyproxy.log"]
    assert paths[0].parent.parent.name == "egress" and paths[1].parent.parent.name == "egress-chat"


def test_render_prometheus_egress_caps_host_labels(tmp_path, monkeypatch):
    """Untrusted hosts beyond the limit share one series; a labelled host keeps its label."""
    egress.reset_prometheus_cache()
    monkeypatch.setattr(egress, "EGRESS_HOST_LABEL_LIMIT", 2)
    line = "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT {}:443 HTTP/1.1"
    log = tmp_path / "tinyproxy.log"
    log.write_text("".join(line.format(h) + "\n" for h in ("a.org", "b.org", "c.org", "d.org")))
    text = egress.render_prometheus([log])
    assert 'fabrikant_egress_requests_total{host="a.org"} 1' in text
    assert 'fabrikant_egress_requests_total{host="other"} 2' in text
    assert "c.org" not in text
    log.write_text(line.format("z.org") + "\n" + line.format("b.org") + "\n")
    text = egress.render_prometheus([log])
    assert 'fabrikant_egress_requests_total{host="b.org"} 1' in text
    assert 'fabrikant_egress_requests_total{host="other"} 1' in text
    egress.reset_prometheus_cache()


def test_render_prometheus_denied_hosts_have_their_own_label_quota(tmp_path, monkeypatch):
    """Request hosts must not crowd denied hosts into `other`: denied (the injection signal) keep labels."""
    egress.reset_prometheus_cache()
    monkeypatch.setattr(egress, "EGRESS_HOST_LABEL_LIMIT", 2)
    line = "CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT {}:443 HTTP/1.1"
    refused = 'NOTICE    Nov 07 22:51:04.030 [1]: Proxying refused on filtered domain "{}"'
    log = tmp_path / "tinyproxy.log"
    log.write_text(
        "".join(line.format(h) + "\n" for h in ("a.org", "b.org", "c.org")) + refused.format("evil.org") + "\n"
    )
    text = egress.render_prometheus([log])
    assert 'fabrikant_egress_denied_total{host="evil.org"} 1' in text
    assert 'fabrikant_egress_requests_total{host="other"} 1' in text
    egress.reset_prometheus_cache()


def test_render_prometheus_streams_the_log(tmp_path, monkeypatch):
    """The proxy log is parsed line by line, never read whole into memory."""
    log = tmp_path / "tinyproxy.log"
    log.write_text("CONNECT   Nov 07 22:51:04.029 [1]: Request (file descriptor 5): CONNECT a.org:443 HTTP/1.1\n")

    def _no_read_text(*a, **k):
        raise AssertionError("read_text loads the whole log")

    monkeypatch.setattr(type(log), "read_text", _no_read_text)
    assert 'fabrikant_egress_requests_total{host="a.org"} 1' in egress.render_prometheus([log])


# ------------------------------------------------------- Connection lifecycle
def _connect(stamp: str, fd: int) -> str:
    return f"CONNECT   {stamp} [1]: Connect (file descriptor {fd}): 172.28.0.2"


def _close(stamp: str, fd: int) -> str:
    return f"INFO      {stamp} [1]: Closed connection between local client (fd:{fd}) and remote client (fd:{fd + 1})"


def _lifetimes(lines: list[str]) -> str:
    return egress.parse_egress_counts(lines).connection_seconds.render()


def _hist(*seconds: float) -> str:
    """The rendered lifetime histogram after observing ``seconds`` (expected value for `_lifetimes`)."""
    h = egress.connection_seconds_histogram()
    for value in seconds:
        h.observe(value)
    return h.render()


def test_lifecycle_pairs_accept_and_close_by_fd():
    lines = [
        _connect("Nov 07 22:51:04.029", 5),
        _connect("Nov 07 22:51:04.100", 6),
        _close("Nov 07 22:51:05.100", 6),
        _close("Nov 07 22:51:14.029", 5),
        _close("Nov 07 22:51:15.000", 7),  # never accepted: ignored
    ]
    assert _lifetimes(lines) == _hist(1.0, 10.0)


def test_lifecycle_fd_reuse_replaces_the_unpaired_accept():
    lines = [_connect("Nov 07 22:51:00.000", 5), _connect("Nov 07 22:51:10.000", 5), _close("Nov 07 22:51:12.500", 5)]
    assert _lifetimes(lines) == _hist(2.5)
    # Closing twice pairs only once.
    assert _lifetimes([*lines, _close("Nov 07 22:51:13.000", 5)]) == _hist(2.5)


def test_lifecycle_restart_forgets_open_connections():
    lines = [
        _connect("Nov 07 22:51:00.000", 5),
        "NOTICE    Nov 07 22:52:00.000 [1]: Initializing tinyproxy ...",
        _close("Nov 07 22:53:00.000", 5),
    ]
    assert _lifetimes(lines) == _hist()


def test_lifecycle_month_and_year_boundary():
    assert _lifetimes([_connect("Jan 31 23:59:59.000", 5), _close("Feb 01 00:00:01.000", 5)]) == _hist(2.0)
    assert _lifetimes([_connect("Dec 31 23:59:59.500", 5), _close("Jan 01 00:00:00.500", 5)]) == _hist(1.0)
    # Feb 29 is a real stamp (leap years).
    assert _lifetimes([_connect("Feb 29 23:59:00.000", 5), _close("Mar 01 00:00:00.000", 5)]) == _hist(60.0)


def test_lifecycle_small_negative_delta_is_dropped_not_wrapped():
    """A clock step back (NTP) or out-of-order lines must not inflate the histogram by a whole year."""
    assert _lifetimes([_connect("Nov 07 22:51:10.000", 5), _close("Nov 07 22:51:04.000", 5)]) == _hist()
    assert _lifetimes([_connect("Jul 01 00:00:00.000", 5), _close("Jan 01 00:00:00.000", 5)]) == _hist()


@pytest.mark.parametrize(
    "stamp", ["Foo 07 22:51:04.029", "Nov 99 99:99:99.999", "Feb 30 10:00:00.000", "Nov 07 24:00:00.000"]
)
def test_lifecycle_malformed_stamp_is_tolerated(stamp, tmp_path):
    """Garbage stamps leave the line unpaired instead of crashing the parser (or the metrics scrape)."""
    good = "Nov 07 22:51:00.000"
    assert _lifetimes([_connect(stamp, 5), _close("Nov 07 22:51:05.000", 5)]) == _hist()
    assert _lifetimes([_connect(good, 5), _close(stamp, 5)]) == _hist()
    log = tmp_path / "tinyproxy.log"
    log.write_text(_connect(stamp, 5) + "\n" + _close(stamp, 5) + "\n")
    assert "fabrikant_egress_connection_seconds_count" not in egress.render_prometheus([log])


def test_lifecycle_short_fraction_and_lowercase_month():
    assert _lifetimes([_connect("nov 7 1:02:03.5", 5), _close("Nov 07 01:02:04.000", 5)]) == _hist(0.5)


def test_lifecycle_counts_refusals_and_idle_closes():
    lines = [
        "NOTICE    Nov 07 22:51:04.029 [1]: Maximum number of connections reached. Refusing new connections.",
        "NOTICE    Nov 07 22:51:05.029 [1]: Maximum number of connections reached. Refusing new connections.",
        "INFO      Nov 07 22:51:06.000 [1]: Idle Timeout (after poll)",
        "Idle Timeout without a stamp",  # not a log line: ignored
    ]
    counts = egress.parse_egress_counts(lines)
    assert (counts.max_clients_refused, counts.idle_timeouts) == (2, 1)


def test_render_prometheus_lifecycle_families_over_two_logs(tmp_path):
    agent, chat = tmp_path / "agent.log", tmp_path / "chat.log"
    agent.write_text(
        "\n".join(
            [
                _connect("Nov 07 22:51:00.000", 5),
                _close("Nov 07 22:51:00.300", 5),
                "NOTICE    Nov 07 22:51:01.000 [1]: Maximum number of connections reached. Refusing new connections.",
            ]
        )
        + "\n"
    )
    chat.write_text(
        "\n".join(
            [
                _connect("Nov 07 22:00:00.000", 9),
                "INFO      Nov 07 22:10:00.000 [1]: Idle Timeout (after poll)",
                _close("Nov 07 22:10:00.000", 9),
            ]
        )
        + "\n"
    )
    text = egress.render_prometheus([agent, chat])
    assert "fabrikant_egress_max_clients_refused_total{} 1" in text
    assert "fabrikant_egress_idle_timeouts_total{} 1" in text
    assert "# TYPE fabrikant_egress_connection_seconds histogram" in text
    assert 'fabrikant_egress_connection_seconds_bucket{le="0.5"} 1' in text
    assert 'fabrikant_egress_connection_seconds_bucket{le="600.0"} 2' in text
    assert 'fabrikant_egress_connection_seconds_bucket{le="+Inf"} 2' in text
    assert "fabrikant_egress_connection_seconds_count{} 2" in text
    assert "fabrikant_egress_connection_seconds_sum{} 600.3" in text
