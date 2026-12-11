# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every service's request-latency histogram resolves the pass criterion: each instrumented app takes the
shared buckets, and the buckets bracket the criterion's ingest p95 finely enough to read it."""
from __future__ import annotations

import ast
import tomllib

from _repo import ROOT
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS

# The pass criterion: the ingest p95 at the device (ADR-0051 dec 7), as the performance model holds it.
CRITERION_S = tomllib.loads((ROOT / "deploy" / "performance-model.toml").read_text())["criteria"]["p95_ms"] / 1000

# The parts of the system model this check verifies: every part built with the shared library.
PARTS = ("libs/industryflow_contracts",)


def _instrument_calls(tree):
    """Every ``.instrument(...)`` call in a module that imports the instrumentator, in whatever form."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "instrument":
            yield node


def test_every_instrumented_service_takes_the_shared_buckets():
    seen = []
    for f in ROOT.glob("services/**/*.py"):
        text = f.read_text()
        if "/tests/" in str(f) or "prometheus_fastapi_instrumentator" not in text:
            continue
        for call in _instrument_calls(ast.parse(text)):
            seen.append(f)
            kw = {k.arg: k.value for k in call.keywords}
            assert isinstance(kw.get("latency_lowr_buckets"), ast.Name) and \
                kw["latency_lowr_buckets"].id == "REQUEST_LATENCY_BUCKETS", f.relative_to(ROOT)
    assert seen, "no instrumented service found"


def test_the_buckets_bracket_the_criterion_within_a_factor_of_two_and_a_half():
    b = sorted(REQUEST_LATENCY_BUCKETS)
    assert CRITERION_S in b and b[0] <= 0.005 and b[-1] >= 10
    assert all(hi / lo <= 2.5 + 1e-9 for lo, hi in zip(b, b[1:])), b
