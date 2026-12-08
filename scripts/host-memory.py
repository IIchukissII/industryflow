#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The resource budget of a single host (ADR-0050; the notebook pool, ADR-0018 dec 6): every long-running
Compose service's memory and swap limits, heaps and process counts, the notebook pool and its swap, each notebook profile's
guarantee, and the capacities the tenants' caps are shares of (ADR-0050 dec 4, ADR-0049 dec 14), derived
from the platform's measured need and the host's memory, swap and processors.

    scripts/host-memory.py [--env .env] [--mem-total-mb N] [--swap-total-mb N] [--cpus N] [--print | --profiles]

A service's memory follows its software and its load, not the host, so deploy/host-memory.toml holds each
service's measured need at the reference rate, in two parts: resident, the pages it keeps in use, which
must sit in memory; and cold, the pages it holds but does not touch, which may sit in swap. A service's
memory limit is its resident part times the headroom, and its memory-and-swap limit adds its cold part.
No amount is chosen: the host's memory holds every resident part and the reserve, and what is left is the
notebook pool; its swap holds the cold parts, and what is left is the pool's swap. What of the cold parts
the swap cannot hold sits in memory.

The notebook sessions run in one cgroup whose limits are the pool and its swap (ADR-0050 dec 5): within it
a session may grow into the whole pool, and the pool guarantees each its profile's measured resident part
times the headroom. The cgroup is a systemd slice where Docker's cgroup driver is systemd, else a cgroupfs
path; the hub sets its limits before each of its starts (services/notebook_hub/pool.py).

The services that run are those Compose runs: every service without a profile, and those of the profiles
COMPOSE_PROFILES names, from the environment or else the env file, as Compose reads it. A service of
another profile holds no memory of the host; its variables are written all the same, since Compose reads
every service's. A profile no measured long-running service has, a job's among them (`docker compose
--profile <job> run`), is refused: `up` would start the job with every deploy.

A service that runs its work in processes runs as many as its measured processor time at that capacity
fills, at least one (ADR-0050 dec 9).

The capacities: the readings the ingest path carries per second, the host's processors times the rate
measured per processor, at most the highest rate the need was measured at; and the notebook sessions the
pool holds at once, the pool over one authoring session's guarantee.

The host is the memory and the processors the Docker engine has for its containers (`docker info`: the
host's on Linux, the virtual machine's under Docker Desktop) and the swap of /proc/meminfo, or
--mem-total-mb, --swap-total-mb and --cpus for planning. The values are written into a block of the env file between two marker
lines, replacing the block written before; the rest of the file is the operator's and is kept. Compose
reads them; a service whose variable is missing does not start. scripts/box-deploy.sh runs this on every
deploy.

Refuses (exit 2), writing nothing, when the platform, the reserve and one authoring session's guarantee do
not fit the host's memory, naming what the host lacks.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import tomllib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import performance_model  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
NEED = ROOT / "deploy" / "host-memory.toml"
SYSTEM_MODEL = ROOT / "deploy" / "system-model.toml"
BEGIN = "# >>> host memory budget (scripts/host-memory.py; do not edit) >>>"
END = "# <<< host memory budget <<<"
MIB = 1024 * 1024
# The notebook pool's cgroup (ADR-0018 dec 6): a systemd slice under the systemd driver, which nests it under
# industryflow.slice by its name; a path of its own under cgroupfs.
POOL_SLICE = "industryflow-notebooks.slice"
POOL_PATH = "/industryflow-notebooks"


