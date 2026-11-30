# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The buckets of every service's request-latency histogram (``http_request_duration_seconds``, by handler).

The pass criteria's ingest p95 (500 ms, docs/operations/capacity.md) and the performance model's latency
curve (ADR-0051) are read from this series: its buckets resolve a request from a few milliseconds to a
queue of seconds, around the criterion, so a quantile between two buckets is not a guess across a
decade. The instrumentator's default (0.1, 0.5, 1 s) puts every healthy request in its first bucket.
"""
from __future__ import annotations

REQUEST_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
