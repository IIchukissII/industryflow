# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The chart's first-run superuser has the password the deployment sets (ADR-0004 dec 11), never the
published default: behind an Ingress whoever signs in first with the default takes the platform. The API
gateway reads it from its own Secret, and the chart refuses to render while it is a placeholder."""

from __future__ import annotations

import shutil
import subprocess

import yaml
from _repo import CHART, helm_template

# The parts of the system model this check verifies.
PARTS = ("api-gateway",)


def _gateway_env() -> dict[str, dict]:
    for doc in helm_template():
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"].endswith("api-gateway"):
            return {e["name"]: e for c in doc["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
    raise AssertionError("no api-gateway Deployment in the render")


def test_the_gateway_reads_the_first_run_password_from_its_secret():
    env = _gateway_env()
    assert "secretKeyRef" in env["PLATFORM_ADMIN_PASSWORD"]["valueFrom"]


def test_the_chart_refuses_the_placeholder_first_run_password():
    helm = shutil.which("helm")
    assert helm, "helm is required for the chart guards"
    out = subprocess.run([helm, "template", "if", str(CHART)], capture_output=True, text=True)
    assert out.returncode != 0
    # Every other placeholder set, the first-run password alone still refuses the render.
    data = yaml.safe_load((CHART / "values.yaml").read_text())["secrets"]["data"]
    sets = [a for k, v in data.items() if str(v).startswith("CHANGE_ME") and k != "PLATFORM_ADMIN_PASSWORD"
            for a in ("--set", f"secrets.data.{k}=guard-{k.lower()}")]
    out = subprocess.run([helm, "template", "if", str(CHART), *sets], capture_output=True, text=True)
    assert out.returncode != 0 and "secrets.data.PLATFORM_ADMIN_PASSWORD" in out.stderr, out.stderr[-500:]
    ok = subprocess.run([helm, "template", "if", str(CHART), *sets,
                         "--set", "secrets.data.PLATFORM_ADMIN_PASSWORD=guard-first-run"], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr[-500:]
