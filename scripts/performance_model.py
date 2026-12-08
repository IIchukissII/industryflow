# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model (ADR-0051): a state-space model of the platform's parts, from which a deployment's
evaluation chooses each part's allotment.

State. Every part has, each second, a processor share and the time it waits for a processor; its memory,
what of it sits in swap and the time it waits on that; and its queue: the readings in flight on the ingest
path, a consumer's lag, the edge's connections. The host has its processors (count and speed), its memory
and its swap.

Input. The readings offered per second, and each part's allotment: its processes, its processor weight and
limit, its memory and swap limits, and the work it holds at once (the ingest path's bound on readings in
flight, ADR-0052).

Dynamics, per second:

    contention  the processor time the parts and the host ask for, over its processors; each part waits a
                power of it per second of its own processor time
    demand      each part's rest, per batch and per reading, at most what its processes can run and its limit
    share       the processors less the host's own, shared by weight (water-filling)
    memory      base, per process, per rate, per queued item; above the limit in swap, past the swap limit killed
    service     what its processor and its processes' wall time allow
    queue       backlog += arrivals - served
    latency     mean and p95 at the device ([latency])
    edge        its processor share, the readings it takes, admits and refuses, its connections

The part whose state stops the deployment meeting the pass criteria bounds it; the evaluation searches the
allotments and takes those meeting the criteria at the operator's objective with the least of the host
(ADR-0051 dec 7), each state within its limit at the load carried and past it. deploy/performance-model.toml
holds the parameters, identified from the probes of the reference deployment.
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import json
import math
import multiprocessing
import pathlib
import re
import time
import tomllib
from dataclasses import dataclass, field
from statistics import NormalDist

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODEL = ROOT / "deploy" / "performance-model.toml"
TICK = 1.0          # seconds per step
SETTLE = 240        # steps to a steady state
WAIT_PIVOT = 0.25   # the edge's waiting share at which [latency] *_wait_ms is given (a pivot: the scale and
                    # its exponent fitted apart)


BUDGET = ROOT / "deploy" / "host-memory.toml"
# The database's init scripts, which set each role's connection limit: a part whose processes each open a
# pool of their own runs no more of them than its role's limit holds.
DB_INIT = ROOT / "infrastructure" / "timescaledb" / "init-scripts"


def role_limit(role: str, init: pathlib.Path = DB_INIT) -> int:
    """A role's CONNECTION LIMIT, as the last init script to set it leaves it (they run in name order)."""
    found = None
    for script in sorted(init.iterdir()):
        for n in re.findall(rf"ALTER ROLE {role} CONNECTION LIMIT (\d+)", script.read_text()):
            found = int(n)
    if found is None:
        raise ValueError(f"no init script sets {role}'s CONNECTION LIMIT")
    return found


def load(path: pathlib.Path = MODEL, budget: pathlib.Path = BUDGET) -> dict:
    """The parameters, each part's memory joined from the resource budget's measured need (one home for
    it, ADR-0050): its resident and cold parts at the reference rate, and what each process beyond the
    measured count holds. The rest of the platform is every budgeted service no part names."""
    model = tomllib.loads(path.read_text())
    need = tomllib.loads(budget.read_text())
    named = {s for p in model["parts"].values() for s in p["services"]}
    for p in model["parts"].values():
        services = p["services"] or [s for s in need["services"] if s not in named]
        held = [need["services"][s] for s in services if s in need["services"]]
        p["memory_base_mib"] = sum(float(s["resident_mib"]) for s in held)
        p["cold_mib"] = sum(float(s["cold_mib"]) for s in held)
        # Its processor weight: the kernel's weight of each of its services' share, in containers.
        p.setdefault("weight", len(services) * kernel_weight(int(p.get("cpu_shares", DEFAULT_SHARES))))
        if "connections_role" in p:
            # The first process's pool and each other's within the role's limit.
            room = role_limit(p["connections_role"]) - int(p["connections_first"])
            p["processes_max"] = 1 + max(0, room) // int(p["connections_per_process"])
        procs = [s["processes"] for s in held if "processes" in s]
        if procs:
            p["measured_processes"] = int(procs[0]["measured_processes"])
            p["memory_per_process_mib"] = float(procs[0].get("resident_per_process_mib", 0.0))
    model["reference_rate"] = int(need["reference"]["readings_per_second"])
    return model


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


