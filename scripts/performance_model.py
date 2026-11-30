# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model (ADR-0051): from a deployment's resources and a configuration, the ingest rate and
the notebook sessions it carries within the pass criteria, the part that bounds them, and what one more
processor, memory or process would add.

deploy/performance-model.toml holds each part's measured demand on the reference deployment: the processor
time it spends at rest and per reading, the readings one of its processes carries at most, and the latency
curve of the ingest path. A part's demand follows its software, not the host, so the model holds for
resources it was not measured on; the processors' speed is the one property of the host it scales by, and
`calibrate` measures it where the deployment runs (dec 3).

The model, per configuration (process counts) and notebook sessions:

    u_host(r)    = (sum of each part's rest + per_reading * r, plus one working session's) / (processors * speed)
    u_part(r)    = r / (processes * per_process * speed)           for a part whose processes carry the readings
    u(r)         = the largest; its part bounds the rate
    p95(r)       = base + slope * u / (1 - u)                     the ingest path's latency, u < 1

The rate a configuration carries is the largest r whose p95 meets the pass criteria. Memory is the resource
budget's (scripts/host-memory.py): each process holds its measured part, so a process more leaves the
notebook pool less, and the front of rate against sessions is where the two trade (dec 2).
"""
from __future__ import annotations

import hashlib
import json
import math
import multiprocessing
import pathlib
import time
import tomllib
from dataclasses import dataclass, field

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODEL = ROOT / "deploy" / "performance-model.toml"


def load(path: pathlib.Path = MODEL) -> dict:
    return tomllib.loads(path.read_text())


# --- the processors' speed (dec 3) -----------------------------------------------------------------------

def _work(n: int) -> int:
    """A fixed piece of the ingest path's kind of work: a reading parsed, checked, hashed and serialised."""
    acc = 0
    reading = {"sensor_id": "9daf715c-1266-4e41-a6da-3465d2fb73ce", "value": 21.5, "unit": "u",
               "timestamp": "2026-11-30T12:00:00+00:00", "quality_code": 0}
    for i in range(n):
        reading["value"] = i * 0.5
        body = json.dumps(reading)
        parsed = json.loads(body)
        acc ^= int.from_bytes(hashlib.sha256(body.encode()).digest()[:4], "big") ^ len(parsed)
    return acc


def _timed(n: int) -> float:
    t = time.perf_counter()
    _work(n)
    return time.perf_counter() - t


def calibrate(processors: int, n: int = 40_000) -> float:
    """The work one processor does per second while every processor works, each process on its own: a
    host's speed as the platform's parts see it, sharing the processors as they do."""
    with multiprocessing.get_context("spawn").Pool(processors) as pool:
        times = pool.map(_timed, [n] * processors)
    return n / max(times)


def speed(model: dict, measured_per_processor: float) -> float:
    """The processors' speed relative to the reference deployment's."""
    return measured_per_processor / float(model["reference"]["work_per_processor"])


# --- the model (dec 1) -----------------------------------------------------------------------------------

@dataclass
class Point:
    rate: int
    sessions: int
    processes: dict
    bound: str
    utilisation: dict = field(default_factory=dict)
    p95_ms: float = 0.0
    extrapolated: bool = False


def utilisation(model: dict, rate: float, processes: dict, sessions: int, processors: int, spd: float) -> dict:
    """Each bounding resource's utilisation at ``rate`` readings/s: the host's processors, and each part
    whose processes carry the readings."""
    parts = model["parts"]
    cores = sum(float(p["cpu_at_rest"]) + float(p["cpu_per_reading"]) * rate for p in parts.values())
    # The measured journey is one session at work; sessions are idle most of their life (ADR-0050 premise
    # 11), and how many work at once is not measured (ADR-0051 Deferred).
    cores += float(model["sessions"]["cpu_per_session"]) if sessions else 0.0
    u = {"processors": cores / (processors * spd)}
    for name, p in parts.items():
        if "per_process" in p:
            u[name] = rate / (int(processes.get(p["var"], 1)) * float(p["per_process"]) * spd)
    return u


def p95_ms(model: dict, u: float) -> float:
    lat = model["latency"]
    if u >= 1:
        return math.inf
    return float(lat["base_ms"]) + float(lat["slope_ms"]) * u / (1 - u)


