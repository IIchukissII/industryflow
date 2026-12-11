# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every database client verifies the server, not merely encrypts (ADR-0017 dec 1): each Compose service that
reaches TimescaleDB is given a TLS mode, every mode it is given defaults to verify-full, and every client's own
default, when the mode is unset, is verify-full. Read in Compose; the chart's clients are not read here."""
from __future__ import annotations

import re

from _repo import ROOT, load_yaml

# The parts of the system model this check verifies: the database's clients.
PARTS = ("db-migrate", "api-gateway", "ml-service-api", "alert-service-detector", "notebook-hub",
         "notebook-sql-proxy", "postgres-exporter", "db-backup", "restore-rehearsal", "cold-export",
         "tenant-delete", "tenant-usage", "tracking-collect", "spark-streaming", "spark-aggregations", "mlflow",
         "cold-export-schema-ready", "tenant-delete-schema-ready", "tenant-usage-schema-ready",
         "tracking-collect-schema-ready", "restore-rehearsal-schema-ready")

# A mode's default in Compose (${DB_SSLMODE:-x}) or in a URI (sslmode=x), and in code
# (os.getenv("..SSLMODE") or "x", os.getenv("..SSLMODE", "x"), os.environ.get("..SSLMODE", "x")).
COMPOSE_DEFAULT = re.compile(r"\$\{\w*SSLMODE:-([\w-]+)\}|sslmode=([\w-]+)")
CODE_DEFAULT = re.compile(r"""\w*SSLMODE"\)\s*or\s*"([\w-]+)"|\w*SSLMODE",\s*"([\w-]+)\"""")


def _env(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) if "=" in e else (e, "") for e in env)
    return {k: str(v) for k, v in env.items()}


def test_every_compose_database_client_is_given_a_verifying_mode():
    unverified, without, checked = [], [], []
    for name, service in load_yaml("docker-compose.yml")["services"].items():
        env = _env(service)
        client = any(k in ("DB_HOST", "PGHOST") or k.endswith("_DB_HOST") for k in env) or any(
            "timescaledb:" in v for v in env.values())
        modes = [m for v in env.values() for m in COMPOSE_DEFAULT.findall(v)]
        if client and not modes:
            without.append(name)
        if client or modes:
            checked.append(name)
        unverified += [f"{name}: {a or b}" for a, b in modes if (a or b) not in ("verify-full",) and "$" not in (a or b)]
    assert without == [], f"database clients given no TLS mode: {without}"
    assert set(PARTS) == set(checked), "the parts this check names are the clients it reads"
    assert unverified == [], f"TLS modes that do not verify the server: {unverified}"


def test_every_clients_own_default_verifies_the_server():
    found, wrong = 0, []
    for f in sorted(ROOT.glob("services/**/*.py")):
        if "/tests/" in str(f):
            continue
        for a, b in CODE_DEFAULT.findall(f.read_text()):
            found += 1
            if (a or b) != "verify-full":
                wrong.append(f"{f.relative_to(ROOT)}: {a or b}")
    assert found >= 9, "the clients' own defaults are read"
    assert wrong == []
