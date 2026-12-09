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

The bound is an input a controller changes while the service runs (ADR-0054 dec 2, 5, 7; ADR-0055 dec 1, 5):
when the deployment names a control file (``INGESTION_IN_FLIGHT_CONTROL``), each process reads it at most once
a second (ADR-0055 dec 4), as ``{"value": the path's bound, "until": unix seconds}``, and takes ``value`` over
the processes as its share (ADR-0055 dec 2). The share never exceeds the evaluated one (ADR-0054 dec 3), is at
least 1, and returns to the evaluated one when the file is missing, unreadable, malformed, has no ``until``,
is past it or names one more than ``MAX_HOLD_S`` ahead (ADR-0055 dec 3): every value in force ends soon, so a
controller that stops renewing it, or stops altogether, leaves the deployment as it was evaluated. The share
is the bound over the processes rounded up, as the evaluation rounds it (scripts/host-memory.py), so the
evaluated bound written back is the evaluated share. The writer replaces the file whole and leaves it readable
by the service's user; one it cannot read holds the evaluated share. Every request re-reads it once a second,
the metrics scrape included, so the bound gauge shows a lapse with no readings arriving.
"""
import contextlib
import glob
import json
import logging
import math
import os
import time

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


log = logging.getLogger(__name__)

# The longest a controller's value is held without being renewed: a controller renews each period, and a value
# that outlives it by more lowers the path for nothing (ADR-0054 dec 4, ADR-0055 dec 3).
MAX_HOLD_S = 900


class Share:
    """A process's share of the bound: the evaluated one, or a controller's smaller one while it is in force."""

    def __init__(self, evaluated: int, processes: int, control: str | None = None,
                 clock=time.time, monotonic=time.monotonic):
        if processes < 1:
            raise ValueError(f"the ingest path's processes must be at least 1, not {processes}")
        self.evaluated, self.processes, self.control = evaluated, processes, control
        self.clock, self.monotonic = clock, monotonic
        self.value, self.checked, self.why = evaluated, -math.inf, None

    def current(self) -> int:
        if self.control is not None and self.monotonic() - self.checked >= 1.0:
            self.checked = self.monotonic()
            value, why = self._read()
            if why != self.why:
                if why:
                    log.warning("admission control: %s", why)
                self.why = why
            if value != self.value:
                log.info("admission control: share %d of %d evaluated", value, self.evaluated)
                self.value = value
                BOUND.set(value)
        return self.value

    def _read(self) -> tuple[int, str | None]:
        try:
            with open(self.control) as f:
                body = json.load(f)
        except FileNotFoundError:
            return self.evaluated, None
        except (OSError, ValueError) as e:
            return self.evaluated, f"{self.control}: {e}; the evaluated share holds"
        value = body.get("value") if isinstance(body, dict) else None
        until = body.get("until") if isinstance(body, dict) else None
        if until is None:
            return self.evaluated, None                     # a return: no value in force
        if (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
                or not isinstance(until, (int, float)) or isinstance(until, bool) or not math.isfinite(until)):
            return self.evaluated, f"{self.control}: not {{value: a number, until: a time}}"
        if value <= 0:
            return self.evaluated, f"{self.control}: value {value} is not a bound; the evaluated share holds"
        now = self.clock()
        if now >= until:
            return self.evaluated, None
        if until - now > MAX_HOLD_S:
            return self.evaluated, f"{self.control}: until {until} is more than {MAX_HOLD_S} s ahead"
        return max(1, min(self.evaluated, math.ceil(value / self.processes))), None


_BODY = json.dumps({"detail": "The ingest path is past its capacity; send the reading again later"}).encode()


class Admission:
    """ASGI middleware holding the process's share of the bound on the device writes in flight."""

    def __init__(self, app, share: int, retry_after: int, processes: int = 1, control: str | None = None):
        if share < 1:
            raise ValueError(f"a process's share of the readings in flight must be at least 1, not {share}")
        if retry_after < 1:
            raise ValueError(f"a refusal's retry interval must be at least 1 s, not {retry_after}")
        self.app = app
        self.share = Share(share, processes, control)
        self.retry_after = str(retry_after).encode()
        self.in_flight = 0
        forget_dead_processes()
        BOUND.set(share)
        # A worker holds no reading when it starts; a file left by a dead process of the same id is not its own.
        IN_FLIGHT.set(0)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        share = self.share.current()
        if (scope.get("method"), scope.get("path")) != BOUNDED:
            return await self.app(scope, receive, send)
        if self.in_flight >= share:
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
