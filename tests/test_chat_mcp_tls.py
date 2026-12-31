"""TLS on the chat MCP listener (#365): certificate, verification through a tunnel, renewal, and the CLIs' trust."""

import contextlib
import datetime as dt
import functools
import http.client
import ipaddress
import os
import select
import socket
import ssl
import subprocess
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from helpers import not_none

from fabrikant import egress, llm_cli
from fabrikant.copilot import mcp_http
from fabrikant.k8s import manifests, netcheck, proxyconfig
from fabrikant.k8s.request import PodRequest
from fabrikant.k8s.settings import K8sSettings, SettingsError


def _pem(cert) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class CA:
    """A private CA that issues listener certificates for ``localhost``."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test ca")])
        self.cert = self._sign(self.name, self.key.public_key(), ca=True)
        self.pem = _pem(self.cert)

    def _sign(self, subject, public_key, *, ca: bool):
        now = dt.datetime.now(dt.UTC)
        usage = dict.fromkeys(
            ("content_commitment", "key_encipherment", "data_encipherment", "key_agreement"), False
        ) | {
            "digital_signature": True,
            "key_cert_sign": ca,
            "crl_sign": ca,
            "encipher_only": False,
            "decipher_only": False,
        }
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(**usage), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )
        if not ca:
            names = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        return builder.sign(self.key, hashes.SHA256())

    def issue(self, directory: Path) -> int:
        """Write ``tls.crt`` and ``tls.key``; returns the serial number."""
        key = ec.generate_private_key(ec.SECP256R1())
        cert = self._sign(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "listener")]), key.public_key(), ca=False)
        (directory / "tls.crt").write_text(_pem(cert))
        (directory / "tls.key").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        return cert.serial_number


@pytest.fixture
def ca():
    return CA()


@pytest.fixture
def tls_env(ca, tmp_path, monkeypatch):
    """The listener's TLS settings with files of ``ca``."""
    ca.issue(tmp_path)
    (tmp_path / "ca.crt").write_text(ca.pem)
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv(mcp_http.TLS_CERT_VAR, str(tmp_path / "tls.crt"))
    monkeypatch.setenv(mcp_http.TLS_KEY_VAR, str(tmp_path / "tls.key"))
    monkeypatch.setenv(egress.CHAT_MCP_CA_VAR, str(tmp_path / "ca.crt"))
    monkeypatch.setenv(egress.CHAT_MCP_URL_VAR, "https://localhost:8766")
    return tmp_path


@pytest.fixture
def port(tls_env):
    server = not_none(mcp_http.start_listener(("127.0.0.1", 0)))
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _client_context(ca_pem: str) -> ssl.SSLContext:
    context = ssl.create_default_context(cadata=ca_pem)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _status(port: int, ca_pem: str) -> int:
    conn = http.client.HTTPSConnection("localhost", port, timeout=5, context=_client_context(ca_pem))
    try:
        conn.request("POST", mcp_http.PATH, body=b"")
        return conn.getresponse().status
    finally:
        conn.close()


def _served_serial(port: int, ca_pem: str) -> int:
    context = _client_context(ca_pem)
    with (
        socket.create_connection(("127.0.0.1", port), timeout=5) as raw,
        context.wrap_socket(raw, server_hostname="localhost") as s,
    ):
        return x509.load_der_x509_certificate(not_none(s.getpeercert(binary_form=True))).serial_number


