# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model's own behaviour (ADR-0051), on a model whose parameters are written here: the
states it predicts and the allotments it chooses, not the platform's measured figures (those are the
budget's guards)."""

from __future__ import annotations

import copy
import sys

import pytest
from _repo import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import performance_model as pm  # noqa: E402

MODEL = {
    "reference": {"work_per_processor": 1000.0},
    "reference_rate": 500,
    "criteria": {"p95_ms": 500, "lag_growth_per_second": 5.0},
    "contention": {"burst": 0.5},
    "latency": {"mean_base_ms": 10, "mean_process_ms": 6, "mean_ack_ms": 15, "p95_base_ms": 0,
                "p95_process_ms": 25, "p95_ack_ms": 50, "tail": 3.0, "refusal_ms": 50},
    "memory": {"headroom": 1.1, "swap_slowdown": 1.0},
    "ingest": {"part": "ingest", "edge": "edge", "stream": "stream", "idle_connections": 0},
    "checked": {"processors_min": 2, "processors_max": 4, "rate_max": 1000},
    "parts": {
        "edge": {"services": ["edge"], "path": "edge", "rest": 0.0, "work": 0.0002, "over": 0.0,
                 "stall_base": 0.5, "stall_scale": 2.0,
                 "memory_base_mib": 10, "cold_mib": 0, "memory_per_connection_kib": 32, "descriptors_own": 4},
        "ingest": {"services": ["ingest"], "path": "ingest", "var": "W", "per_process": 1.0, "rest": 0.1,
                   "rest_per_process": 0.05, "work": 0.001, "over": 0.0, "stall_base": 0.2, "stall_scale": 1.7,
                   "memory_base_mib": 60, "cold_mib": 50, "memory_per_process_mib": 50, "measured_processes": 1,
                   "memory_per_item_kib": 200},
        "stream": {"services": ["stream"], "rest": 0.3, "work": 0.0002, "over": 1.0, "over_max": 0.5,
                   "ack_s": 0.0005, "stall_base": 0.5, "stall_scale": 2.0,
                   "memory_base_mib": 500, "cold_mib": 100},
        "consumer": {"services": ["consumer"], "per_process": 1.0, "rest": 0.1, "work": 0.0003, "wait_s": 0.001,
                     "over": 0.0, "stall_base": 0.1, "stall_scale": 1.7, "memory_base_mib": 40, "cold_mib": 20},
    },
}


def model(**changes):
    m = copy.deepcopy(MODEL)
    for path, value in changes.items():
        *keys, last = path.split("__")
        d = m
        for k in keys:
            d = d[k]
        d[last] = value
    return m


def last(m, host, procs, rate, **allot):
    a = pm.allotment(m, procs, host)
    for k, v in allot.items():
        part, field = k.split("__")
        setattr(a[part], field, v)
    return pm.run(m, host, a, rate)


def test_the_processors_are_shared_and_an_elastic_part_takes_only_what_is_left():
    roomy = last(model(), pm.Host(4), {"W": 1}, 300)[-1]
    tight = last(model(), pm.Host(1), {"W": 1}, 300)[-1]
    # The elastic share costs no reading: the stream keeps up on one processor with less of it.
    assert tight.parts["stream"].cores < roomy.parts["stream"].cores
    assert tight.parts["stream"].queue == pytest.approx(0.0, abs=1.0)
    assert roomy.free_cores >= 0


def test_a_part_short_of_processor_waits_and_falls_behind():
    states = last(model(), pm.Host(1), {"W": 1}, 900)
    v = pm.judge(model(), states)
    assert not v.ok
    assert any(ps.cpu_wait > 0 for ps in states[-1].parts.values())


