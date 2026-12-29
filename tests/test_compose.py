"""Root compose.yaml: the SonarQube database volume must persist the actual PGDATA directory."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "compose.yaml"

# postgres:17 declares VOLUME /var/lib/postgresql/data and defaults PGDATA to it (issue #530).
POSTGRES_17_IMAGE = "postgres:17"
POSTGRES_17_PGDATA = "/var/lib/postgresql/data"


def test_db_mounts_named_volume_at_postgres_pgdata():
    compose = yaml.safe_load(COMPOSE.read_text())
    db = compose["services"]["db"]
    assert db["image"] == POSTGRES_17_IMAGE
    mounts = db["volumes"]
    assert f"postgresql:{POSTGRES_17_PGDATA}" in mounts, f"expected postgresql:{POSTGRES_17_PGDATA}, got {mounts}"
    assert f"postgresql:{POSTGRES_17_PGDATA.rsplit('/', 1)[0]}" not in mounts, "parent mount shadows PGDATA"
    assert "postgresql" in compose["volumes"]
