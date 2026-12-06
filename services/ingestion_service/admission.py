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

The readings in flight and the bound are metrics, each summed over the live processes: states the
running deployment's observer reads (ADR-0054 dec 1).
"""
import contextlib
import glob
import json
import os

from prometheus_client import Counter, Gauge

# The device write the bound holds; every other path answers whatever the load.
BOUNDED = ("POST", "/ingest")

REFUSED = Counter(
    "ingestion_refused_past_capacity_total",
    "Device readings refused because the ingest path held its bound of readings in flight (ADR-0052 dec 4)",
)

IN_FLIGHT = Gauge(
    "ingestion_readings_in_flight",
    "Device readings the ingest path holds at once, its processes summed (ADR-0054 dec 1)",
    multiprocess_mode="livesum",
)

BOUND = Gauge(
    "ingestion_in_flight_bound",
    "The readings the ingest path holds at most at once, its processes' shares summed (ADR-0052 dec 2)",
    multiprocess_mode="livesum",
)



def forget_dead_processes() -> None:
    """Remove the live gauges' files of the processes that are gone: a worker that died leaves its files,
    and the next to start clears them, so the sums count the live processes only. Never raises: two
    workers starting together may clear the same files, and a worker's start must not fail on it."""
    path = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not path:
        return
    for f in glob.glob(os.path.join(path, "gauge_live*_*.db")):
        try:
            pid = int(f.rsplit("_", 1)[1].removesuffix(".db"))
            os.kill(pid, 0)
        except ProcessLookupError:
            with contextlib.suppress(FileNotFoundError):
                os.remove(f)
        except (ValueError, OSError):
            continue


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
        forget_dead_processes()
        BOUND.set(share)
        # A worker holds no reading when it starts; a file left by a dead process of the same id is not its own.
        IN_FLIGHT.set(0)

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
        IN_FLIGHT.inc()
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
            IN_FLIGHT.dec()