@pytest.fixture
def tunnel():
    """A CONNECT proxy that records every byte it forwards → ``(address, recorded)``."""
    recorded = bytearray()
    server = socket.create_server(("127.0.0.1", 0))

    def pump(client):
        with client, contextlib.suppress(OSError):  # a check that refuses the certificate resets the connection
            head = b""
            while b"\r\n\r\n" not in head:
                if not (chunk := client.recv(1024)):
                    return
                head += chunk
            host, _, target_port = head.split(b" ")[1].decode().partition(":")
            with socket.create_connection((host, int(target_port)), timeout=5) as upstream:
                client.sendall(b"HTTP/1.0 200 Connection established\r\n\r\n")
                while True:
                    for s in select.select([client, upstream], [], [], 5)[0] or [None]:
                        if s is None or not (data := s.recv(65536)):
                            return
                        recorded.extend(data)
                        (upstream if s is client else client).sendall(data)

    def serve():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=pump, args=(client,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname(), recorded
    server.close()


def test_the_listener_speaks_only_tls(port, ca, capfd):
    assert _status(port, ca.pem) == 401  # the endpoint's own answer without a token
    with pytest.raises(ssl.SSLCertVerificationError):
        _status(port, CA().pem)
    plain = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    with pytest.raises((http.client.HTTPException, OSError)):
        plain.request("POST", mcp_http.PATH, body=b"")
        plain.getresponse()
    assert "Traceback" not in capfd.readouterr().err  # a client that gives up is no server error


def test_a_silent_client_does_not_block_others(port, ca):
    with socket.create_connection(("127.0.0.1", port)):
        assert _status(port, ca.pem) == 401


def test_a_renewed_certificate_is_served_without_a_restart(port, ca, tls_env):
    before = _served_serial(port, ca.pem)
    renewed = ca.issue(tls_env)
    for name in ("tls.crt", "tls.key"):  # a coarse file clock could keep the old stamp
        os.utime(tls_env / name, (2_000_000_000, 2_000_000_000))
    assert _served_serial(port, ca.pem) == renewed != before
    (tls_env / "tls.crt").write_text("broken")
    assert _served_serial(port, ca.pem) == renewed  # an unusable file keeps the last good certificate


def test_the_pod_check_verifies_the_listener_through_the_tunnel(port, ca, tunnel):
    proxy, recorded = tunnel
    url = f"https://localhost:{port}"

    def check(pem, target=url):
        return netcheck.mcp_reachable(proxy, target, functools.partial(netcheck._via_proxy, ca=pem))

    assert check(ca.pem).ok
    assert b"/api/chat/mcp" not in recorded and b"fabrikant" not in recorded  # the proxy sees only ciphertext
    wrong = check(CA().pem)
    assert not wrong.ok and "certificate verify failed" in wrong.detail


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({mcp_http.TLS_KEY_VAR: ""}, mcp_http.TLS_KEY_VAR),
        ({egress.CHAT_MCP_URL_VAR: "http://localhost:8766"}, "https://"),
        ({egress.CHAT_MCP_CA_VAR: "/does/not/exist"}, egress.CHAT_MCP_CA_VAR),
        (
            {mcp_http.TLS_CERT_VAR: "", mcp_http.TLS_KEY_VAR: "", egress.CHAT_MCP_URL_VAR: "http://localhost:8766"},
            egress.CHAT_MCP_CA_VAR,
        ),
    ],
)
def test_incomplete_settings_are_refused_at_start(tls_env, monkeypatch, changes, message):
    for name, value in changes.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        mcp_http.check_config()


def test_an_unusable_certificate_is_refused_at_start(tls_env):
    (tls_env / "tls.crt").write_text("not a certificate")
    with pytest.raises(ValueError, match=mcp_http.TLS_CERT_VAR):
        mcp_http.start_listener(("127.0.0.1", 0))


@pytest.mark.parametrize("name", ["tls.crt", "tls.key"])
def test_a_missing_certificate_file_is_refused_at_start(tls_env, name):
    (tls_env / name).unlink()
    with pytest.raises(ValueError, match=mcp_http.TLS_CERT_VAR):
        mcp_http.start_listener(("127.0.0.1", 0))


def test_a_port_in_use_is_not_reported_as_a_certificate_problem(tls_env):
    with socket.create_server(("127.0.0.1", 0)) as taken, pytest.raises(OSError):
        mcp_http.start_listener(("127.0.0.1", taken.getsockname()[1]))


def test_an_encrypted_key_is_refused_without_a_prompt(tls_env):
    key = serialization.load_pem_private_key((tls_env / "tls.key").read_bytes(), None)
    (tls_env / "tls.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret"),
        )
    )
    with pytest.raises(ValueError, match=mcp_http.TLS_KEY_VAR):
        mcp_http.start_listener(("127.0.0.1", 0))


def test_an_https_url_without_a_certificate_warns(tls_env, monkeypatch, caplog):
    for name in (mcp_http.TLS_CERT_VAR, mcp_http.TLS_KEY_VAR):
        monkeypatch.delenv(name)
    server = not_none(mcp_http.start_listener(("127.0.0.1", 0)))
    try:
        assert mcp_http.listener_url(server).startswith("http://127.0.0.1:")
        assert mcp_http.TLS_CERT_VAR in caplog.text
    finally:
        server.shutdown()
        server.server_close()


def test_a_timeout_of_the_request_is_answered_and_logged(port, ca, monkeypatch, caplog):
    """Not logged away as a failed TLS connection."""

    def handle(*_):
        raise TimeoutError

    monkeypatch.setattr(mcp_http, "handle", handle)
    assert _status(port, ca.pem) == 504
    assert [r.levelname for r in caplog.records if "not answered within" in r.message] == ["WARNING"]


@pytest.mark.parametrize("content", [b"", b"\n", "# Prüfstelle\n".encode()])
def test_an_empty_or_non_ascii_ca_file_is_refused(tls_env, content, ca):
    (tls_env / "ca.crt").write_bytes(content + (ca.pem.encode() if content.strip() else b""))
    with pytest.raises(ValueError, match=egress.CHAT_MCP_CA_VAR):
        egress.chat_mcp_ca()