def max_rate(model: dict, processes: dict, sessions: int, processors: int, spd: float) -> Point:
    """The highest rate this configuration carries within the pass criteria, and what bounds it."""
    limit = float(model["criteria"]["p95_ms"])

    def ok(r: float) -> bool:
        return p95_ms(model, max(utilisation(model, r, processes, sessions, processors, spd).values())) <= limit

    lo, hi = 0.0, 1.0
    while ok(hi) and hi < 1e7:
        lo, hi = hi, hi * 2
    for _ in range(40):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    u = utilisation(model, lo, processes, sessions, processors, spd)
    bound = max(u, key=u.get)
    checked = model["checked"]
    extrapolated = not (checked["processors_min"] <= processors <= checked["processors_max"]
                        and checked["rate_max"] >= lo)
    return Point(int(lo), sessions, dict(processes), bound, {k: round(v, 3) for k, v in u.items()},
                 round(p95_ms(model, max(u.values())), 1), extrapolated)


def candidates(model: dict, processors: int) -> list[dict]:
    """Every process configuration worth evaluating: each process-run part from one process up to one per
    processor; a process beyond the processors adds no processor to the work."""
    out = [{}]
    for p in model["parts"].values():
        if "per_process" not in p:
            continue
        out = [{**c, p["var"]: n} for c in out for n in range(1, processors + 1)]
    return out


def front(model: dict, processors: int, spd: float, sessions_for: callable) -> list[Point]:
    """The front of rate against notebook sessions (dec 2): each configuration leaves room for the sessions
    its memory allows (``sessions_for(processes)``, the resource budget's) and carries its rate beside
    them; the points no other point beats on both, each carrying readings."""
    points = []
    for procs in candidates(model, processors):
        n = sessions_for(procs)
        if n >= 1:
            p = max_rate(model, procs, n, processors, spd)
            if p.rate > 0:
                points.append(p)
    best = []
    for p in sorted(points, key=lambda p: (-p.sessions, -p.rate, sum(p.processes.values()))):
        if not any(q.sessions >= p.sessions and q.rate >= p.rate for q in best):
            best.append(p)
    return sorted(best, key=lambda p: p.sessions)


def choose(points: list[Point], objective: str) -> Point:
    """The operator's point on the front (dec 2): ``rate`` the highest rate beside one session (the default),
    ``sessions:N`` the highest rate beside N sessions, ``rate:R`` the most sessions at R readings/s or more."""
    if not points:
        raise ValueError("no configuration carries one notebook session on these resources")
    kind, _, arg = (objective or "rate").partition(":")
    if kind == "rate" and not arg:
        return max((p for p in points if p.sessions >= 1), key=lambda p: (p.rate, -sum(p.processes.values())))
    if kind == "sessions":
        fit = [p for p in points if p.sessions >= int(arg)]
        if not fit:
            raise ValueError(f"these resources hold at most {max(p.sessions for p in points)} sessions")
        return max(fit, key=lambda p: (p.rate, -p.sessions))
    if kind == "rate":
        fit = [p for p in points if p.rate >= int(arg)]
        if not fit:
            raise ValueError(f"these resources carry at most {max(p.rate for p in points)} readings/s")
        return max(fit, key=lambda p: (p.sessions, p.rate))
    raise ValueError(f"objective {objective!r}: 'rate', 'sessions:N' or 'rate:R'")


def in_flight(model: dict, rate: int) -> int:
    """The requests in flight on the ingest path at ``rate`` within the pass criteria: the rate times the
    latency (Little's law), the latency at most the criteria's p95. The connections the edge keeps to the
    service, so that none closes and reopens under the load the deployment carries."""
    return max(1, math.ceil(rate * float(model["criteria"]["p95_ms"]) / 1000))


def gradient(model: dict, point: Point, processors: int, spd: float) -> dict:
    """What one more of each resource adds to the chosen point's rate (dec 5): a processor, and a process of
    each process-run part; memory adds sessions, which the budget reports."""
    base = point.rate
    out = {"processor": max_rate(model, point.processes, point.sessions, processors + 1, spd).rate - base}
    for p in model["parts"].values():
        if "per_process" in p:
            more = {**point.processes, p["var"]: int(point.processes.get(p["var"], 1)) + 1}
            out[p["var"]] = max_rate(model, more, point.sessions, processors, spd).rate - base
    return out
