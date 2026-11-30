# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every long-running service is watched, and what watches it from inside is in the budget.

A service is watched by its healthcheck (Compose's or its image's) or, where its image has nowhere to run
one, by Prometheus scraping it, which IndustryFlowTargetDown raises when a target stops answering. A
healthcheck runs inside its container every interval and is charged to it (ADR-0050 dec 3): each is in the
budget, an interpreter as probe = "python" and any other probe as its measured probe_mib, and none starts a
JVM, whose start costs the broker tens of MiB and a processor's second every interval.
"""
from __future__ import annotations

import datetime
import re
import tomllib

import yaml
from _repo import ROOT

COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
NEED = tomllib.loads((ROOT / "deploy" / "host-memory.toml").read_text())
PROMETHEUS = yaml.safe_load((ROOT / "infrastructure" / "prometheus" / "prometheus.yml").read_text())
RULES = (ROOT / "infrastructure" / "prometheus" / "rules" / "platform.yml").read_text()
JVM_TOOLS = re.compile(r"\b(java|kafka-[a-z-]+(\.sh)?|zookeeper-shell|jcmd)\b")


def _long_running():
    return {n for n, s in COMPOSE.items()
            if s.get("restart") not in (None, "no") and s.get("command") not in (True, "true", ["true"])}


def _healthcheck(name: str) -> str | None:
    """The service's healthcheck command, Compose's or else its image's HEALTHCHECK."""
    hc = COMPOSE[name].get("healthcheck")
    if hc and not hc.get("disable"):
        test = hc["test"]
        return " ".join(test) if isinstance(test, list) else test
    build = COMPOSE[name].get("build")
    if isinstance(build, dict):
        dockerfile = ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
        m = re.search(r"^HEALTHCHECK(?:[^\n]*\\\n)*[^\n]*", dockerfile.read_text(), flags=re.M)
        if m:
            return m.group(0)
    return None


def _scraped() -> set[str]:
    hosts = set()
    for job in PROMETHEUS["scrape_configs"]:
        for static in job.get("static_configs", []):
            hosts |= {t.split(":")[0] for t in static["targets"]}
    return hosts


def test_the_target_down_alert_covers_every_scrape_target():
    assert re.search(r"alert: IndustryFlowTargetDown\s+expr: up\{platform=\"industryflow\"\} == 0", RULES)


def test_every_long_running_service_is_watched():
    unwatched = sorted(n for n in _long_running() if _healthcheck(n) is None and n not in _scraped())
    assert not unwatched, f"no healthcheck and no scrape target: {unwatched}"


def test_every_healthcheck_is_in_the_budget():
    """Both sides: a probe the budget does not count stops its container at the probe; a count for a probe
    that no longer runs holds memory for nothing."""
    wrong = []
    for name in sorted(_long_running()):
        test, need = _healthcheck(name), NEED["services"].get(name, {})
        if test is None:
            if "probe" in need or "probe_mib" in need:
                wrong.append(f"{name}: counted, not probed")
        elif "python" in test:
            if need.get("probe") != "python":
                wrong.append(f"{name}: a Python probe not counted as one")
        elif int(need.get("probe_mib", 0)) <= 0:
            wrong.append(f"{name}: its probe ({test[:60]}...) is not in the budget")
    assert not wrong, wrong


def test_no_healthcheck_starts_a_jvm():
    for name in sorted(_long_running()):
        test = _healthcheck(name)
        assert not (test and JVM_TOOLS.search(test)), f"{name}: its healthcheck starts a JVM: {test}"


def test_every_probe_cost_is_dated():
    assert isinstance(NEED["probe"]["measured"], datetime.date)
    assert isinstance(NEED["probe"]["probe_mib_measured"], datetime.date)
