# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A chart app the cluster probes is health-checked on the single host too (ADR-0009 dec 6).

Without a healthcheck Compose reports a wedged service as running, and a dependant cannot wait for it to
answer. The single-host check is compose's own or its image's HEALTHCHECK.
"""

from __future__ import annotations

import re

from _repo import CHART, ROOT, load_yaml

COMPOSE = load_yaml("docker-compose.yml")["services"]
APPS = load_yaml(str((CHART / "values.yaml").relative_to(ROOT)))["apps"]


def _health_checked(name: str) -> bool:
    service = COMPOSE[name]
    if service.get("healthcheck"):
        return True
    build = service.get("build")
    if not isinstance(build, dict):
        return False
    dockerfile = ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
    return bool(re.search(r"^HEALTHCHECK", dockerfile.read_text(), flags=re.M))


def _probed(app: dict) -> bool:
    return bool(app.get("probe") or app.get("livenessExec"))


def test_every_probed_app_is_health_checked_on_the_single_host():
    """Both sides, over the apps in both deployments: probed on the cluster iff health-checked by Compose."""
    both = [n for n in APPS if n in COMPOSE]
    assert both, "no chart app found in compose"
    probed = {n for n in both if _probed(APPS[n])}
    checked = {n for n in both if _health_checked(n)}
    assert probed == checked, (f"probed, not health-checked: {sorted(probed - checked)}; "
                               f"health-checked, not probed: {sorted(checked - probed)}")
