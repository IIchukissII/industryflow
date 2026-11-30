# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every service's request-latency histogram resolves the pass criterion: each instrumented app takes the
shared buckets, and the buckets bracket the criterion's ingest p95 finely enough to read it."""
from __future__ import annotations

import re

from _repo import ROOT
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS

CRITERION_S = 0.5  # the ingest p95 at the device (docs/operations/capacity.md)


def test_every_instrumented_service_takes_the_shared_buckets():
    calls = []
    for f in ROOT.glob("services/**/*.py"):
        if "/tests/" in str(f):
            continue
        for m in re.finditer(r"Instrumentator\(\)\.instrument\(([^)]*)\)", f.read_text()):
            calls.append((str(f.relative_to(ROOT)), m.group(1)))
    assert calls, "no instrumented service found"
    for path, args in calls:
        assert "latency_lowr_buckets=REQUEST_LATENCY_BUCKETS" in args, path


def test_the_buckets_bracket_the_criterion_within_a_factor_of_two_and_a_half():
    b = sorted(REQUEST_LATENCY_BUCKETS)
    assert CRITERION_S in b and b[0] <= 0.005 and b[-1] >= 10
    assert all(hi / lo <= 2.5 for lo, hi in zip(b, b[1:])), b
