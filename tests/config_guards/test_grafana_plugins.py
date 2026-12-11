# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Grafana loads only the data sources it is given (ADR-0050 dec 1).

Every bundled data source with a backend runs as a process of its own from Grafana's start, whether or not a
data source of its type is provisioned, and each is part of the service's measured need; so Compose disables
the bundled ones. This guard holds the other side: no provisioned data source and no dashboard's data source
is of a disabled type. A backend that a newer Grafana bundles is not known here; it is seen by the next
measurement of the need, as a process in the container.
"""
from __future__ import annotations

import json

import yaml
from _repo import ROOT

# The parts of the system model this check verifies.
PARTS = ("grafana",)

PROVISIONING = ROOT / "infrastructure" / "grafana" / "provisioning"
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
# Grafana's own sources, built into the server, with no backend of their own.
BUILT_IN = {"grafana", "datasource", "-- Grafana --", "-- Mixed --", "-- Dashboard --"}


def _disabled() -> set[str]:
    value = COMPOSE["grafana"]["environment"]["GF_PLUGINS_DISABLE_PLUGINS"]
    return {p.strip() for p in value.split(",") if p.strip()}


def _provisioned() -> set[str]:
    sources = yaml.safe_load((PROVISIONING / "datasources.yml").read_text())["datasources"]
    return {s["type"] for s in sources}


def _dashboard_types() -> set[str]:
    types = set()

    def walk(node):
        if isinstance(node, dict):
            ds = node.get("datasource")
            if isinstance(ds, dict) and isinstance(ds.get("type"), str):
                types.add(ds["type"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    dashboards = sorted(PROVISIONING.glob("*.json"))
    assert dashboards, "no dashboards found: the guard is not reading them"
    for path in dashboards:
        walk(json.loads(path.read_text()))
    return types - BUILT_IN


def test_no_provisioned_data_source_is_disabled():
    provisioned = _provisioned()
    assert {"prometheus", "loki"} <= provisioned, "the guard is not reading the provisioning"
    assert not provisioned & _disabled(), f"disabled but provisioned: {sorted(provisioned & _disabled())}"


def test_every_dashboard_reads_a_provisioned_data_source():
    used = _dashboard_types()
    assert used, "no data source in the dashboards: the guard is not reading them"
    assert used <= _provisioned(), f"dashboards read types no data source provides: {sorted(used - _provisioned())}"
    assert not used & _disabled(), f"dashboards read disabled types: {sorted(used & _disabled())}"
