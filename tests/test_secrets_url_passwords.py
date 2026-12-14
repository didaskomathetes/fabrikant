"""Passwords inside URL values are masked, whatever the variable is called."""

import pytest

from fabrikant import secrets

PASSWORD = "Dummy-Pw-5f3a9c"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"postgresql+psycopg://fab:{PASSWORD}@db.example:5432/fabrikant", PASSWORD),
        (f"postgresql://:{PASSWORD}@db.example/x", PASSWORD),
        (f"http://user:{PASSWORD}@proxy.example:8888", PASSWORD),
        ("postgresql://u:pa/ss#wo?rd@12@db.example/x", "pa/ss#wo?rd@12"),
        (f"postgresql://db.example/x?user=u&password={PASSWORD}&sslmode=require", PASSWORD),
    ],
)
def test_url_password_is_masked_without_masking_the_rest(monkeypatch, url, expected):
    monkeypatch.setenv("FABRIKANT_DB_URL", url)
    monkeypatch.setattr(secrets, "_env_secrets", secrets._scan_environ())

    masked = secrets._redact(f"url={url} password={expected}")

    assert expected not in masked
    assert "db.example" in masked or "proxy.example" in masked


def test_percent_encoded_password_is_masked_in_both_forms(monkeypatch):
    monkeypatch.setenv("FABRIKANT_DB_URL", "postgresql://u:p%40ssw0rd%21@db.example/x")
    monkeypatch.setattr(secrets, "_env_secrets", secrets._scan_environ())

    assert secrets._redact("p%40ssw0rd%21 and p@ssw0rd!") == "[REDACTED] and [REDACTED]"


@pytest.mark.parametrize(
    "value",
    [
        "sqlite:////var/lib/fabrikant/fabrikant.db",
        "postgresql://user@db.example/x",
        "https://example.org/a:b@c",
        "https://db.example:5432/path",
        "not a url: with@sign",
        "postgresql://u:short@db.example/x",
        "http://host.example:8080/user@foo.com",
        "https://api.example:8443/v1?mail=someone@b.c",
        "https://[2001:db8::1]:8443/scope/pkg@1.2.3",
        "https://example.org?filter=from:somebody@b.c",
    ],
)
def test_values_without_a_maskable_password(value):
    assert secrets._secret_values("FABRIKANT_DB_URL", value) == []


def test_url_password_from_an_env_file_is_masked(monkeypatch, tmp_path):
    env_file = tmp_path / "fabrikant.env"
    env_file.write_text(f"FABRIKANT_DB_URL=postgresql://u:{PASSWORD}@db.example/x\n")
    monkeypatch.setattr(secrets, "_EXTRA_SECRET_FILES", [env_file])
    monkeypatch.setattr(secrets, "_extra_secrets_cache", None)

    assert secrets._redact(f"got {PASSWORD}") == "got [REDACTED]"


def test_password_of_a_registered_url_value_is_masked_on_its_own(monkeypatch):
    """Spec env and step identity values are registered whole; their URL password must not slip through alone."""
    monkeypatch.setattr(secrets, "_runtime_secrets", [f"postgresql://u:{PASSWORD}@db.example/x"])

    assert secrets._redact(f"password {PASSWORD}") == "password [REDACTED]"
