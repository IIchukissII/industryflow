# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ingest path's bound on the readings it holds at once (ADR-0052 dec 1, 2, 4, 5, 7).

The deployment derives the bound from its ingest capacity and the pass criteria's latency, and gives each
process its share (``INGESTION_IN_FLIGHT_PER_PROCESS``, scripts/host-memory.py). A device reading beyond
the share is refused at once, before its body is read, with 503 and a Retry-After, never queued: the
device keeps the reading and sends it again after the interval, and the readings admitted keep their
latency. The interval is the deployment's too (``INGESTION_RETRY_AFTER_SECONDS``): the shortest at which
its edge holds the retries of a fleet sized to its capacity. A refusal past capacity is counted apart from a tenant's cap refusals, and a sustained one alerts
the operator (infrastructure/prometheus/rules/platform.yml).

Only the device write is bounded: the health and statistics paths and the metrics scrape answer whatever
the load, so a saturated process is still seen as alive and measured.
"""
import json

from prometheus_client import Counter

# The device write the bound holds; every other path answers whatever the load.
BOUNDED = ("POST", "/ingest")

REFUSED = Counter(
    "ingestion_refused_past_capacity_total",
    "Device readings refused because the ingest path held its bound of readings in flight (ADR-0052 dec 4)",
)

_BODY = json.dumps({"detail": "The ingest path is past its capacity; send the reading again later"}).encode()


class Admission:
    """ASGI middleware holding the process's share of the bound on the device writes in flight."""

    def __init__(self, app, share: int, retry_after: int):
        if share < 1:
            raise ValueError(f"a process's share of the readings in flight must be at least 1, not {share}")
        if retry_after < 1:
            raise ValueError(f"a refusal's retry interval must be at least 1 s, not {retry_after}")
        self.app = app
        self.share = share
        self.retry_after = str(retry_after).encode()
        self.in_flight = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or (scope.get("method"), scope.get("path")) != BOUNDED:
            return await self.app(scope, receive, send)
        if self.in_flight >= self.share:
            REFUSED.inc()
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(_BODY)).encode()),
                                    (b"retry-after", self.retry_after)]})
            await send({"type": "http.response.body", "body": _BODY})
            return
        self.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
