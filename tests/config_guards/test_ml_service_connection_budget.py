# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ml-service-api's database footprint fits its role's CONNECTION LIMIT, in both deployments.

Every uvicorn process opens its own asyncpg pool, so the most connections ml_service_user can open is
replicas x processes x the pool's max_size. Postgres refuses the excess with "too many connections for
role", an outage under load, not an error at deploy. The process count is the budget's (scripts/host-memory.py,
ADR-0050 dec 9), so a measurement that raises it is checked here against the role's limit; the chart's
autoscaler ceiling counts whether or not it is on.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib

from _repo import ROOT, load_yaml

# The parts of the system model this check verifies.
PARTS = ("ml-service-api", "db-migrate")

INIT = ROOT / "infrastructure" / "timescaledb" / "init-scripts"


def _role_limit() -> int:
    limit = None
    # Scripts run in filename order, so a later migration's limit is the one in force.
    for script in sorted(INIT.iterdir()):
        for n in re.findall(r"ALTER ROLE ml_service_user CONNECTION LIMIT (\d+)", script.read_text()):
            limit = int(n)
    assert limit is not None, "ml_service_user has no CONNECTION LIMIT"
    return limit


def _pool_max() -> int:
    src = (ROOT / "services" / "ml_service" / "api" / "main.py").read_text()
    assert src.count("create_pool(") == 1, "ml-service-api opens one pool; a second doubles the footprint"
    m = re.search(r"create_pool\((?:[^()]|\([^()]*\))*?max_size=(\d+)", src, re.S)
    assert m, "the pool's max_size is not a literal this guard reads"
    return int(m.group(1))


def _processes() -> int:
    """The most processes the budget gives ml-service-api: its count at the highest rate measured, above
    which no capacity is derived."""
    spec = importlib.util.spec_from_file_location("host_memory", ROOT / "scripts" / "host-memory.py")
    host_memory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host_memory)
    need = tomllib.loads((ROOT / "deploy" / "host-memory.toml").read_text())
    return int(host_memory.processes(need, int(need["reference"]["readings_per_second"]))["ML_SERVICE_WORKERS"])


def test_compose_fits_the_role_limit():
    # One ml-service-api container (fixed container_name).
    assert _processes() * _pool_max() <= _role_limit()


def test_the_chart_fits_the_role_limit_at_full_scale_out():
    values = load_yaml("deploy/helm/industryflow/values.yaml")
    app = values["apps"]["ml-service-api"]
    replicas = max(int(app.get("replicas", 1)), int((app.get("hpa") or {}).get("maxReplicas", 0)))
    processes = int(values["measuredResources"]["processes"]["ML_SERVICE_WORKERS"])
    assert processes == _processes()
    assert replicas * processes * _pool_max() <= _role_limit()