def test_the_pod_check_refuses_another_host_name_and_reports_a_refused_tunnel(port, ca, tunnel):
    proxy, _ = tunnel
    via = functools.partial(netcheck._via_proxy, ca=ca.pem)
    wrong = netcheck.mcp_reachable(
        proxy, f"https://127.1:{port}", via
    )  # reaches 127.0.0.1, not a name of the certificate
    assert not wrong.ok and "mismatch" in wrong.detail.lower()
    with socket.create_server(("127.0.0.1", 0)) as refusing:

        def refuse():
            client, _ = refusing.accept()
            with client:
                client.recv(1024)
                client.sendall(b"HTTP/1.0 403 Access violation\r\n\r\n")

        threading.Thread(target=refuse, daemon=True).start()
        refused = netcheck.mcp_reachable(refusing.getsockname(), f"https://localhost:{port}", via)
    assert not refused.ok and "403" in refused.detail


def test_a_private_key_never_passes_as_the_ca(tls_env, monkeypatch, ca):
    (tls_env / "both.pem").write_text(ca.pem + (tls_env / "tls.key").read_text())
    monkeypatch.setenv(egress.CHAT_MCP_CA_VAR, str(tls_env / "both.pem"))
    with pytest.raises(ValueError, match="PRIVATE KEY"):
        egress.chat_mcp_ca()


@pytest.mark.parametrize(
    ("url", "ports"),
    [
        ("http://mcp.example:8766", ()),
        ("https://mcp.example:8766", (8766,)),
        ("https://mcp.example", ()),
        ("https://mcp.example:443", ()),
        ("", ()),
    ],
)
def test_only_an_https_endpoint_opens_a_tunnel_port(url, ports, tmp_path, monkeypatch):
    assert egress.chat_mcp_connect_ports({egress.CHAT_MCP_URL_VAR: url}) == ports
    monkeypatch.setenv(egress.CHAT_MCP_URL_VAR, url)
    for profile in ([], ["--profile", "chat"]):
        assert proxyconfig.main([*profile, str(tmp_path)]) == 0
        conf = (tmp_path / "tinyproxy.conf").read_text()
        assert ("ConnectPort 8766" in conf) == bool(ports and profile)


def test_the_chat_pod_gate_gets_the_ca(tls_env, ca):
    env = {
        "FABRIKANT_K8S_NAMESPACE": "ns",
        "FABRIKANT_K8S_INSTALLATION": "i",
        "FABRIKANT_K8S_PROXY_URL": "http://10.0.0.8:8888",
        "FABRIKANT_K8S_CHAT_PROXY_URL": "http://10.0.0.9:8888",
        "FABRIKANT_K8S_GATE_IMAGE": "g",
        egress.CHAT_MCP_CA_VAR: str(tls_env / "ca.crt"),
    }
    settings = K8sSettings.from_env(env)
    assert settings.chat_mcp_ca == ca.pem
    req = PodRequest(
        session_id="s", image="i", ref="r", cmd=("c",), env_keys=(), in_bundle="b", out_dir="o",
        profile="chat", mcp_url="https://mcp:8766", mcp_ca=ca.pem,
    )  # fmt: skip
    gate = {e["name"]: e["value"] for e in manifests.gate_container(settings, req)["env"]}
    assert gate[netcheck.MCP_CA_ENV] == ca.pem
    with pytest.raises(SettingsError, match=egress.CHAT_MCP_CA_VAR):
        K8sSettings.from_env(env | {egress.CHAT_MCP_CA_VAR: "/does/not/exist"})


@pytest.mark.parametrize("own_ca", [False, True])
@pytest.mark.parametrize("with_ca", [False, True])
def test_the_cli_trusts_the_ca_besides_its_own(ca, tmp_path, monkeypatch, with_ca, own_ca):
    """Runs the real wrapper with a stand-in command: what the CLI would find in its environment."""
    monkeypatch.setattr(llm_cli, "MCP_CONFIG_PATH", str(tmp_path / "mcp.json"))
    access = llm_cli.McpAccess("https://h.example:1/api/chat/mcp", "tok", (), ca=ca.pem if with_ca else "")
    backend = llm_cli._with_mcp(llm_cli._ClaudeChat("m", "f", access), access, True)
    assert (llm_cli.MCP_CA_ENV in backend.extra_env) == with_ca
    env = {"PATH": os.environ["PATH"], **backend.extra_env}
    if own_ca:
        (tmp_path / "own.pem").write_text("OWN")
        env["NODE_EXTRA_CA_CERTS"] = str(tmp_path / "own.pem")
    cmd = access.wrap(
        llm_cli._CLAUDE_MCP_FORMAT,
        ["sh", "-c", 'cat "${NODE_EXTRA_CA_CERTS:-/dev/null}"; echo "$FABRIKANT_CHAT_MCP_TOKEN"'],
    )
    cmd = [arg.replace(llm_cli.MCP_CA_PATH, str(tmp_path / "ca.pem")) for arg in cmd]
    out = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True).stdout
    assert (ca.pem.strip() in out) == with_ca and ("OWN" in out) == own_ca
    assert "tok" not in out and "tok" in (tmp_path / "mcp.json").read_text()
