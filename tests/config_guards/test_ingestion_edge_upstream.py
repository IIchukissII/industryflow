# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The device edge reaches the ingestion service through one kept-alive, re-resolving pool, and its
connections and descriptors are sized from the ingest path's bound (ADR-0052 dec 3).

A connection per request (a variable proxy_pass) leaves a TIME_WAIT socket each and exhausts the
edge's ephemeral ports under load: connect() fails with "Address not available" and devices get 502.
A static name without `resolve` pins the address nginx saw at start and strands the edge when
ingestion-service is recreated. Every proxy_pass must use the pool, and each location must speak
HTTP/1.1 without a Connection header, or nginx closes the upstream connection after each request.
"""

from __future__ import annotations

import re

import yaml
from _repo import ROOT

# The parts of the system model this check verifies.
PARTS = ("ingestion-edge", "ingestion-service")

EDGE = ROOT / "services" / "ingestion_edge"
CONF = (EDGE / "nginx.conf").read_text()
MAIN = (EDGE / "nginx-main.conf").read_text()
SIZED = ("INGESTION_EDGE_UPSTREAM_KEEPALIVE", "INGESTION_EDGE_WORKER_CONNECTIONS", "INGESTION_EDGE_OPEN_FILES",
         "INGESTION_EDGE_KEEPALIVE")
CODE = "\n".join(line.split("#", 1)[0] for line in CONF.splitlines())


def _upstream(name: str) -> str:
    m = re.search(r"upstream\s+" + name + r"\s*\{(.*?)^\}", CODE, re.S | re.M)
    assert m, f"no upstream {name} block"
    return m.group(1)


def _locations() -> list[str]:
    return re.findall(r"location[^{]*\{((?:[^{}]|\{[^{}]*\})*)\}", CODE)


def test_the_pool_keeps_connections_alive_and_re_resolves():
    pool = _upstream("ingestion_service")
    assert re.search(r"^\s*zone\s+\S+\s+\S+;", pool, re.M), "resolve needs a shared zone"
    assert re.search(r"^\s*resolver\s+\S+", pool, re.M), "resolve needs a resolver"
    assert re.search(r"^\s*server\s+ingestion-service:\d+\s+resolve;", pool, re.M)
    # The bound on the readings in flight (ADR-0052 dec 3), derived by scripts/host-memory.py, never a size.
    assert re.search(r"^\s*keepalive\s+\$\{INGESTION_EDGE_UPSTREAM_KEEPALIVE\};", pool, re.M)
    # Below uvicorn's 5 s default, so nginx never reuses a connection the service is closing.
    timeout = re.search(r"^\s*keepalive_timeout\s+(\d+)s;", pool, re.M)
    assert timeout and int(timeout.group(1)) < 5


def test_every_proxy_pass_uses_the_pool_over_http_1_1():
    proxied = [loc for loc in _locations() if "proxy_pass" in loc]
    assert proxied, "no proxied location found"
    for loc in proxied:
        assert re.search(r"proxy_pass\s+http://ingestion_service;", loc), loc
        assert re.search(r"proxy_http_version\s+1\.1;", loc), loc
        assert re.search(r'proxy_set_header\s+Connection\s+"";', loc), loc


def test_the_edge_takes_its_connections_and_descriptors_from_the_bound():
    main = "\n".join(line.split("#", 1)[0] for line in MAIN.splitlines())
    assert re.search(r"^worker_rlimit_nofile\s+\$\{INGESTION_EDGE_OPEN_FILES\};", main, re.M)
    assert re.search(r"^\s*worker_connections\s+\$\{INGESTION_EDGE_WORKER_CONNECTIONS\};", main, re.M)
    # The device server logs in the format the main configuration defines, and is included by it.
    assert "log_format  main" in main and "include /etc/nginx/conf.d/*.conf;" in main


def test_compose_renders_both_templates_with_the_derived_variables_only():
    edge = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["ingestion-edge"]
    mounts = {v.split(":")[1] for v in edge["volumes"]}
    assert "/etc/nginx/templates/nginx.conf.template" in mounts
    assert "/etc/nginx/templates/conf.d/default.conf.template" in mounts
    env = edge["environment"]
    assert env["NGINX_ENVSUBST_OUTPUT_DIR"] == "/etc/nginx"
    # Only the edge's own variables are substituted: nginx's $host, $status and the rest stay nginx's.
    assert env["NGINX_ENVSUBST_FILTER"] == "^INGESTION_EDGE_"
    for var in SIZED:
        assert env[var] == f"${{{var}:?run scripts/host-memory.py}}"
    used = set(re.findall(r"\$\{(\w+)\}", CONF + MAIN))
    assert used == set(SIZED), used


def test_compose_gives_the_edge_the_weight_the_model_derives_never_a_limit():
    """ADR-0051 dec 7, ADR-0052 dec 3: the edge's processor is a weight; a limit throttles its bursts."""
    edge = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["ingestion-edge"]
    assert edge["cpu_shares"] == "${INGESTION_EDGE_CPU_SHARES:?run scripts/host-memory.py}"
    assert not {"cpus", "cpu_quota", "cpu_period"} & set(edge)


def test_the_edge_keeps_a_connection_for_the_derived_time():
    assert re.search(r"^\s*keepalive_timeout\s+\$\{INGESTION_EDGE_KEEPALIVE\};", MAIN, re.M)


def test_the_retry_interval_is_the_deployments():
    """ADR-0052 dec 1: the interval a refusal names is derived with the bound, never a constant."""
    ingestion = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["ingestion-service"]
    env = ingestion["environment"]
    assert env["INGESTION_RETRY_AFTER_SECONDS"] == "${INGESTION_RETRY_AFTER_SECONDS:?run scripts/host-memory.py}"
    admission = (ROOT / "services" / "ingestion_service" / "admission.py").read_text()
    assert not re.search(r"^RETRY_AFTER_SECONDS\s*=", admission, re.M)


def test_every_processor_share_is_the_allotments():
    """ADR-0053 dec 4: a service's processor share is written by the evaluation, never by hand: each part that
    names a share variable gives it to all its services, Compose asks for exactly it, with no default."""
    import tomllib
    model = tomllib.loads((ROOT / "deploy" / "performance-model.toml").read_text())
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    weighted = {s: p["shares_var"] for p in model["parts"].values() if "shares_var" in p for s in p["services"]}
    assert set(weighted.values()) >= {"INGESTION_EDGE_CPU_SHARES", "SPARK_CPU_SHARES"}
    asked = {name: s["cpu_shares"] for name, s in services.items() if "cpu_shares" in s}
    assert asked == {s: f"${{{v}:?run scripts/host-memory.py}}" for s, v in weighted.items()}


def test_the_kernel_spreads_device_connections_over_the_workers():
    """ADR-0052 dec 3: each worker's slots are its share of the edge's, so connections must reach the workers
    evenly; with one accepting socket per worker the kernel spreads them by hash."""
    assert re.search(r"^\s*listen\s+8443\s+ssl\s+reuseport;", CODE, re.M)
