# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Open-loop load generator for the device ingest edge (docs/operations/capacity.md).

Sends --rate readings/s for --duration s through the mTLS edge, one reading per request, round-robin
over the sensors in --sensor-map (a JSON object of name -> sensor UUID in the device's tenant). Reading
n is stamped --run-start plus n times the run's step, 1 / (rate x workers) seconds: the readings span
the run as a device's would, (time, sensor_id) never collides, and landed rows can be counted exactly.
Use a --run-start of now, on an equipment provisioned for the test: its readings are the run's. N
processes take --workers N, --worker 0..N-1 and the same --run-start; their sequences interleave.

Latency is measured from each request's scheduled time, as a device that sent on time sees it: a request
held because the platform has --connections x 4 of this process's requests unanswered waits as a device
would, and its wait is latency, never left out. A generator measures its own lag apart: how late its event
loop woke for a request against the schedule, which is its processor's or its loop's, not the platform's.
A run whose lag at its 99th percentile exceeds --max-lag-ms measured the generator: its summary says valid:
false and it exits 3. Add processes until it holds.

Writes one CSV row per request (start, seq, status, ms, lag_ms, wait_ms) to --csv: ms from the scheduled
time to the answer, lag_ms the loop's lateness, wait_ms the wait for an answer to free a place in flight.
Prints a JSON summary. SIGTERM or SIGINT stops sending, waits for requests in flight, then writes both; use
a new --csv path per run.
"""
import argparse
import asyncio
import csv
import json
import signal
import sys
import time
from datetime import datetime, timedelta

import httpx
from industryflow_contracts import readings


async def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", required=True, help="https://<host>:8443/ingest")
    p.add_argument("--cert", required=True, help="device certificate chain (scripts/device-ca.sh)")
    p.add_argument("--key", required=True, help="device private key")
    p.add_argument("--ca", required=True, help="CA bundle the edge's certificate is verified against")
    p.add_argument("--sensor-map", required=True)
    p.add_argument("--equipment-id", required=True)
    p.add_argument("--site-id", required=True)
    p.add_argument("--rate", type=float, required=True, help="readings/s for this process")
    p.add_argument("--duration", type=float, required=True, help="seconds")
    p.add_argument("--connections", type=int, default=64)
    p.add_argument("--csv", required=True)
    p.add_argument("--run-start", required=True, help="ISO time with offset; readings are stamped from here")
    p.add_argument("--worker", type=int, default=0, help="this process's index (seq = i * workers + worker)")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--max-lag-ms", type=float, default=50.0,
                   help="the 99th-percentile lag above which the run measures the generator (exit 3)")
    a = p.parse_args()

    sensors = list(json.load(open(a.sensor_map)).values())
    base = datetime.fromisoformat(a.run_start)
    # One step per reading of the whole run, in whole microseconds: the send schedule's own spacing.
    step_us = max(1, round(1_000_000 / (a.rate * a.workers)))
    # The edge refuses a reading stamped past its clock by more than the contract's skew: such a run
    # would only measure refusals.
    last = base + timedelta(microseconds=int(a.rate * a.duration) * a.workers * step_us)
    if last > datetime.now(base.tzinfo) + timedelta(seconds=readings.MAX_FUTURE_SKEW_SECONDS):
        raise SystemExit(f"--run-start {a.run_start}: the run's last reading would be stamped more than "
                         f"{readings.MAX_FUTURE_SKEW_SECONDS} s ahead of now; use now")
    ctx = readings.device_tls_context(a.cert, a.key, a.ca)
    limits = httpx.Limits(max_connections=a.connections, max_keepalive_connections=a.connections)
    rows = []
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)
    # Bounds requests in flight, so a slow server shows up as latency rather than unbounded connections.
    sem = asyncio.Semaphore(a.connections * 4)

    async with httpx.AsyncClient(verify=ctx, limits=limits, timeout=10.0) as client:
        async def send(seq, scheduled, lag):
            held = time.monotonic()
            await sem.acquire()
            wait = (time.monotonic() - held) * 1000
            body = readings.reading(
                timestamp=(base + timedelta(microseconds=seq * step_us)).isoformat(),
                sensor_id=sensors[seq % len(sensors)], equipment_id=a.equipment_id, site_id=a.site_id,
                value=float(seq % 1000) / 10.0, unit="u", quality_code=0,
            )
            t0 = time.monotonic()
            try:
                r = await client.post(a.url, json=body)
                status = r.status_code
            except Exception as e:  # noqa: BLE001 - a failed request is a measured outcome
                status = type(e).__name__
            rows.append((t0, seq, status, (time.monotonic() - scheduled) * 1000, lag, wait))
            sem.release()

        start = time.monotonic()
        tasks = []
        for i in range(int(a.rate * a.duration)):
            seq = i * a.workers + a.worker
            scheduled = start + i / a.rate
            delay = scheduled - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except asyncio.TimeoutError:
                    pass
            if stop.is_set():
                break
            # The scheduler never waits on the platform: a request held for a place in flight waits in its
            # own task, so the next one still starts on time and the loop's lateness is the generator's.
            tasks.append(asyncio.create_task(send(seq, scheduled, max(0.0, time.monotonic() - scheduled) * 1000)))
        await asyncio.gather(*tasks)
        elapsed = time.monotonic() - start

    with open(a.csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "seq", "status", "ms", "lag_ms", "wait_ms"])
        w.writerows(rows)
    ok = sorted(r[3] for r in rows if r[2] in (200, 202))
    lags = sorted(r[4] for r in rows)
    lag_p99 = lags[min(len(lags) - 1, int(len(lags) * 0.99))] if lags else 0.0
    valid = lag_p99 <= a.max_lag_ms
    print(json.dumps({
        "valid": valid, "lag_p99_ms": round(lag_p99, 1), "lag_max_ms": round(lags[-1], 1) if lags else 0.0,
        "rate": a.rate, "step_us": step_us, "sent": len(rows), "ok": len(ok), "errors": len(rows) - len(ok),
        "achieved_per_s": round(len(rows) / elapsed, 1),
        "p50_ms": round(ok[len(ok) // 2], 1) if ok else None,
        "p95_ms": round(ok[int(len(ok) * 0.95)], 1) if ok else None,
        "waited": sum(1 for r in rows if r[5] > 1.0),
        "error_kinds": sorted({str(r[2]) for r in rows if r[2] not in (200, 202)}),
    }))
    if not valid:
        print(f"loadgen: lag p99 {lag_p99:.0f} ms > {a.max_lag_ms:.0f} ms: this run measured the generator; "
              f"run more processes at a lower --rate each", file=sys.stderr)
        sys.exit(3)


asyncio.run(main())