def calibrate(processors: int, n: int = 40_000, rounds: int = 7) -> float:
    """The work one processor does per second while every processor works: a host's speed as the parts
    see it, sharing the processors as they do. The median of ``rounds``, since the platform's own work
    beside it moves any one of them (a sixth either way on the reference host)."""
    per_round = []
    with multiprocessing.get_context("spawn").Pool(processors) as pool:
        for _ in range(rounds):
            per_round.append(n / max(pool.map(_timed, [n] * processors)))
    return sorted(per_round)[rounds // 2]


def speed(model: dict, measured_per_processor: float) -> float:
    """The processors' speed relative to the reference deployment's."""
    return measured_per_processor / float(model["reference"]["work_per_processor"])


# --- host, allotment, state ------------------------------------------------------------------------------

@dataclass
class Host:
    processors: int
    speed: float = 1.0
    memory_mib: int = 0
    swap_mib: int = 0


@dataclass
class Allotment:
    """What one part is given (ADR-0051 dec 3)."""
    processes: int = 1
    weight: float = 1.0                  # processor weight, in containers of the default share
    cpu_limit: float | None = None       # cores; None: no limit
    memory_mib: float | None = None      # None: what its state needs
    swap_mib: float | None = None
    bound: int | None = None             # the work it holds at once (the ingest path's readings in flight)
    connections: int | None = None       # the edge's, from its clients
    upstream: int | None = None          # the edge's, to the ingest path
    memory_state_mib: float | None = None  # the peak memory state it was sized from
    keepalive_s: float | None = None     # the edge's: how long it keeps a client's idle connection
    refusals: float | None = None        # the edge's: refusals per second past capacity it has slots for
    retry_after_s: int | None = None     # the ingest path's: the interval its refusal names


@dataclass
class PartState:
    cores: float = 0.0
    cpu_wait: float = 0.0
    asked: float = 0.0                   # processors it asked for, at most what its processes run
    memory_mib: float = 0.0
    swap_mib: float = 0.0
    memory_wait: float = 0.0
    queue: float = 0.0
    served: float = 0.0
    utilisation: float = 0.0
    killed: bool = False


@dataclass
class State:
    """The platform's state in one second."""
    rate: float
    admitted: float = 0.0
    refused: float = 0.0
    taken: float = 0.0
    in_flight: float = 0.0
    backlog: float = 0.0
    stage_mean_ms: float = 0.0
    inside_ms: float = 0.0
    mean_ms: float = 0.0
    stage_p95_ms: float = 0.0
    p95_ms: float = 0.0
    outside: float = 0.0
    waiting_outside: float = 0.0         # readings the clients hold for the edge, offered again the next second
    connections: float = 0.0
    active_connections: float = 0.0
    pool: float = 0.0
    in_use: float = 0.0                  # the clients' requests under way: on a connection or waiting for one
    handshakes: float = 0.0
    connections_refused: float = 0.0
    free_cores: float = 0.0
    offered: float = 0.0
    parts: dict = field(default_factory=dict)


# --- one step --------------------------------------------------------------------------------------------

def _water_fill(demand: dict, weight: dict, total: float) -> dict:
    """Share ``total`` among ``demand`` by ``weight``, no part above its demand."""
    give = {k: 0.0 for k in demand}
    active = {k for k, d in demand.items() if d > 1e-12}
    left = total
    while active and left > 1e-12:
        w = sum(weight[k] for k in active)
        done = set()
        for k in active:
            g = min(left * weight[k] / w, demand[k] - give[k])
            give[k] += g
            if demand[k] - give[k] <= 1e-12:
                done.add(k)
        left = total - sum(give.values())
        if not done:
            break
        active -= done
    return give


DEFAULT_SHARES = 1024    # a container's processor share when none is given
DEFAULT_WEIGHT = 100     # the kernel's weight (cgroup v2 cpu.weight) of a container given none


def kernel_weight(shares: int) -> float:
    """The processor weight a container with ``shares`` gets, over a container's default: the cgroup v2
    cpu.weight the container runtime writes for the share (runc 1.3 and crun: 10 ** ((l ** 2 + 125 l) / 612 -
    7 / 34) for l = log2(shares), rounded up), over the 100 a container given none has. Not shares / 1024: the
    runtime maps the share's range 2..262144 onto the weight's 1..10000 on a curve through 1024 -> 100, so a
    share of 64 weighs 12 %, not 6 %."""
    if not 2 <= shares <= 262144:
        raise ValueError(f"cpu_shares {shares}: outside the 2..262144 a container takes")
    lg = math.log2(shares)
    return math.ceil(10 ** ((lg * lg + 125 * lg) / 612 - 7 / 34)) / DEFAULT_WEIGHT


def shares_for(weight: float) -> int:
    """The container share whose kernel weight (``kernel_weight``) is nearest ``weight``, of those the share
    nearest the runtime's curve: the inverse the deployment writes, so the weight the model chose is the one the
    kernel applies."""
    target = min(max(weight, kernel_weight(2)), kernel_weight(262144))
    lg = (-125 + math.sqrt(125 ** 2 + 4 * 612 * (math.log10(target * DEFAULT_WEIGHT) + 7 / 34))) / 2
    near = range(max(2, int(2 ** lg) - 64), min(262144, int(2 ** lg) + 64) + 1)
    return min(near, key=lambda s: (abs(kernel_weight(s) - target), abs(s - 2 ** lg)))


def _erlang_c(c: int, offered: float) -> float:
    """The probability that work arriving at ``c`` processors offered ``offered`` of them waits (Erlang C)."""
    u = offered / c
    if u >= 1:
        return 1.0
    below = sum(offered ** k / math.factorial(k) for k in range(c))
    at = offered ** c / math.factorial(c) / (1 - u)
    return at / (below + at)


def contention(model: dict, host: Host, offered: float) -> float:
    """The host's contention state: the processor time its parts and its own processes ask for, ``offered``
    (what they get and what they wait for, busy loops included), over its processors. It passes 1 when more is
    asked than the host has."""
    return max(offered, 0.0) / host.processors


def outside(model: dict, host: Host) -> float:
    """The processors the host spends outside the parts (its kernel, the container runtime), at its speed."""
    return float(model.get("host", {}).get("outside", 0.0)) / host.speed


def batches(p: dict, want: float, r: float, processes: int = 1) -> float:
    """The batches per second a part sends or fetches at ``want`` readings/s: each batch closes after its
    cycle, so at a low rate a reading is its own batch and past it the batches stay at one per cycle; the
    part's own processor wait ``r`` stretches the cycle (batch_rate / (1 + r) ** batch_stretch cycles per
    second), so a part that waits collects more readings per batch and spends less per reading. A part whose
    processes each batch on their own (batch_per_process: each ingestion process its own producer) has a cycle
    in each."""
    cycle = float(p.get("batch_rate", 0.0)) / (1.0 + max(r, 0.0)) ** float(p.get("batch_stretch", 0.0))
    if p.get("batch_per_process"):
        cycle *= max(processes, 1)
    return cycle * (1.0 - math.exp(-want / cycle)) if cycle > 0 and want > 0 else 0.0


def essential(p: dict, a: "Allotment", n_ingest: int, want: float, r: float) -> float:
    """A part's processor time apart from its work per reading that its service needs: at rest and per batch."""
    return rest(p, a, n_ingest) + float(p.get("batch", 0.0)) * batches(p, want, r, a.processes)


def on(p: dict, want: float) -> float:
    """The processor a part takes while it has input that serves no reading (Spark's planning of each
    micro-batch): it competes by weight, and a part given less of it keeps up all the same."""
    return float(p.get("on", 0.0)) if want > 0 else 0.0


def stall(p: dict, g: float, processes: int = 1) -> float:
    """A part's processor wait per second of its own processor time at the host's contention ``g``: a power of
    it, and of its own processes, which wait on each other (stall_process_exponent)."""
    return (float(p.get("stall_scale", 0.0)) * max(g, 0.0) ** float(p.get("stall_exponent", 1.0))
            * max(processes, 1) ** float(p.get("stall_process_exponent", 0.0)))


RETRY_INTERVALS = (1, 2, 5, 10, 20, 30, 60, 120, 300, 600)


def retry_intervals(model: dict) -> tuple[int, ...]:
    """The intervals a refusal may name, in whole seconds as Retry-After does: from 1 s up to the fleet's
    interval between a device's readings, so that a retry never comes after the device's next reading
    (ADR-0052 dec 1, 7). Which one is the evaluation's: a refused reading's delay against the edge's room for
    the fleet's retries."""
    longest = max(1, int(float(model["ingest"]["reading_interval_s"])))
    return tuple(r for r in RETRY_INTERVALS if r <= longest)


def keepalives(model: dict, retry: int) -> tuple[float, ...]:
    """The times the edge may keep a client's idle connection open (ADR-0052 dec 3, 7), each past the latency
    the criteria allow: past the fleet's interval, every device keeps its connection; past the retry
    interval, a refused device's retry finds its connection; past the shortest retry interval only, the
    fewest connections held, every reading and retry beyond it paying a handshake. Which one is the
    evaluation's: the kept connections' memory against the handshakes."""
    margin = float(model["criteria"]["p95_ms"]) / 1000
    times = {float(model["ingest"]["reading_interval_s"]) + margin, retry + margin, RETRY_INTERVALS[0] + margin}
    return tuple(sorted(times, reverse=True))


def new_connection_share(model: dict, allot: dict) -> float:
    """The share of first attempts that arrive on a new connection: every one when a device waits longer
    between readings than the edge keeps its connection, none otherwise."""
    k = allot[model["ingest"]["edge"]].keepalive_s
    return 0.0 if k is None or float(model["ingest"]["reading_interval_s"]) < k else 1.0


def new_retry_share(allot: dict, model: dict) -> float:
    """The share of retries that arrive on a new connection: every one when the refusal's interval outlasts
    the edge's keepalive."""
    k = allot[model["ingest"]["edge"]].keepalive_s
    r = allot[model["ingest"]["part"]].retry_after_s
    return 0.0 if k is None or r is None or r < k else 1.0


def held_connections(model: dict, allot: dict, taken: float) -> float:
    """The connections the clients keep open between readings: one per device while it keeps its connection
    (the rate times the interval between a device's readings), else one per reading within the keepalive."""
    k = allot[model["ingest"]["edge"]].keepalive_s
    if k is None:
        return 0.0
    return taken * min(float(model["ingest"]["reading_interval_s"]), k)


def edge_per_reading(model: dict, allot: dict, first: float = 1.0) -> float:
    """The edge's processor time per reading it takes: its own work, the ingest path's per refusal, and a new
    connection's handshake for the share of readings that arrive on one. Of the readings taken, ``first``
    are first attempts; a refused device's retry comes back within the keepalive on its own connection."""
    e = model["parts"][model["ingest"]["edge"]]
    return (float(e["work"])
            + float(model["parts"][model["ingest"]["part"]].get("work_refused", 0.0))
            + float(e.get("work_connection", 0.0)) * (new_connection_share(model, allot) * first
                                                       + new_retry_share(allot, model) * (1 - first)))


def fleet_connections(model: dict, rate: float) -> float:
    """The connections the fleet's clients can hold at ``rate``, each carrying one request at a time: a pooled
    fleet's max_per_rate per reading/s, a device fleet's one per device."""
    if pooled(model):
        return float(model["pool"]["max_per_rate"]) * rate
    return rate * float(model["ingest"]["reading_interval_s"])


def pooled(model: dict) -> bool:
    """Whether the fleet's clients multiplex readings over pools of connections ([ingest] fleet = "pooled"),
    rather than each device keeping its own."""
    return model["ingest"].get("fleet", "devices") == "pooled"


def pool(model: dict, rate: float, prev: "State | None") -> tuple[float, float]:
    """The connections in the clients' pools and the new ones opened this second (each a handshake at the
    edge). The clients' requests under way the second before, ``u``, need u + spread * u ** spread_exponent
    connections (their peaks within the second), at most max_per_rate per reading/s offered (the clients'
    own limit); a connection no request uses closes after lifetime_s idle (the edge's keepalive), one in use
    stays open."""
    if not pooled(model) or prev is None:
        return 0.0, 0.0
    p = model["pool"]
    u = prev.in_use
    need = min(float(p["max_per_rate"]) * rate, u + float(p["spread"]) * u ** float(p["spread_exponent"]))
    idle = max(0.0, prev.pool - u)
    survive = prev.pool - idle * (1.0 - math.exp(-TICK / float(p["lifetime_s"])))
    held = max(need, survive)
    return held, held - survive


def walled(p: dict, a: "Allotment", fixed: float, r: float, host: Host) -> float:
    """The readings per second a part's processes serve when each waits ``wait_s`` on a store per reading: a
    process's second is its processor time, the wait for it (``r`` per processor-second) and its stores' waits,
    so its time at rest and per batch (``fixed`` processors) leaves the rest for its readings."""
    w = float(p["work"]) / host.speed
    return max(0.0, a.processes - fixed * (1 + r)) / (w * (1 + r) + float(p["wait_s"]))


def member_share(model: dict, rate: float, members: int) -> float:
    """The busiest member's share of a keyed consumer's readings over an even share (ADR-0005 dec 7): each
    sensor's readings go to the partition its key hashes to, a partition per member, so the members carry
    unequal counts of sensors. A layout measured for the fleet (``[ingest] member_share``) is taken as it is;
    otherwise the layout at ``[criteria] member_share_quantile`` of fleets of its sensors, the readings' sensors
    each reading once per ``reading_interval_s`` unless ``[ingest] sensors`` names them: a member's count of
    sensors about normal, the busiest of ``members``."""
    if members <= 1:
        return 1.0
    ing = model["ingest"]
    if ing.get("member_share"):
        return float(ing["member_share"])
    sensors = max(1.0, float(ing.get("sensors") or rate * float(ing["reading_interval_s"])))
    q = float(model["criteria"]["member_share_quantile"])
    z = NormalDist().inv_cdf(q ** (1 / members))
    whole = math.ceil(sensors / members) / (sensors / members)
    return min(float(members), max(whole, 1 + z * math.sqrt((members - 1) / sensors)))


def keyed(arrivals: float, queued: float, wall_rate: float, members: int, share: float) -> float:
    """What a keyed consumer's members serve when together they serve at most ``wall_rate``, each a
    ``members``-th of it: the busiest takes ``share`` times an even share of the ``arrivals`` and holds what is
    ``queued`` (the backlog of the partitions that fall behind), the others take the rest."""
    busiest = share * arrivals / members + queued
    return min(busiest, wall_rate / members) + min(arrivals - share * arrivals / members,
                                                   wall_rate * (members - 1) / members)


def rest(p: dict, a: Allotment, ingest_processes: int) -> float:
    """A part's processor time at rest: its own, each process beyond the first, each ingest process it
    serves (the stream's broker holds a producer per ingest process)."""
    return (float(p["rest"]) + float(p.get("rest_per_process", 0.0)) * (a.processes - 1)
            + float(p.get("rest_per_ingest_process", 0.0)) * ingest_processes)


def _workers_queueing(c: int, x: float) -> float:
    """A stage of ``c`` servers' wait factor at utilisation ``x``: Erlang C over c (1 - x), the M/M/c wait in
    service times; at saturation it stops just below it, the fluid state carrying the rest."""
    x = min(max(x, 0.0), 0.99)
    return _erlang_c(c, c * x) / (c * (1 - x))


def _queueing(x: float) -> float:
    """A stage's wait factor x / (1 - x) at utilisation ``x``; at saturation the fluid backlog carries the
    wait, so the factor stops just below it."""
    x = min(max(x, 0.0), 0.99)
    return x / (1 - x)


def step(model: dict, host: Host, allot: dict, rate: float, prev: State | None) -> State:
    parts = model["parts"]
    lat = model["latency"]
    s = State(rate=rate)
    pq = {k: (prev.parts[k].queue if prev else 0.0) for k in parts}
    backlog = prev.backlog if prev else 0.0
    ingest, edge = model["ingest"]["part"], model["ingest"]["edge"]
    n_ingest = allot[ingest].processes

    # The host's contention, from the processor its parts asked for the second before (a state, ADR-0051 dec 1).
    g = contention(model, host, prev.offered if prev else 0.0)
    r = {k: stall(p, g, allot[k].processes) for k, p in parts.items()}

    # The edge terminates at most what the processor it wins allows: its share by weight against what the
    # other parts asked for the second before; past that, clients wait in the kernel's accept queue, outside
    # the platform. Of what it takes, what fits under the ingest path's bound is admitted, the rest refused.
    # In steady overload each refusal comes back as a retry: the first attempts are the readings taken less
    # those refused. A reading the edge did not take waits outside it (ADR-0052 dec 3) and its device keeps it
    # (dec 1), with no timeout: the second's offer is the rate and what waited outside.
    first = 1.0 - (prev.refused / prev.taken if prev and prev.taken > 0 else 0.0)
    # A pooled fleet's clients open connections as their readings in flight grow and as idle ones close:
    # each a handshake at the edge, before the readings it carries.
    s.pool, s.handshakes = pool(model, rate, prev)
    handshake_s = float(parts[edge].get("work_connection", 0.0)) * s.handshakes
    per_reading = edge_per_reading(model, allot, first)
    offer = rate + (prev.waiting_outside / TICK if prev else 0.0)
    # The clients send no more requests than their connections carry, each one at a time for the latency the
    # second before (Little's law): past them a reading waits with its client, outside the platform.
    latency_s = (prev.mean_ms if prev else 0.0) / 1000
    sent = min(offer, fleet_connections(model, rate) / latency_s) if latency_s > 0 else offer
    if prev:
        asked = {k: prev.parts[k].asked for k in parts}
        asked[edge] = (sent * per_reading + handshake_s) / host.speed
        e_cores = _water_fill(asked, {k: allot[k].weight for k in parts},
                              host.processors - outside(model, host))[edge]
    else:
        e_cores = float(host.processors)
    if allot[edge].cpu_limit is not None:
        e_cores = min(e_cores, allot[edge].cpu_limit)
    # A new connection's handshake is done as the readings it carries are taken: the edge's processor goes to
    # both in proportion, and the connections it did not open are still wanted the next second.
    per_offered = per_reading + (handshake_s / sent if sent > 0 else 0.0)
    taken = min(sent, e_cores * host.speed / per_offered) if per_offered > 0 else sent
    if sent > 0 and taken < sent:
        unopened = s.handshakes * (1.0 - taken / sent)
        s.pool -= unopened
        s.handshakes -= unopened
        handshake_s = float(parts[edge].get("work_connection", 0.0)) * s.handshakes
    s.outside = offer - taken
    s.taken = taken
    # The readings in flight are the backlog and those in the stages, each for its stage time: the bound
    # admits what keeps them within it, the second's service freeing places.
    bound = allot[ingest].bound
    held = prev.in_flight if prev else 0.0
    served_prev = prev.parts[ingest].served if prev else 0.0
    stage_s = (prev.stage_mean_ms if prev else 0.0) / 1000
    room = math.inf if bound is None else max(0.0, bound - backlog + served_prev * TICK) / (TICK + stage_s)
    admitted = min(taken, room)
    refused = taken - admitted
    if allot[edge].connections is not None and refused > 0:
        # A refusal holds a slot while it is answered; past its slots the edge takes no more, and the rest
        # wait outside.
        inside_s = (prev.inside_ms if prev else 0.0) / 1000
        free_slots = max(0.0, allot[edge].connections - admitted * inside_s)
        refused = min(refused, free_slots / (float(lat["refusal_ms"]) / 1000))
        taken = admitted + refused
        s.outside = offer - taken
        s.taken = taken
    s.admitted, s.refused = admitted, refused

    # Each part's arrivals: the ingest path's parts take the offered and admitted readings; the stream's
    # parts what the ingest path served (the previous second's, a fluid lag of one step).
    arrivals = {}
    for k, p in parts.items():
        if p.get("path") == "edge":
            arrivals[k] = taken
        elif p.get("path") == "ingest":
            arrivals[k] = admitted + backlog / TICK
        else:
            arrivals[k] = served_prev

    # Essential processor demand, capped by processes and limits: a process runs at most its share of a
    # processor while it is not waiting for one; a member waiting on a store per message uses the processor
    # only for its work's share of its time.
    demand, cap, need, own = {}, {}, {}, {}
    for k, p in parts.items():
        a = allot[k]
        want = arrivals[k] + (pq[k] / TICK if p.get("path") is None else 0.0)
        refused = s.refused if p.get("path") in ("edge", "ingest") else 0.0
        d = (essential(p, a, n_ingest, want, r[k]) + on(p, want)
             + float(p["work"]) * want
             + float(p.get("work_refused", 0.0)) * refused)
        if p.get("path") == "edge":
            d += float(p.get("work_connection", 0.0)) * (new_connection_share(model, allot) * s.admitted
                                                          + new_retry_share(allot, model) * s.refused) + handshake_s
        c = a.processes * float(p.get("per_process", math.inf)) / (1 + r[k])
        wall = float(p.get("wait_s", 0.0))
        if wall > 0:
            fixed = (essential(p, a, n_ingest, want, r[k]) + on(p, want)) / host.speed
            w_rate = walled(p, a, fixed, r[k], host)
            if p.get("keyed") and a.processes > 1:
                share = member_share(model, rate, a.processes)
                w_rate = keyed(arrivals[k], pq[k] / TICK, w_rate, a.processes, share)
            c = min(c, fixed + float(p["work"]) / host.speed * w_rate)
        # What its processes can run, by their processor share and their waits on stores, before any limit.
        own[k] = c
        if a.cpu_limit is not None:
            c = min(c, a.cpu_limit)
        cap[k] = c
        need[k] = d / host.speed
        demand[k] = min(need[k], c)
    total = host.processors - outside(model, host)
    # What the parts ask the host for: each at most what its processes can run at once and wait for, however
    # long its queue.
    s.offered = sum(min(need[k], own[k] * (1 + r[k])) for k in parts) + outside(model, host)
    got = _water_fill(demand, {k: allot[k].weight for k in parts}, total)
    free = total - sum(got.values())
    over = _water_fill({k: min(float(parts[k].get("over", 0.0)) * free, float(parts[k].get("over_max", math.inf)),
                                cap[k] - got[k]) for k in parts},
                       {k: allot[k].weight for k in parts}, free)
    s.free_cores = free - sum(over.values())

    for k, p in parts.items():
        a = allot[k]
        ps = PartState()
        ps.cores = got[k] + over[k]
        ps.asked = demand[k]
        # Its wait for a processor: stalled while running, and what its processes could run but were not given;
        # past what they can run a part waits on its own stores, not on a processor.
        ps.cpu_wait = ps.cores * r[k] + max(0.0, min(need[k], own[k]) - got[k])
        # Memory: its base, what the rate adds, what its queue holds.
        q_items = pq[k] if p.get("path") is None else (held if p.get("path") == "ingest" else 0.0)
        mem = max(0.0, float(p["memory_base_mib"])  # a part below the reference rate holds no less than nothing
                  + float(p.get("memory_per_process_mib", 0.0)) * (a.processes - int(p.get("measured_processes", 1)))
                  + float(p.get("memory_per_rate_kib", 0.0)) * (arrivals[k] - model["reference_rate"]) / 1024
                  + float(p.get("memory_per_item_kib", 0.0)) * q_items / 1024)
        if p.get("path") == "edge":
            if prev is not None:
                mem += float(p.get("memory_per_connection_kib", 0.0)) * prev.connections / 1024
            if a.connections is not None:
                # The workers' connection slots, allocated at their start, one per connection they may hold.
                slots = a.connections + (a.upstream or 0)
                mem += float(p.get("memory_per_slot_kib", 0.0)) * slots / 1024
        limit = a.memory_mib if a.memory_mib is not None else mem
        ps.memory_mib = min(mem, limit)
        ps.swap_mib = max(0.0, mem - limit)
        swap_limit = a.swap_mib if a.swap_mib is not None else math.inf
        ps.killed = ps.swap_mib > swap_limit + 1e-9
        # The share of its working memory in swap, times how much a fault costs, is the share of its time it
        # waits on memory.
        hot = float(p.get("memory_hot_share", 1.0))
        slowdown = float(model["memory"]["swap_slowdown"])
        ps.memory_wait = 0.0 if mem <= 0 else min(1.0, hot * ps.swap_mib / mem * slowdown)
        effective = got[k] * host.speed * (1 - ps.memory_wait)
        if ps.killed:
            effective = 0.0
        work = float(p["work"])
        want = arrivals[k] + (pq[k] / TICK if p.get("path") is None else 0.0)
        cpu_rate = max(0.0, effective - essential(p, a, n_ingest, want, r[k])) / work if work > 0 else math.inf
        wall = float(p.get("wait_s", 0.0))
        fixed = (essential(p, a, n_ingest, want, r[k]) + on(p, want)) / host.speed
        wall_rate = walled(p, a, fixed, r[k], host) if wall > 0 else math.inf
        want = arrivals[k] + (pq[k] / TICK if p.get("path") is None else 0.0)
        if p.get("keyed") and a.processes > 1:
            wall_rate = keyed(arrivals[k], pq[k] / TICK, wall_rate, a.processes,
                              member_share(model, rate, a.processes))
        ps.served = min(want, cpu_rate, wall_rate)
        ps.utilisation = need[k] / cap[k] if cap[k] > 0 else math.inf
        if p.get("path") is None:
            ps.queue = max(0.0, pq[k] + (arrivals[k] - ps.served) * TICK)
        s.parts[k] = ps

    # The ingest path: its backlog is what it could not serve. Its latency, mean and p95 each: a base, each
    # process's wait x / (1 - x) at its utilisation (its demand stretched by its processor wait over its
    # processes), the share of time the edge waits for a processor, to a power, and the backlog's time
    # (the p95 at the measured tail).
    i = s.parts[ingest]
    s.backlog = max(0.0, backlog + (admitted - i.served) * TICK)
    i.queue = s.backlog
    thru = max(i.served, 1e-9)
    x_process = need[ingest] * (1 + r[ingest]) / (allot[ingest].processes * float(parts[ingest]["per_process"]))
    f_process = _queueing(x_process)
    # The share of time the edge waits for a processor, at most all of it (a cgroup's cpu.pressure "some").
    waiting = min(1.0, s.parts[edge].cpu_wait)
    stage_mean = (float(lat["mean_process_ms"]) * f_process
                  + float(lat["mean_wait_ms"]) * (waiting / WAIT_PIVOT) ** float(lat["mean_wait_exponent"]))
    stage_p95 = (float(lat["p95_process_ms"]) * f_process
                 + float(lat["p95_wait_ms"]) * (waiting / WAIT_PIVOT) ** float(lat["p95_wait_exponent"]))
    backlog_ms = 1000 * s.backlog / thru
    s.in_flight = s.backlog + admitted * stage_mean / 1000
    s.stage_mean_ms, s.stage_p95_ms = stage_mean, stage_p95
    # The edge, one worker per processor: an M/M/c stage at its demand stretched by its processor wait.
    workers = max(1, int(host.processors))
    f_edge = _workers_queueing(workers, need[edge] * (1 + r[edge]) / workers)
    # A request waiting for an edge worker waits in its accept queue, bounded by the slots; the time a
    # connection is held for a reading is the platform's past it.
    inside_ms = float(lat["mean_base_ms"]) + stage_mean + backlog_ms
    s.inside_ms = inside_ms
    s.mean_ms = inside_ms + float(lat["mean_edge_ms"]) * f_edge
    # Past the processor the edge gets its clients queue without bound in the kernel, outside the platform.
    s.p95_ms = (math.inf if s.outside > 1e-6 * max(rate, 1.0) else
                float(lat["p95_base_ms"]) + stage_p95 + float(lat["tail"]) * backlog_ms
                + float(lat["p95_edge_ms"]) * f_edge)
    # The edge's connections: every request the clients hold, admitted ones for their latency, refused ones
    # for the time a refusal takes; and the connections the clients keep open between requests, at most one
    # for each reading taken within the keepalive time.
    refusal_s = float(lat["refusal_ms"]) / 1000
    if allot[edge].connections is not None and s.refused > 0:
        # With this second's latency known, refusals beyond the slots the admitted readings leave wait outside.
        fits = max(0.0, allot[edge].connections - s.admitted * min(inside_ms, 1e6) / 1000) / refusal_s
        if s.refused > fits:
            s.outside += s.refused - fits
            s.taken -= s.refused - fits
            s.refused = fits
    s.waiting_outside = s.outside * TICK
    s.active_connections = (s.admitted * min(inside_ms, 1e6) + s.refused * float(lat["refusal_ms"])) / 1000
    # The clients' requests under way: those the platform holds (its connections active, the edge's own queue
    # excluded) and those waiting for the edge.
    s.in_use = s.active_connections + s.waiting_outside
    s.connections = (max(s.active_connections, s.pool) if pooled(model)
                     else s.active_connections + held_connections(model, allot, s.taken))
    if allot[edge].connections is not None:
        # Past its slots the edge closes idle connections to take new ones; only an active connection
        # without a slot is refused.
        s.connections_refused = max(0.0, s.active_connections - allot[edge].connections)
        s.connections = min(s.connections, max(allot[edge].connections, s.active_connections))
    return s


def mean_state(states: list[State]) -> State:
    """The states' mean, as a probe measures a window: each quantity and each part's averaged over the seconds
    (a state that cycles, as the clients' pools do near saturation, is compared by its mean)."""
    n = len(states)
    m = State(rate=states[-1].rate)
    for f in ("admitted", "refused", "taken", "in_flight", "backlog", "stage_mean_ms", "inside_ms", "mean_ms",
              "stage_p95_ms", "p95_ms", "outside", "waiting_outside", "connections", "active_connections", "pool",
              "in_use", "handshakes",
              "connections_refused", "free_cores", "offered"):
        setattr(m, f, sum(getattr(x, f) for x in states) / n)
    for k, last in states[-1].parts.items():
        ps = PartState()
        for f in ("cores", "cpu_wait", "asked", "memory_mib", "swap_mib", "memory_wait", "queue", "served",
                  "utilisation"):
            setattr(ps, f, sum(getattr(x.parts[k], f) for x in states) / n)
        ps.killed = any(x.parts[k].killed for x in states)
        m.parts[k] = ps
    return m


def _settled(a: State, b: State) -> bool:
    """Whether two seconds' states are the same, within a billionth: a fluid model at rest stays there."""
    def close(x: float, y: float) -> bool:
        return abs(x - y) <= 1e-9 * max(1.0, abs(x), abs(y))
    if not all(close(x, y) for x, y in ((a.admitted, b.admitted), (a.refused, b.refused), (a.in_flight, b.in_flight),
                                       (a.connections, b.connections), (a.outside, b.outside))):
        return False
    return all(close(pa.queue, pb.queue) and close(pa.cores, pb.cores) and close(pa.memory_mib + pa.swap_mib,
                                                                                    pb.memory_mib + pb.swap_mib)
               for pa, pb in zip(a.parts.values(), b.parts.values()))


def run(model: dict, host: Host, allot: dict, rate: float, steps: int = SETTLE) -> list[State]:
    """The states over ``steps`` seconds from rest at ``rate``. Once a state repeats the one before it the
    rest of the run would repeat it too, so it is not computed again."""
    states, prev = [], None
    for _ in range(steps):
        cur = step(model, host, allot, rate, prev)
        states.append(cur)
        if prev is not None and len(states) > 10 and _settled(prev, cur):
            return states + [cur] * (steps - len(states))
        prev = cur
    return states


# --- the pass criteria -----------------------------------------------------------------------------------

@dataclass
class Verdict:
    ok: bool
    bound: str
    states: list


def judge(model: dict, states: list[State], *, refusals_allowed: bool = False) -> Verdict:
    """Whether a run meets the pass criteria, and the part that stops it: no part killed, no connection
    refused, no consumer falling behind, the ingest p95 within the criteria; at the load carried no reading
    refused, past it every refusal clean."""
    crit = model["criteria"]
    tail = states[len(states) // 2:]
    last = tail[-1]
    for k, ps in last.parts.items():
        if any(s.parts[k].killed for s in tail):
            return Verdict(False, f"{k}: memory", states)
    if any(s.connections_refused > 0 for s in tail):
        return Verdict(False, "edge: connections", states)
    for k, p in model["parts"].items():
        if p.get("path") is None:
            q0, q1 = tail[0].parts[k].queue, last.parts[k].queue
            if (q1 - q0) / (len(tail) * TICK) > float(crit["lag_growth_per_second"]):
                return Verdict(False, f"{k}: falls behind", states)
    if not refusals_allowed and last.refused > 1e-6:
        return Verdict(False, f"{model['ingest']['part']}: bound", states)
    if mean_state(tail).p95_ms > float(crit["p95_ms"]):
        waits = {k: ps.cpu_wait + ps.memory_wait for k, ps in last.parts.items()}
        return Verdict(False, f"{max(waits, key=waits.get)}: latency", states)
    return Verdict(True, "", states)


def capacity(model: dict, host: Host, allot: dict) -> tuple[int, str]:
    """The highest whole rate the allotment carries within the pass criteria, and the part that stops it
    one reading per second above."""
    lo, hi = 0, 1
    while judge(model, run(model, host, allot, hi)).ok and hi < 1_000_000:
        lo, hi = hi, hi * 2
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if judge(model, run(model, host, allot, mid)).ok else (lo, mid)
    return lo, judge(model, run(model, host, allot, hi)).bound


# --- the evaluation (dec 3, 5, 7) ------------------------------------------------------------------------

def allotment(model: dict, processes: dict, host: Host) -> dict:
    """The allotments for these process counts, before the evaluation sizes their memory and bounds."""
    out = {}
    for k, p in model["parts"].items():
        out[k] = Allotment(processes=int(processes.get(p.get("var"), 1)) if p.get("var") else 1,
                           weight=float(p.get("weight", 1.0)))
    return out


def peak(states: list[State], k: str) -> float:
    return max(s.parts[k].memory_mib + s.parts[k].swap_mib for s in states)


@dataclass
class Evaluation:
    rate: int
    sessions: int
    allot: dict
    bound_by: str
    gradient: dict = field(default_factory=dict)
    states: dict = field(default_factory=dict)
    extrapolated: bool = False


def retried(model: dict, rate: float, retry: int) -> float:
    """The refusals per second past ``rate`` the edge answers cleanly (ADR-0052 dec 1): what a fleet sized
    to the rate offers when every device retries at once. A device sends again after ``retry``, the
    interval a refusal names, or its own interval if that is shorter, so the fleet offers at most the rate
    times its interval over the retry interval; at least the rate itself again."""
    return rate * max(1.0, float(model["ingest"]["reading_interval_s"]) / retry)


def size(model: dict, host: Host, allot: dict, rate: int) -> dict:
    """The allotments' bound, edge weight, connections and memory from the states (dec 7): the ingest path's
    bound, the most readings in flight whose p95 meets the criteria at ``rate``; the edge's weight, the
    least at which it takes ``rate`` and the refusals past it while the admitted readings keep ``rate``;
    its slots, one for every connection kept at ``rate`` and every one active under that load, past which
    it closes idle connections and the rest waits outside; every part's memory, its peak at both."""
    crit_ms = float(model["criteria"]["p95_ms"])
    ingest, edge = model["ingest"]["part"], model["ingest"]["edge"]
    sized = copy.deepcopy(allot)
    # The bound: the readings in flight when the admitted ones' p95 reaches the criteria at ``rate``: those in
    # its stages, and a backlog whose time, at the measured tail, takes up what the stages leave of the
    # criteria (Little's law in the model's own latency).
    lat = model["latency"]
    at = run(model, host, sized, rate)[-1]
    thru = at.parts[ingest].served
    backlog_ms = max(0.0, (crit_ms - float(lat["p95_base_ms"]) - at.stage_p95_ms) / float(lat["tail"]))
    sized[ingest].bound = max(1, int(thru * (at.stage_mean_ms + backlog_ms) / 1000))
    # Past capacity the fleet's retries, refused cleanly (ADR-0051 dec 7, ADR-0052 dec 1, 3, 7).
    sized[edge].refusals = retried(model, rate, sized[ingest].retry_after_s)
    overload = rate + sized[edge].refusals
    sized[edge].weight = edge_weight(model, host, sized, rate, overload)
    carried = run(model, host, sized, rate)
    past = run(model, host, sized, overload)
    headroom = float(model["memory"]["headroom"])
    workers = max(1, int(host.processors))
    sized[edge].connections = worker_share(max(s.connections for s in carried + past) * headroom, workers) * workers
    # To the ingest path: every reading in flight and every refusal under way.
    refusal_s = float(lat["refusal_ms"]) / 1000
    sized[edge].upstream = worker_share(max(s.in_flight + s.refused * refusal_s for s in past + carried)
                                        * headroom, workers) * workers
    # The memory with the connections sized (the edge's slots are allocated from them).
    carried = run(model, host, sized, rate)
    past = run(model, host, sized, overload)
    for k in model["parts"]:
        sized[k].memory_state_mib = max(peak(carried, k), peak(past, k))
        sized[k].memory_mib = sized[k].memory_state_mib * headroom
        sized[k].swap_mib = float(model["parts"][k].get("cold_mib", 0.0))
    return sized


def worker_share(total: float, workers: int) -> int:
    """One edge worker's slots for ``total`` connections: the kernel hands each new connection to a worker by
    its hash (reuseport), so a worker holds its share and three standard deviations of the spread more. The
    edge holds the workers' slots, every one of them, and its memory is sized for them all."""
    m = total / workers
    return max(1, math.ceil(m + 3 * math.sqrt(m)))


def edge_ceiling(model: dict, host: Host, allot: dict, cores: float | None = None) -> float:
    """The most requests per second the edge can take with ``cores`` (every processor when None), at its
    processor time per reading with none in flight. Past it, clients wait in the kernel's queue."""
    return min(cores or host.processors, host.processors) * host.speed / edge_per_reading(model, allot)


# Weights the kernel applies as such (kernel_weight of a share): its weights are whole hundredths of the default.
EDGE_WEIGHTS = (0.06, 0.12, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0)


def edge_weight(model: dict, host: Host, allot: dict, rate: int, overload: float) -> float:
    """The least of the edge's processor weights at which, with the clients offering ``overload``, it takes
    all of it and the ingest path still admits ``rate``; else the largest at which the ingest path admits
    ``rate``, the rest of the overload waiting outside; else the largest checked. Only weights the model was
    checked at (dec 6): how the kernel shares the processors at another is a prediction never measured. The
    listed weights inside the checked range are tried, and its ends."""
    edge, ingest = model["ingest"]["edge"], model["ingest"]["part"]
    trial = copy.deepcopy(allot)
    kept = []
    lo, hi = checked_weights(model)[edge]
    for w in sorted({w for w in EDGE_WEIGHTS if lo <= w <= hi} | {lo, hi}):
        trial[edge].weight = w
        tail = run(model, host, trial, overload)[SETTLE // 2:]
        served = sum(s.parts[ingest].served for s in tail) / len(tail)
        if served < 0.98 * rate or any(ps.killed for s in tail for ps in s.parts.values()):
            continue
        if all(s.outside <= 1e-6 * overload for s in tail):
            return w
        kept.append(w)
    return kept[-1] if kept else hi


def unsized(model: dict, host: Host, procs: dict, keepalive: float, retry: int) -> tuple[dict, int, str]:
    """The allotments of these process counts before they are sized, the rate they carry and the part that
    bounds it."""
    base = allotment(model, procs, host)
    base[model["ingest"]["edge"]].keepalive_s = keepalive
    base[model["ingest"]["part"]].retry_after_s = retry
    return (base, *capacity(model, host, base))


_CONFIGURED: dict = {}


def configured(model: dict, host: Host, procs: dict, keepalive: float, retry: int) -> tuple[tuple, tuple]:
    """A configuration's ``unsized`` allotments, rate and bound, and its ``sized_capacity``. The states read
    the host's processors and their speed, never its memory: memory enters only through the sessions a
    configuration leaves room for. So each configuration of a model on processors of one speed is computed
    once, for every memory, swap and running part it is evaluated with."""
    key = (json.dumps(model, sort_keys=True, default=str), host.processors, host.speed,
           tuple(sorted(procs.items())), keepalive, retry)
    if key not in _CONFIGURED:
        start = unsized(model, host, procs, keepalive, retry)
        _CONFIGURED[key] = (start, sized_capacity(model, host, procs, keepalive, retry, start=start))
    return copy.deepcopy(_CONFIGURED[key])


def sized_capacity(model: dict, host: Host, procs: dict, keepalive: float, retry: int,
                   rate: int | None = None, start: tuple | None = None) -> tuple[int, str, dict | None]:
    """The rate these process counts carry with the edge keeping connections ``keepalive`` seconds, once
    their allotments are sized from their states, the part that bounds it, and the allotments; with
    ``rate``, the allotments sized to admit that rate instead of the most they carry. Never above the
    rate the platform's need was measured at: above it the need is not known (ADR-0050 Deferred).
    ``start``: their ``unsized`` allotments and rate, when known."""
    base, top, why = start or unsized(model, host, procs, keepalive, retry)
    if top <= 0:
        return 0, "", None
    measured = int(model["reference_rate"])
    if top > measured:
        top, why = measured, MEASURED
    target = min(top, rate) if rate else top
    sized = size(model, host, base, target)
    # Sized for the target, the allotments carry it, or the most below it they do.
    if judge(model, run(model, host, sized, target)).ok:
        return target, (why if target == top else judge(model, run(model, host, sized, target + 1)).bound), sized
    return (*capacity(model, host, sized), sized)


MEASURED = "the platform's measured need (its reference rate, ADR-0050 Deferred)"


def candidates(model: dict, processors: int) -> list[dict]:
    """Every process count of every process-run part, from one to the processors (no more than the part's
    ``processes_max``)."""
    most = {}
    for p in model["parts"].values():
        if p.get("var"):
            most[p["var"]] = min(processors, int(p.get("processes_max", processors)))
    vars_ = sorted(most)
    return [dict(zip(vars_, combo)) for combo in itertools.product(*(range(1, most[v] + 1) for v in vars_))]


def evaluate(model: dict, host: Host, sessions_for, objective: str = "rate") -> tuple[Evaluation, list]:
    """Every process configuration and edge keepalive sized from its states, the front of rate against
    sessions, and the point the objective chooses (dec 2, 3, 7). A configuration whose states at its
    capacity leave no room for one session admits the highest rate whose states do; one whose states leave
    more sessions at a lower rate gives a point for each, at the highest rate leaving it."""
    points = []
    for procs in candidates(model, host.processors):
        for retry in retry_intervals(model):
            for keepalive in keepalives(model, retry):
                start, (rate, why, sized) = configured(model, host, procs, keepalive, retry)
                if rate <= 0:
                    continue
                n = sessions_for(procs, sized)
                if n < 1:
                    rate, why, sized, n = _fitting(model, host, procs, keepalive, retry, rate, sessions_for,
                                                   start)
                if n < 1:
                    continue
                states = {"processes": procs, "keepalive": keepalive, "retry_after": retry}
                points.append(Evaluation(rate, n, sized, why, states=states))
                floor = max(1, rate // 100)            # the bisection's resolution: the lowest rate judged
                _, _, low = sized_capacity(model, host, procs, keepalive, retry, rate=floor, start=start)
                most = sessions_for(procs, low) if low else 0
                for need in range(n + 1, most + 1):
                    got = _fitting(model, host, procs, keepalive, retry, rate, sessions_for, start, need)
                    if got[0] <= 0:
                        break
                    points.append(Evaluation(got[0], got[3], got[2], got[1], states=dict(states)))
    # Of points alike, the one with the fewest processes and the shortest wait for a refused reading.
    front = []
    for p in sorted(points, key=lambda p: (-p.sessions, -p.rate, sum(p.states["processes"].values()),
                                           p.states["retry_after"])):
        if not any(q.sessions >= p.sessions and q.rate >= p.rate for q in front):
            front.append(p)
    front.sort(key=lambda p: p.sessions)
    return choose(front, objective), front


def _fitting(model: dict, host: Host, procs: dict, keepalive: float, retry: int, top: int, sessions_for,
             start: tuple | None = None, need: int = 1):
    """When the states at ``top`` leave room for fewer than ``need`` sessions: the highest rate below it whose
    states leave it, the clean refusals past it falling with it, by bisection; the rate 0 when none does."""
    lo, hi, best = 0, top, (0, "", None, 0)
    while hi - lo > max(1, top // 100):
        mid = (lo + hi) // 2
        carried, _, sized = sized_capacity(model, host, procs, keepalive, retry, rate=mid, start=start)
        n = sessions_for(procs, sized) if sized else 0
        if n >= need:
            lo, best = mid, (carried, "memory: one notebook session" if need == 1 else
                             f"memory: {need} notebook sessions", sized, n)
        else:
            hi = mid
    return best


def choose(points: list[Evaluation], objective: str) -> Evaluation:
    """The operator's point on the front (dec 2): ``rate`` the highest rate beside one session (the default),
    ``sessions:N`` the highest rate beside N sessions, ``rate:R`` the most sessions at R readings/s or more."""
    if not points:
        raise ValueError("no allotment carries one notebook session on these resources")
    kind, _, arg = (objective or "rate").partition(":")
    if kind == "rate" and not arg:
        return max(points, key=lambda p: (p.rate, -sum(p.states["processes"].values()), -p.states["retry_after"]))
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


GRADIENT_MEMORY_MIB = 1024


def needed(point: Evaluation, objective: str | None) -> int:
    """The sessions the objective holds the point to: N for ``sessions:N``, the point's own for ``rate:R``,
    else one."""
    kind, _, arg = (objective or "rate").partition(":")
    return int(arg) if kind == "sessions" else point.sessions if arg else 1


def gradient(model: dict, host: Host, point: Evaluation, sessions_for=None, need: int = 1) -> dict:
    """What one more processor, a GiB more memory, or one more process of each process-run part adds to the
    chosen point's rate (dec 5), each neighbour evaluated as the point was: its allotments sized from its
    own states, its rate the highest whose states leave room for the sessions the objective holds it to."""
    base = point.rate
    procs, keepalive, retry = point.states["processes"], point.states["keepalive"], point.states["retry_after"]

    def rate(h: Host, p: dict) -> int:
        start, (top, _, sized) = configured(model, h, p, keepalive, retry)
        if sessions_for is None or top <= 0 or sessions_for(p, sized, h) >= need:
            return top
        return _fitting(model, h, p, keepalive, retry, top, lambda q, a: sessions_for(q, a, h), start, need)[0]

    more = Host(host.processors + 1, host.speed, host.memory_mib, host.swap_mib)
    out = {"processor": rate(more, procs) - base}
    if sessions_for is not None:
        bigger = Host(host.processors, host.speed, host.memory_mib + GRADIENT_MEMORY_MIB, host.swap_mib)
        out["memory_gib"] = rate(bigger, procs) - base
    for var in procs:
        out[var] = rate(host, {**procs, var: procs[var] + 1}) - base
    return out


def extrapolated(model: dict, host: Host, rate: int, allot: dict | None = None) -> bool:
    """Whether a prediction lies outside what the model was checked over (dec 6): the processors, the rate,
    the new connections per second the edge takes when the fleet opens one per reading, each part's
    processes past the count it was checked at, and each part's processor weight outside those it was checked
    at."""
    c = model["checked"]
    new = rate * (new_connection_share(model, allot) if allot else 0.0)
    counts = c.get("processes", {})
    past = allot is not None and any(
        k in allot and allot[k].processes > int(counts.get(p["var"], allot[k].processes))
        for k, p in model["parts"].items() if "var" in p)
    weighed = allot is not None and any(
        k in allot and not lo - 1e-9 <= allot[k].weight <= hi + 1e-9 for k, (lo, hi) in checked_weights(model).items())
    return not (c["processors_min"] <= host.processors <= c["processors_max"] and rate <= c["rate_max"]
                and new <= c["new_connections_max"]) or past or weighed


def checked_weights(model: dict) -> dict[str, tuple[float, float]]:
    """Each part's processor weights the model was checked at: those ``[checked.weights]`` names, measured, else
    the one the reference deployment ran it with (its share's kernel weight)."""
    named = model["checked"].get("weights", {})
    unknown = sorted(set(named) - set(model["parts"]))
    if unknown:
        raise ValueError(f"[checked.weights] {unknown}: no such part")
    out = {}
    for k, p in model["parts"].items():
        lo, hi = named.get(k, (p.get("weight", 1.0), p.get("weight", 1.0)))
        out[k] = (float(lo), float(hi))
    return out


# --- the controller's model (ADR-0054 dec 7) ---------------------------------------------------------------

KINDS = {"edge": "edge", "ingest": "path", None: "consumer"}
CONTROLLER_SECTIONS = ("criteria", "latency", "pool")


def controller_model(model: dict, host: Host, allot: dict) -> dict:
    """The system model and parameters the platform supplies to its controller, in the controller's form:
    each part's kind and parameters, its memory joined from the budget, the host and the allotment the
    deployment is written with, and the range the parameters were checked over. Nothing in it is kept by
    hand; it is written from this model at a point."""
    parts = {}
    for k, p in model["parts"].items():
        q = {n: v for n, v in p.items() if isinstance(v, (int, float, bool)) and n not in ("path", "measured")}
        q["kind"] = KINDS[p.get("path")]
        parts[k] = q
    ing = model["ingest"]
    flow = {"edge": ing["edge"], "admission": ing["part"], "reading_interval_s": float(ing["reading_interval_s"]),
            "fleet": ing.get("fleet", "devices")}
    flow.update({n: ing[n] for n in ("sensors", "member_share") if ing.get(n)})
    out = {s: {n: v for n, v in model[s].items() if n != "measured"} for s in CONTROLLER_SECTIONS if s in model}
    out.update({"reference": {"rate": int(model["reference_rate"])},
                "memory": {"swap_slowdown": float(model["memory"]["swap_slowdown"])},
                "flow": flow,
                "host": {"processors": host.processors, "speed": host.speed, "memory_mib": host.memory_mib,
                         "swap_mib": host.swap_mib, "outside": float(model.get("host", {}).get("outside", 0.0))},
                "parts": parts,
                "allotment": {k: {n: getattr(a, n) for n in CONTROLLER_ALLOTMENT if getattr(a, n) is not None}
                              for k, a in allot.items()}})
    # The range the parameters were checked over, the load beside the platform and the parts' weights included:
    # outside it the controller does not steer (ADR-0054 dec 3).
    c = model["checked"]
    counts = c.get("processes", {})
    unknown = sorted(set(counts) - {p["var"] for p in model["parts"].values() if "var" in p})
    if unknown:
        raise ValueError(f"[checked.processes] {unknown}: no part carries these counts")
    out["identified"] = {"checked": {
        **{n: c[n] for n in ("processors_min", "processors_max", "rate_max", "new_connections_max", "busy_max",
                         "busy_rate_max")},
        "processes": {k: int(counts[p["var"]]) for k, p in model["parts"].items() if p.get("var") in counts},
        "weights": {k: list(w) for k, w in checked_weights(model).items()}}}
    return out


def controller_manifest(out: dict, system_version: str, produced_by: str, produced_at: str) -> dict:
    """Where the controller's model ``out`` came from, beside it (ADR-0054 dec 7): the platform and the revision it
    describes, the generator, when, and the range it was checked over. The parameters carry no held-out errors, so
    none are named; the controller keeps the version it replaces."""
    return {"system": "industryflow", "system_version": system_version, "produced_by": produced_by,
            "produced_at": produced_at, "checked": out["identified"]["checked"], "errors": {}, "parent": None}


CONTROLLER_ALLOTMENT = ("processes", "weight", "cpu_limit", "memory_mib", "swap_mib", "bound", "connections",
                        "upstream", "keepalive_s", "retry_after_s")
