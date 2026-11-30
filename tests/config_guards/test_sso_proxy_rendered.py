# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The chart's SSO proxy, rendered: the one configuration (services/notebook_hub/sso-nginx.conf), and the
values it takes pointing at what the chart runs. A value naming a Service or port the chart does not
render fails every notebook request at the proxy, which no template text check sees.
"""
from __future__ import annotations

import re

from _repo import ROOT, helm_template
from test_chart_measured_resources import FULL

CONF = (ROOT / "services" / "notebook_hub" / "sso-nginx.conf").read_text()


def _rendered():
    docs = helm_template(*FULL)
    by = {(d.get("kind"), d.get("metadata", {}).get("name", "")): d for d in docs if d}
    return docs, by


def test_the_configmap_is_the_one_configuration():
    docs, _ = _rendered()
    cms = [d for d in docs if d and d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("notebook-sso")]
    assert len(cms) == 1 and cms[0]["data"]["nginx.conf.template"].strip() == CONF.strip()


def test_the_proxy_reaches_the_services_the_chart_runs():
    docs, by = _rendered()
    sso = next(d for d in docs if d and d["kind"] == "Deployment" and d["metadata"]["name"].endswith("notebook-sso"))
    c = sso["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in c["env"]}
    ports = {s["metadata"]["name"]: {p["port"] for p in s["spec"]["ports"]}
             for (k, _), s in by.items() if k == "Service"}

    def target(url):
        m = re.fullmatch(r"http://([a-z0-9-]+):(\d+)(/.*)?", url)
        assert m, url
        return m.group(1), int(m.group(2)), m.group(3) or ""

    for name, path in (("NOTEBOOK_SSO_VERIFY_URL", "/auth/verify"), ("NOTEBOOK_SSO_ENTRY_URL", "/auth/notebook-entry"),
                       ("NOTEBOOK_SSO_HUB_URL", "")):
        host, port, got = target(env[name])
        assert port in ports.get(host, set()), f"{name}: no Service {host} on {port}"
        assert got == path, f"{name}: {got!r}"
    assert int(env["NOTEBOOK_SSO_PORT"]) in {p["containerPort"] for p in c["ports"]}
    assert env["NOTEBOOK_SSO_RESOLVER"]
    assert env["NGINX_ENVSUBST_OUTPUT_DIR"] == "/etc/nginx" and env["NGINX_ENVSUBST_FILTER"] == "^NOTEBOOK_"
    taken = set(re.findall(r"\$\{(NOTEBOOK_[A-Z_]+)\}", CONF))
    assert {n for n in (e["name"] for e in c["env"]) if n.startswith("NOTEBOOK_")} == taken