def test_a_member_waiting_on_a_store_bounds_its_rate_whatever_the_processors():
    # One member: 1 / (0.3 ms + 1 ms) = 769 messages/s, however many processors, and the lag the criteria
    # let grow.
    m = model()
    rate, bound = pm.capacity(m, pm.Host(16), pm.allotment(m, {"W": 4}, pm.Host(16)))
    assert 700 < rate <= 769 + m["criteria"]["lag_growth_per_second"] and bound.startswith("consumer")
    states = last(m, pm.Host(16), {"W": 4}, 900)
    assert states[-1].parts["consumer"].cores < 0.5, "a waiting member does not use the processor it waits beside"


def test_the_bound_refuses_past_it_and_keeps_the_admitted_latency():
    m = model()
    h = pm.Host(4)
    free = last(m, h, {"W": 1}, 2000)[-1]
    held = last(m, h, {"W": 1}, 2000, ingest__bound=50)[-1]
    assert held.refused > 0 and held.in_flight <= 50 + 1e-6
    assert held.p95_ms < free.p95_ms


def test_memory_below_the_need_swaps_slows_and_past_the_swap_is_killed():
    m = model()
    h = pm.Host(4)
    loose = last(m, h, {"W": 1}, 400)[-1].parts["ingest"]
    tight = last(m, h, {"W": 1}, 400, ingest__memory_mib=30, ingest__swap_mib=100)[-1].parts["ingest"]
    killed = last(m, h, {"W": 1}, 400, ingest__memory_mib=30, ingest__swap_mib=5)
    assert tight.swap_mib > 0 and tight.memory_wait > 0 and loose.memory_wait == 0
    assert not pm.judge(m, killed).ok and pm.judge(m, killed).bound == "ingest: memory"


def test_a_process_more_holds_its_memory():
    m = model()
    one = last(m, pm.Host(4), {"W": 1}, 100)[-1].parts["ingest"].memory_mib
    three = last(m, pm.Host(4), {"W": 3}, 100)[-1].parts["ingest"].memory_mib
    assert three - one == pytest.approx(2 * 50, abs=1)


def test_the_evaluation_sizes_the_bound_the_edge_and_the_memory_from_the_states():
    m = model()
    h = pm.Host(4, 1.0, 8192, 4096)
    point, front = pm.evaluate(m, h, lambda procs, allot: 3 - procs["W"])
    a = point.allot
    # The bound's admitted readings meet the criteria; the edge has the least processor that keeps the
    # rate; its connections and memory are its states past capacity, within its limit.
    assert pm.judge(m, pm.run(m, h, a, point.rate)).ok
    assert a["ingest"].bound >= 1 and 0 < a["edge"].cpu_limit < h.processors
    past = pm.run(m, h, a, 2 * pm.edge_ceiling(m, h, a["edge"].cpu_limit))
    assert max(s.connections for s in past) <= a["edge"].connections
    assert all(not ps.killed for s in past for ps in s.parts.values())
    assert a["edge"].memory_mib >= a["edge"].memory_state_mib
    assert [p.sessions for p in front] == sorted(p.sessions for p in front)


def test_the_objective_picks_a_point_and_the_gradient_names_what_helps():
    m = model()
    h = pm.Host(2, 1.0, 8192, 4096)
    point, front = pm.evaluate(m, h, lambda procs, allot: 4 - procs["W"])
    assert pm.choose(front, "rate").rate == max(p.rate for p in front)
    g = pm.gradient(m, h, point)
    assert set(g) == {"processor", "W"}


def test_faster_processors_carry_more():
    m = model(parts__consumer__wait_s=0.0)
    slow = pm.capacity(m, pm.Host(2, 1.0), pm.allotment(m, {"W": 2}, pm.Host(2)))[0]
    fast = pm.capacity(m, pm.Host(2, 2.0), pm.allotment(m, {"W": 2}, pm.Host(2)))[0]
    assert fast > slow


def test_a_host_outside_the_checked_resources_is_an_extrapolation():
    assert pm.extrapolated(MODEL, pm.Host(8), 500)
    assert not pm.extrapolated(MODEL, pm.Host(4), 500)