def _docker_info(field: str, flag: str) -> str:
    try:
        return subprocess.run(["docker", "info", "--format", "{{." + field + "}}"], capture_output=True, text=True,
                              timeout=30, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        raise SystemExit(f"host-memory: cannot ask Docker for its {field} ({e}); pass {flag}") from None


def mem_total_mib() -> int:
    """The memory the Docker engine has for its containers, in MiB."""
    out = _docker_info("MemTotal", "--mem-total-mb")
    if not out.isdigit() or int(out) <= 0:
        raise SystemExit(f"host-memory: Docker reports no memory total ({out!r}); pass --mem-total-mb")
    return int(out) // MIB


def cpus() -> int:
    """The processors the Docker engine has for its containers."""
    out = _docker_info("NCPU", "--cpus")
    if not out.isdigit() or int(out) <= 0:
        raise SystemExit(f"host-memory: Docker reports no processors ({out!r}); pass --cpus")
    return int(out)


def cgroup_driver() -> str:
    """Docker's cgroup driver, ``systemd`` or ``cgroupfs``."""
    out = _docker_info("CgroupDriver", "--cgroup-driver")
    if out not in ("systemd", "cgroupfs"):
        raise SystemExit(f"host-memory: unknown Docker cgroup driver {out!r}; pass --cgroup-driver")
    return out


def swap_total_mib() -> int:
    """The host's swap, in MiB (Linux)."""
    try:
        for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("SwapTotal:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    raise SystemExit("host-memory: no SwapTotal in /proc/meminfo; pass --swap-total-mb")


def limit_var(service: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", service.upper()) + "_MEM_LIMIT"


def swap_limit_var(service: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", service.upper()) + "_MEMSWAP_LIMIT"


def _held(need: dict, mib: float) -> float:
    """A resident part with its margin: the headroom, at least ``margin_mib`` over the measurement. A small
    service's bursts (a worker, a burst of connections) are an amount, not a fraction; the margin also keeps
    every limit above 0, which Docker reads as none."""
    return max(mib * float(need["headroom"]), mib + int(need["margin_mib"]))


def running(need: dict, profiles: set[str] | None) -> dict:
    """``need`` with only the services that run: each without a profile, and each of the ``profiles``;
    None runs every one. ``ValueError`` for a profile no measured service has."""
    if profiles is None:
        return need
    known = {s["profile"] for s in need["services"].values() if "profile" in s}
    if profiles - known:
        raise ValueError(f"COMPOSE_PROFILES names {', '.join(sorted(profiles - known))}, which no long-running "
                         f"service has (the running parts: {', '.join(sorted(known))}); a job runs with "
                         f"`docker compose --profile <job> run`, never with `up`")
    services = {n: s for n, s in need["services"].items() if s.get("profile", "") in profiles | {""}}
    return {**need, "services": services}


def unmeasured(need: dict, profiles: set[str] | None) -> tuple[list[str], list[str]]:
    """The running services the performance model does not measure (ADR-0053 dec 3): their memory is their
    measured need, their processors and wait the model's rest-of-platform fit, an assumption. And the running
    services the system model does not hold, which tests/config_guards/test_system_model.py refuses."""
    parts = tomllib.loads(SYSTEM_MODEL.read_text())["parts"]
    services = sorted(running(need, profiles)["services"])
    return ([n for n in services if n in parts and "measured" not in parts[n]],
            [n for n in services if n not in parts])


def compose_profiles(env: pathlib.Path) -> set[str]:
    """The profiles Compose runs: COMPOSE_PROFILES from the environment, else from the env file."""
    raw = os.environ.get("COMPOSE_PROFILES")
    if raw is None:
        text = env.read_text() if env.exists() else ""
        found = re.findall(r"^COMPOSE_PROFILES=(.*)$", text, flags=re.M)
        raw = found[-1].strip().strip("'\"") if found else ""
    return {p.strip() for p in raw.split(",") if p.strip()}


def counted(need: dict, counts: dict | None) -> dict:
    """``need`` with each process-run service's parts for its process count: the need measured with
    ``measured_processes``, and each process beyond or short of it its measured part (ADR-0050 dec 9)."""
    if not counts:
        return need
    services = {}
    for name, s in need["services"].items():
        p = s.get("processes")
        if p is None or p["var"] not in counts:
            services[name] = s
            continue
        more = int(counts[p["var"]]) - int(p["measured_processes"])
        if more == 0:
            services[name] = s
            continue
        if "resident_per_process_mib" not in p or "cold_per_process_mib" not in p:
            raise ValueError(f"{name}: {counts[p['var']]} processes, its need measured with "
                             f"{p['measured_processes']} and no part per process: measure it again (ADR-0050 dec 9)")
        services[name] = {**s, "resident_mib": float(s["resident_mib"]) + more * float(p["resident_per_process_mib"]),
                          "cold_mib": max(0.0, float(s["cold_mib"]) + more * float(p["cold_per_process_mib"]))}
    return {**need, "services": services}


def setting(env: pathlib.Path, name: str) -> str:
    """An operator's input from the environment, else from the env file; empty when unset."""
    raw = os.environ.get(name)
    if raw is None:
        text = env.read_text() if env.exists() else ""
        found = re.findall(rf"^{name}=(.*)$", text, flags=re.M)
        raw = found[-1].strip().strip("'\"") if found else ""
    return raw


def objective(env: pathlib.Path) -> str:
    """The operator's point on the front (ADR-0051 dec 2): PERFORMANCE_OBJECTIVE; unset is the highest rate
    beside one notebook session."""
    return setting(env, "PERFORMANCE_OBJECTIVE") or "rate"


def fleet(model: dict, env: pathlib.Path) -> dict:
    """The model with the deployment's fleet (ADR-0052 dec 6): FLEET_READING_INTERVAL_SECONDS, the time
    between two readings of one device; unset, the reference fleet's."""
    raw = setting(env, "FLEET_READING_INTERVAL_SECONDS")
    if not raw:
        return model
    try:
        interval = float(raw)
    except ValueError:
        raise ValueError(f"FLEET_READING_INTERVAL_SECONDS={raw!r}: seconds, a number") from None
    if not interval > 0:
        raise ValueError(f"FLEET_READING_INTERVAL_SECONDS={raw!r}: more than 0 seconds")
    return {**model, "ingest": {**model["ingest"], "reading_interval_s": interval}}


def platform_limits(need: dict, swap_mib: int | None = None) -> dict:
    """Each service's ``(memory, memory and swap)`` limits in MiB: its measured resident and cold need,
    times the headroom. With ``swap_mib`` smaller than the cold parts, the cold pages that do not fit the swap
    sit in memory: each service's memory limit takes the same fraction of its cold part."""
    headroom = float(need["headroom"])
    cold = sum(float(s["cold_mib"]) for s in need["services"].values())
    swapped = 1.0 if swap_mib is None or cold == 0 else min(1.0, swap_mib / (cold * headroom))
    probes = {"python": int(need["probe"]["python_mib"])}
    out = {}
    for name, s in need["services"].items():
        res, part = float(s["resident_mib"]), float(s["cold_mib"])
        # A healthcheck runs beside the service, whatever its size: an interpreter (``probe``) or the
        # measured processes of any other probe (``probe_mib``).
        probe = probes[s["probe"]] if "probe" in s else int(s.get("probe_mib", 0))
        mem = int(_held(need, res) + part * headroom * (1 - swapped)) + probe
        out[name] = (mem, max(mem, int(_held(need, res) + part * headroom) + probe))
    return out


def session_var(profile: str) -> str:
    return f"NOTEBOOK_{profile.upper()}_GUARANTEE_MIB"


def guarantees(need: dict) -> dict:
    """What the pool guarantees one session of each profile, in MiB (ADR-0050 dec 5): its measured resident
    part with its margin. A session has no size: it may grow into what the pool leaves."""
    return {p: int(_held(need, float(s["resident_mib"]))) for p, s in need["sessions"].items()}


def reserve_mib(need: dict) -> int:
    """What runs beside the containers, measured, times the headroom."""
    r = need["reserve"]
    return int((int(r["host_mib"]) + int(r["one_shot_mib"])) * float(need["headroom"]))


def processes(need: dict, capacity: int) -> dict:
    """Each process count of a service whose work is its users' (ADR-0050 dec 9): as many processes as the
    processor time it uses fills, with the headroom, at least one; the time at the reference rate scaled to
    the ``capacity`` the deployment carries, or on the journeys, whichever is larger. The ingest path's
    counts are the performance model's (``evaluate``)."""
    rate = int(need["reference"]["readings_per_second"])
    out = {}
    for s in need["services"].values():
        p = s.get("processes")
        if p is None:
            continue
        cpu = max(float(p["cpu_at_reference"]) * capacity / rate, float(p["cpu_on_journeys"]))
        out[p["var"]] = str(max(1, math.ceil(cpu * float(need["headroom"]))))
    return out


def state_need(need: dict, model: dict, allot: dict | None) -> dict:
    """``need`` with each service of a part taking its part's memory state at the chosen allotment: what its
    rate, its queue and its connections add to the measured need, shared over a part's services by that need
    (ADR-0051 dec 1, 7). The state holds the allotment's processes; a process-run service's is taken at its
    measured count, which ``counted`` adds to."""
    if not allot:
        return need
    services = dict(need["services"])
    for k, p in model["parts"].items():
        names = [n for n in p["services"] if n in services]
        if not names or len(names) != len(p["services"]) or allot[k].memory_state_mib is None:
            continue
        if len(names) == 1:
            name = names[0]
            procs = services[name].get("processes")
            more = (allot[k].processes - int(procs["measured_processes"])) if procs else 0
            if more and "resident_per_process_mib" not in procs:
                raise ValueError(f"{name}: {allot[k].processes} processes, measured at "
                                 f"{procs['measured_processes']}, and no part per process: measure it again "
                                 f"(ADR-0050 dec 9)")
            per = float(procs["resident_per_process_mib"]) if more else 0.0
            services[name] = {**services[name], "resident_mib": allot[k].memory_state_mib - more * per}
            continue
        # A part of several services: what its state adds to their measured need, shared by that need. Its
        # processes are not one service's, so a service of it run in processes has no count to take.
        run = [n for n in names if services[n].get("processes")]
        if run:
            raise ValueError(f"part {k}: {', '.join(run)} run in processes, and the part holds several services: "
                             f"its state has no count per service (ADR-0050 dec 9, ADR-0051 dec 1)")
        base = sum(float(services[n]["resident_mib"]) for n in names)
        grown = allot[k].memory_state_mib - base
        for n in names:
            share = float(services[n]["resident_mib"]) / base if base > 0 else 1 / len(names)
            services[n] = {**services[n], "resident_mib": float(services[n]["resident_mib"]) + grown * share}
    return {**need, "services": services}


def pool_mib(need: dict, host_mib: int, swap_mib: int, counts: dict, profiles: set[str] | None) -> int:
    """The notebook pool the host leaves with these process counts (ADR-0050 dec 4)."""
    limits = platform_limits(running(counted(need, counts), profiles), swap_mib)
    return host_mib - sum(mem for mem, _ in limits.values()) - reserve_mib(need)


class Shortfall(ValueError):
    """No allotment leaves room for one session: the one that comes closest, its process counts and its
    allotments, whose memory states say what the host lacks."""

    def __init__(self, message: str, processes: dict, allot: dict):
        super().__init__(message)
        self.processes, self.allot = processes, allot


def evaluate(need: dict, model: dict, host_mib: int, swap_mib: int, *, processors: int, speed: float,
             objective: str = "rate", profiles: set[str] | None = None):
    """The deployment's point on the front of rate against notebook sessions (ADR-0051 dec 2, 3, 7), and the
    front: each process configuration's allotments sized from the model's states, beside the sessions its
    memory leaves room for. ``ValueError`` when no configuration leaves room for one session."""
    least = guarantees(need)["authoring"]
    users = processes(need, int(need["reference"]["readings_per_second"]))
    host = performance_model.Host(processors, speed, host_mib, swap_mib)

    seen = []

    def sessions_for(procs: dict, allot: dict) -> int:
        pool = pool_mib(state_need(need, model, allot), host_mib, swap_mib, {**users, **procs}, profiles)
        seen.append((pool, procs, allot))
        return pool // least if pool >= least else 0

    try:
        return performance_model.evaluate(model, host, sessions_for, objective)
    except ValueError as e:
        if not seen:
            raise
        _, procs, allot = max(seen, key=lambda s: s[0])
        raise Shortfall(str(e), procs, allot) from e


def admission(model: dict, point, processors: int) -> dict:
    """The ingest path's bound and the edge's sizing at the chosen allotment (ADR-0052 dec 2, 3, 7): each
    ingestion process's share of the readings in flight; the time the edge keeps a client's connection
    open; per edge worker, one per processor, its slots for the connections from the clients and to the
    service (the kernel spreads new connections over the workers, reuseport), a descriptor for each and
    those the worker holds of its own (listening sockets, logs, pipes)."""
    ingest, edge = model["ingest"]["part"], model["ingest"]["edge"]
    a = point.allot
    clients, upstream = math.ceil(a[edge].connections / processors), math.ceil(a[edge].upstream / processors)
    return {"INGESTION_IN_FLIGHT_PER_PROCESS": str(math.ceil(a[ingest].bound / a[ingest].processes)),
            "INGESTION_RETRY_AFTER_SECONDS": str(a[ingest].retry_after_s),
            "INGESTION_EDGE_KEEPALIVE": f"{round(a[edge].keepalive_s * 1000)}ms",
            "INGESTION_EDGE_UPSTREAM_KEEPALIVE": str(upstream),
            "INGESTION_EDGE_WORKER_CONNECTIONS": str(clients + upstream),
            "INGESTION_EDGE_OPEN_FILES": str(clients + upstream + int(model["parts"][edge]["descriptors_own"]))}


def budget(need: dict, host_mib: int, swap_mib: int, driver: str = "systemd", *, processors: int,
           speed: float = 1.0, objective: str = "rate", profiles: set[str] | None = None,
           model: dict | None = None) -> dict:
    """Every variable of the budget, by name, with the services of ``profiles`` running (None: every one),
    at the allotment the performance model chooses for ``objective`` on processors of ``speed`` (ADR-0051).
    ``ValueError`` when the platform and one authoring session do not fit the host."""
    model = model or performance_model.load()
    least = guarantees(need)
    closest = None
    try:
        point, _ = evaluate(need, model, host_mib, swap_mib, processors=processors, speed=speed,
                            objective=objective, profiles=profiles)
    except Shortfall as e:
        point, closest = None, e
    users = processes(need, point.rate if point else int(need["reference"]["readings_per_second"]))
    procs, allot = (point.states["processes"], point.allot) if point else \
        ((closest.processes, closest.allot) if closest else ({}, None))
    counts = {**users, **procs}
    sized = counted(state_need(need, model, allot), counts)
    limits = platform_limits(running(sized, profiles), swap_mib)
    reserve = reserve_mib(need)
    resident = sum(mem for mem, _ in limits.values())
    pool = host_mib - resident - reserve
    if point is None or pool < least["authoring"]:
        # More swap helps only while some cold part sits in memory.
        cold = sum(both - mem for mem, both in platform_limits(running(sized, profiles)).values())
        held = min(least['authoring'] - pool, cold - swap_mib)
        swap = f" (more swap would hold up to {held} MiB of it, cold pages)" if swap_mib < cold else ""
        raise ValueError(f"the platform keeps {resident} MiB in memory (with {swap_mib} MiB of swap), the reserve is "
                         f"{reserve} MiB and one notebook session needs {least['authoring']} MiB; this host has "
                         f"{host_mib} MiB: it lacks {least['authoring'] - pool} MiB of memory{swap}")
    out = {}
    # A service that does not run holds nothing of the host; Compose reads its variables all the same.
    every = {**platform_limits(sized, swap_mib), **limits}
    for name, (mem, both) in every.items():
        out[limit_var(name)] = f"{mem}m"
        out[swap_limit_var(name)] = f"{both}m"
    out.update(heaps(need, {name: mem for name, (mem, _) in every.items()}, reserve))
    out["NOTEBOOK_MEMORY_SHARE_MIB"] = str(pool)
    out["NOTEBOOK_SWAP_SHARE_MIB"] = str(max(0, swap_mib - sum(both - mem for mem, both in limits.values())))
    for profile, mib in least.items():
        out[session_var(profile)] = str(mib)
    out["NOTEBOOK_CGROUP_PARENT"] = POOL_SLICE if driver == "systemd" else POOL_PATH
    # The capacities the tenants' caps are shares of (ADR-0049 dec 14), at the chosen allotment (ADR-0051 dec 3).
    out["INGEST_CAPACITY_READINGS_PER_SECOND"] = str(point.rate)
    out.update({k: str(v) for k, v in counts.items()})
    out.update(admission(model, point, processors))
    # Each weighted part's processor share per service, from the allotment (ADR-0053 dec 4): the edge's the
    # largest at which the admitted readings keep the capacity (ADR-0051 dec 7, ADR-0052 dec 8).
    out.update(processor_shares(model, point.allot))
    out["NOTEBOOK_SESSION_CAPACITY"] = str(pool // least["authoring"])
    return out


# The heaps of a JVM: its live set, the old generation after a full collection under the reference load.
JVM_HEAPS = ("jvm-opts", "size")


def heaps(need: dict, memory: dict, reserve: int) -> dict:
    """Each heap and Postgres setting, by variable, from its service's memory in MiB (``memory``): on a single
    host its memory limit, on a cluster its request (ADR-0050 dec 7)."""
    out = {}
    for name, s in need["services"].items():
        heap = s.get("heap")
        if heap is None or name not in memory:
            continue
        if heap["kind"] in JVM_HEAPS:
            # A JVM's heap is its measured live set times the collector's headroom, never a fraction of its
            # memory: a collector that may grow the heap to its ceiling fills it, and the ceiling would
            # become the need (ADR-0050 dec 8).
            mib = int(float(heap["live_mib"]) * float(need["heap_headroom"]))
        else:
            mib = int(memory[name] * float(heap["fraction"]))
        mib = max(mib, int(heap.get("min_mib", 0)))
        if heap["kind"] == "jvm-opts":
            out[heap["var"]] = f"-Xms{mib}m -Xmx{mib}m"
        elif heap["kind"] == "size":
            out[heap["var"]] = f"{mib}m"
        elif heap["kind"] == "redis":
            out[heap["var"]] = f"{mib}mb"
        else:
            raise ValueError(f"{name}: unknown heap kind {heap['kind']!r}")
    if "timescaledb" in memory:
        for var, setting in need.get("postgres", {}).items():
            of = memory["timescaledb"] if setting["of"] == "limit" else reserve
            out[var] = f"{int(of * float(setting['fraction']))}MB"
    return out


def chart_point(need: dict, env: pathlib.Path | None = None):
    """The reference deployment's evaluated point (ADR-0051 dec 4, 7): a pod carries what the reference
    host's processors carry for the operator's objective and fleet, its memory the states its allotment
    holds there, its bound and edge sizing that allotment's. A cluster's notebook sessions run on their own
    nodes, so a node's memory is not shared with them: the evaluation leaves the single host's notebook pool
    out."""
    model = performance_model.load()
    if env is not None:
        model = fleet(model, env)
    r = model["reference"]
    point, _ = evaluate(need, model, CLUSTER_NODE_MIB, int(r["swap_mib"]), processors=int(r["processors"]),
                        speed=1.0, objective=objective(env) if env is not None else "rate")
    return model, point


# A node's memory for the chart's evaluation: no single host's notebook pool bounds a pod.
CLUSTER_NODE_MIB = 1 << 20


def chart_resources(need: dict, env: pathlib.Path | None = None) -> dict:
    """The chart's memory (ADR-0050 dec 7), from the same measurement: for each measured service the chart
    runs, its request, the resident part with its margin (a part the model holds alone, its memory state at
    the reference deployment's allotment, ADR-0051 dec 7), and its limit, the resident and cold parts, since a
    node gives a workload no swap; an exec probe's processes beside both where the chart's probe runs
    inside the container (a Python interpreter, or another probe's measured part). Heaps and Postgres settings of the request, as on a single host of its memory
    limit; and each notebook profile's guarantee."""
    headroom, chart = float(need["headroom"]), need["chart"]
    probe = int(need["probe"]["python_mib"])
    model, point = chart_point(need, env)
    # A pod's processes at the reference rate: a cluster's ingest capacity is not derived (ADR-0050
    # Deferred), and it carries more with more pods. The ingest path's and the stream's consumers' are
    # the evaluated point's (ADR-0051 dec 3, ADR-0005 dec 7). Each pod's need is for its count (ADR-0050 dec 9).
    pod_processes = {**processes(need, int(need["reference"]["readings_per_second"])), **point.states["processes"]}
    held_need = counted(state_need(need, model, point.allot), {k: int(v) for k, v in pod_processes.items()})
    services = {}
    for name in chart["services"]:
        s = held_need["services"][name]
        extra = probe if name in chart["python_probes"] else (
            int(s.get("probe_mib", 0)) if name in chart.get("exec_probes", []) else 0)
        held = _held(need, float(s["resident_mib"]))
        services[name] = (int(held) + extra, int(held + float(s["cold_mib"]) * headroom) + extra)
    return {
        "services": {n: {"requests": {"memory": f"{r}Mi"}, "limits": {"memory": f"{lim}Mi"}}
                     for n, (r, lim) in services.items()},
        "heaps": heaps(need, {n: r for n, (r, _) in services.items()}, reserve_mib(need)),
        "notebookGuarantees": {p: f"{mib}Mi" for p, mib in guarantees(need).items()},
        "processes": pod_processes,
        # A pod's share of the readings in flight, and what one pod adds to the ingress controller's
        # connections, descriptors and kept-alive upstream connections: the reference deployment's
        # evaluated allotment, as a pod carries the reference rate (ADR-0052 dec 5).
        "admission": admission(model, point, processors=1),
    }


CHART_VALUES = ROOT / "deploy" / "helm" / "industryflow" / "values.yaml"
CHART_BEGIN = "# >>> measured resources (scripts/host-memory.py --helm; do not edit) >>>"
CHART_END = "# <<< measured resources <<<"


def chart_block(need: dict, env: pathlib.Path | None = None) -> str:
    """The chart values' block, YAML in a fixed order, between its two marker lines."""
    r = chart_resources(need, env)
    lines = [CHART_BEGIN, "measuredResources:", "  services:"]
    for name, v in r["services"].items():
        lines.append(f"    {name}: {{ requests: {{ memory: {v['requests']['memory']} }}, "
                     f"limits: {{ memory: {v['limits']['memory']} }} }}")
    lines.append("  heaps:")
    lines += [f'    {var}: "{value}"' for var, value in r["heaps"].items()]
    lines.append("  notebookGuarantees:")
    lines += [f"    {p}: {v}" for p, v in r["notebookGuarantees"].items()]
    lines.append("  processes:")
    lines += [f'    {var}: "{n}"' for var, n in r["processes"].items()]
    lines.append("  admission:")
    lines += [f'    {var}: "{n}"' for var, n in r["admission"].items()]
    return "\n".join(lines + [CHART_END])


def write_chart(values: pathlib.Path, need: dict, env: pathlib.Path | None = None) -> None:
    """Replace the chart values' block in place, or append it; the rest of the file is kept."""
    text = values.read_text()
    block = chart_block(need, env)
    if CHART_BEGIN in text:
        text = re.sub(rf"{re.escape(CHART_BEGIN)}.*?{re.escape(CHART_END)}", lambda _: block, text, flags=re.S)
    else:
        text = text.rstrip("\n") + "\n\n" + block + "\n"
    values.write_text(text)


def processor_shares(model: dict, allot: dict) -> dict[str, str]:
    """Each part that names a `shares_var`: its services' processor share, the one whose kernel weight is the
    part's weight in the allotment over its services (performance_model.shares_for). At least 2, the least
    Docker takes: 0 would read as unset, the default 1024, and make the lightest part as heavy as any."""
    return {p["shares_var"]: str(performance_model.shares_for(allot[name].weight / len(p["services"])))
            for name, p in model["parts"].items() if "shares_var" in p}


def write_block(env: pathlib.Path, values: dict) -> None:
    text = env.read_text() if env.exists() else ""
    kept = re.sub(rf"\n?{re.escape(BEGIN)}.*?{re.escape(END)}\n?", "\n", text, flags=re.S).rstrip("\n")
    for name in values:
        if re.search(rf"^{name}=", kept, flags=re.M):
            raise ValueError(f"{env} sets {name} outside the budget block; remove it there")
    block = "\n".join([BEGIN, *[f"{k}={v}" for k, v in values.items()], END])
    env.write_text((kept + "\n\n" if kept else "") + block + "\n")


def write_controller_model(path: pathlib.Path, out: dict, manifest: dict) -> None:
    """The model, then its manifest, each written whole by a rename: a manifest a reader sees unchanged across
    its read of the model is that model's."""
    for target, body in ((path, out), (path.with_name(path.name + ".manifest"), manifest)):
        part = target.with_name(f".{target.name}.part")
        part.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n")
        os.replace(part, target)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--env", default=str(ROOT / ".env"))
    p.add_argument("--mem-total-mb", type=int)
    p.add_argument("--swap-total-mb", type=int)
    p.add_argument("--cpus", type=int)
    p.add_argument("--cgroup-driver", choices=("systemd", "cgroupfs"))
    p.add_argument("--speed", type=float,
                   help="the processors' speed against the reference, for planning; else measured here")
    p.add_argument("--print", action="store_true", help="print the budget, write nothing")
    p.add_argument("--helm", action="store_true", help="write the chart's measuredResources block instead")
    p.add_argument("--controller-model", metavar="FILE",
                   help="also write the controller's model at the chosen point (ADR-0054 dec 7), as JSON, and its "
                        "manifest in FILE.manifest")
    p.add_argument("--system-version", metavar="REVISION",
                   help="with --controller-model: the revision the model describes, as the services report it")
    p.add_argument("--profiles", action="store_true",
                   help="print the running profiles COMPOSE_PROFILES names, one per line, and write nothing")
    a = p.parse_args()
    if a.controller_model and not a.system_version:
        p.error("--controller-model: --system-version, the revision the model describes")
    need = tomllib.loads(NEED.read_text())
    if a.helm:
        # The objective and the fleet the chart's operator gives, as a host's are read (ADR-0051 dec 4).
        write_chart(CHART_VALUES, need, pathlib.Path(a.env))
        print(f"host-memory: measuredResources for {len(need['chart']['services'])} services in {CHART_VALUES}")
        return 0
    env = pathlib.Path(a.env)
    if a.profiles:
        try:
            profiles = compose_profiles(env)
            running(need, profiles)
        except ValueError as e:
            print(f"host-memory: {e}", file=sys.stderr)
            return 2
        print("\n".join(sorted(profiles)))
        return 0
    host = a.mem_total_mb or mem_total_mib()
    swap = a.swap_total_mb if a.swap_total_mb is not None else swap_total_mib()
    processors = a.cpus or cpus()
    driver = a.cgroup_driver or cgroup_driver()
    try:
        model = fleet(performance_model.load(), env)
    except ValueError as e:
        print(f"host-memory: {e}", file=sys.stderr)
        return 2
    spd = a.speed if a.speed is not None else performance_model.speed(model, performance_model.calibrate(processors))
    goal = objective(env)
    try:
        profiles = compose_profiles(env)
        values = budget(need, host, swap, driver, processors=processors, speed=spd, objective=goal,
                        profiles=profiles, model=model)
        point, front = evaluate(need, model, host, swap, processors=processors, speed=spd, objective=goal,
                                profiles=profiles)
        print(f"host-memory: fleet: a reading every {model['ingest']['reading_interval_s']} s per device; the "
              f"edge keeps a connection {point.states['keepalive']} s; a refusal names "
              f"{point.states['retry_after']} s and the edge refuses up to "
              f"{round(point.allot[model['ingest']['edge']].refusals)} readings/s past capacity cleanly",
              file=sys.stderr)
        machine = performance_model.Host(processors, spd, host, swap)
        least = guarantees(need)["authoring"]
        users = processes(need, int(need["reference"]["readings_per_second"]))

        def sessions_on(procs: dict, allot: dict, h: performance_model.Host) -> int:
            pool = pool_mib(state_need(need, model, allot), h.memory_mib, swap, {**users, **procs}, profiles)
            return pool // least if pool >= least else 0

        more = performance_model.gradient(model, machine, point, sessions_on, performance_model.needed(point, goal))
        extra = performance_model.extrapolated(model, machine, point.rate, point.allot)
        print(f"host-memory: objective {goal}; processors at {spd:.2f} of the reference; above "
              f"{point.rate} readings/s bounded by {point.bound_by}; one more adds {more} readings/s"
              + ("; EXTRAPOLATED beyond the resources the model was checked over" if extra else ""),
              file=sys.stderr)
        print("host-memory: front " + ", ".join(f"{q.sessions} sessions {q.rate}/s" for q in front), file=sys.stderr)
        assumed, unknown = unmeasured(need, profiles)
        held = sum(int(values[limit_var(n)].removesuffix("m")) for n in assumed)
        print(f"host-memory: unmeasured {len(assumed)} parts, memory limits {held} MiB; their processors are "
              f"assumed: {', '.join(assumed)}", file=sys.stderr)
        if unknown:
            print(f"host-memory: WARNING {', '.join(unknown)} not in the system model "
                  f"({SYSTEM_MODEL.relative_to(ROOT)})", file=sys.stderr)
        if a.controller_model:
            out = performance_model.controller_model(model, machine, point.allot)
            head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                                  check=True).stdout.strip()
            manifest = performance_model.controller_manifest(
                out, a.system_version, f"scripts/host-memory.py at {head}",
                datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            write_controller_model(pathlib.Path(a.controller_model), out, manifest)
            print(f"host-memory: the controller's model in {a.controller_model}, its manifest beside it",
                  file=sys.stderr)
        if a.print:
            print("\n".join(f"{k}={v}" for k, v in values.items()))
        else:
            write_block(env, values)
            print(f"host-memory: {host} MiB, {processors} processors; notebook pool "
                  f"{values['NOTEBOOK_MEMORY_SHARE_MIB']} MiB, swap {values['NOTEBOOK_SWAP_SHARE_MIB']} MiB, "
                  f"{values['NOTEBOOK_SESSION_CAPACITY']} sessions; ingest "
                  f"{values['INGEST_CAPACITY_READINGS_PER_SECOND']} readings/s; {len(values)} variables in {env}")
    except ValueError as e:
        print(f"host-memory: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
