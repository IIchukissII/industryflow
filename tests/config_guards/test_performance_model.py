# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model's own behaviour (ADR-0051), on a model whose parameters are written here: the
states it predicts and the allotments it chooses, not the platform's measured figures (those are the
budget's guards)."""

from __future__ import annotations

import copy
import json
import pathlib
import math
import sys

import pytest
from _repo import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import performance_model as pm  # noqa: E402

MODEL = {
    "reference": {"work_per_processor": 1000.0},
    "reference_rate": 500,
    "criteria": {"p95_ms": 500, "lag_growth_per_second": 5.0},
    "latency": {"mean_base_ms": 10, "mean_process_ms": 6, "mean_wait_ms": 30, "mean_wait_exponent": 3.0,
                "p95_base_ms": 0, "p95_process_ms": 25, "p95_wait_ms": 100, "p95_wait_exponent": 3.0,
                "mean_edge_ms": 2500, "p95_edge_ms": 5000,
                "tail": 3.0, "refusal_ms": 50},
    "memory": {"headroom": 1.1, "swap_slowdown": 1.0},
    "ingest": {"part": "ingest", "edge": "edge", "reading_interval_s": 0.5},
    "checked": {"processors_min": 2, "processors_max": 4, "rate_max": 1000, "new_connections_max": 300, "busy_max": 2,
                "busy_rate_max": 650},
    "parts": {
        "edge": {"services": ["edge"], "path": "edge", "rest": 0.0, "work": 0.0002, "work_connection": 0.002,
                 "over": 0.0, "memory_per_slot_kib": 0.16,
                 "stall_scale": 2.0, "stall_exponent": 2.0,
                 "memory_base_mib": 10, "cold_mib": 0, "memory_per_connection_kib": 32, "descriptors_own": 4},
        "ingest": {"services": ["ingest"], "path": "ingest", "var": "W", "per_process": 1.0, "rest": 0.1,
                   "rest_per_process": 0.05, "work": 0.001, "over": 0.0, "stall_scale": 1.7, "stall_exponent": 2.0,
                   "memory_base_mib": 60, "cold_mib": 50, "memory_per_process_mib": 50, "measured_processes": 1,
                   "memory_per_item_kib": 200},
        "stream": {"services": ["stream"], "rest": 0.3, "work": 0.0002, "over": 1.0, "over_max": 0.5,
                   "stall_scale": 2.0, "stall_exponent": 2.0,
                   "memory_base_mib": 500, "cold_mib": 100},
        "consumer": {"services": ["consumer"], "per_process": 1.0, "rest": 0.1, "work": 0.0003, "wait_s": 0.001,
                     "over": 0.0, "stall_scale": 1.7, "stall_exponent": 2.0, "memory_base_mib": 40, "cold_mib": 20},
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
    # One member: its time at rest (0.1 s of each second) leaves 0.9 s for messages, 0.9 / (0.3 ms + 1 ms) = 692
    # messages/s, however many processors, and the lag the criteria let grow.
    m = model()
    rate, bound = pm.capacity(m, pm.Host(16), pm.allotment(m, {"W": 4}, pm.Host(16)))
    assert 650 < rate <= 692 + m["criteria"]["lag_growth_per_second"] and bound.startswith("consumer")
    states = last(m, pm.Host(16), {"W": 4}, 900)
    assert states[-1].parts["consumer"].cores < 0.5, "a waiting member does not use the processor it waits beside"


def _keyed(**changes):
    return model(parts__consumer__var="D", parts__consumer__keyed=True, criteria__member_share_quantile=0.95,
                 **changes)


def test_the_busiest_member_of_a_keyed_consumer_bounds_its_members():
    # Two members on 16 processors, the part's time at rest (0.1 s of each second) shared: evenly loaded they
    # serve (2 - 0.1) / (0.3 ms + 1 ms) = 1461 messages/s; with the busiest carrying 1.25 times an even share,
    # it falls behind at 1461 / 1.25.
    even, _ = pm.capacity(_keyed(ingest__member_share=1.0), pm.Host(16),
                          pm.allotment(_keyed(), {"W": 4, "D": 2}, pm.Host(16)))
    skewed, bound = pm.capacity(_keyed(ingest__member_share=1.25), pm.Host(16),
                                pm.allotment(_keyed(), {"W": 4, "D": 2}, pm.Host(16)))
    assert 1400 < even <= 1461 + 5
    assert skewed == pytest.approx(even / 1.25, rel=0.02) and bound.startswith("consumer")


def test_the_busiest_members_share_falls_with_the_fleets_sensors():
    m = _keyed()
    assert pm.member_share(m, 900, 1) == 1.0
    # 64 sensors over 2 and 3 members: the layout of 19 fleets in 20 (simulated over Kafka's hash: 1.25, 1.36).
    assert pm.member_share(_keyed(ingest__sensors=64), 900, 2) == pytest.approx(1.25, abs=0.02)
    assert pm.member_share(_keyed(ingest__sensors=64), 900, 3) == pytest.approx(1.36, abs=0.03)
    # The fleet's sensors from the rate: a sensor a reading every reading_interval_s.
    assert pm.member_share(m, 128, 2) == pytest.approx(pm.member_share(_keyed(ingest__sensors=64), 0, 2))
    assert pm.member_share(m, 4000, 2) < pm.member_share(m, 400, 2) < pm.member_share(m, 40, 2)
    # One sensor: one member carries every reading.
    assert pm.member_share(_keyed(ingest__sensors=1), 0, 2) == 2.0
    # A measured layout is taken as it is.
    assert pm.member_share(_keyed(ingest__member_share=1.125), 900, 2) == 1.125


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
    # The bound's admitted readings meet the criteria; with the fleet's retries offered past the rate
    # (ADR-0052 dec 1) the edge takes them all, refuses them cleanly, and the admitted readings keep the rate.
    assert pm.judge(m, pm.run(m, h, a, point.rate)).ok
    assert a["ingest"].bound >= 1 and a["edge"].weight in pm.EDGE_WEIGHTS and a["edge"].cpu_limit is None
    assert a["edge"].refusals == pm.retried(m, point.rate, a["ingest"].retry_after_s) >= point.rate
    past = pm.run(m, h, a, point.rate + a["edge"].refusals)
    tail = past[pm.SETTLE // 2:]
    assert sum(s.parts["ingest"].served for s in tail) / len(tail) >= 0.98 * point.rate
    assert all(s.refused > 0 and s.outside <= 1e-3 * s.rate for s in tail)
    # A slot for every connection kept at the rate and every active one past it; past capacity the edge
    # closes idle connections rather than refuse an active one.
    carried = pm.run(m, h, a, point.rate)
    assert max(s.connections for s in carried) <= a["edge"].connections
    assert max(s.connections for s in carried) >= point.rate * min(m["ingest"]["reading_interval_s"],
                                                                    a["edge"].keepalive_s)
    assert max(s.active_connections for s in past) <= a["edge"].connections
    assert all(s.connections_refused == 0 for s in past)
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
    # Bounded by memory, a GiB more raises the rate the states leave one session room for.
    tight = lambda procs, allot, host=h: 1 if allot["ingest"].bound <= 30 * (host.memory_mib / 8192) ** 4 else 0
    point, _ = pm.evaluate(m, h, lambda procs, allot: tight(procs, allot))
    g = pm.gradient(m, h, point, tight)
    assert g["memory_gib"] > 0


def test_the_front_holds_the_sessions_a_lower_rate_leaves():
    """A configuration whose states leave more sessions at a lower rate gives a point for each (dec 2): the
    objective ``sessions:N`` chooses from them, and the gradient is judged at the sessions it holds the point
    to; a part far below its reference rate holds no memory below 0."""
    m = model()
    h = pm.Host(2, 1.0, 8192, 4096)
    leaves = lambda procs, allot, host=h: 1 + (allot["ingest"].bound <= 20) + (allot["ingest"].bound <= 10)
    point, front = pm.evaluate(m, h, lambda procs, allot: leaves(procs, allot), "sessions:3")
    assert [p.sessions for p in front] == [1, 2, 3]
    assert [p.rate for p in front] == sorted((p.rate for p in front), reverse=True)
    assert point.sessions == 3 and pm.needed(point, "sessions:3") == 3
    at_three = pm.gradient(m, h, point, leaves, pm.needed(point, "sessions:3"))
    at_one = pm.gradient(m, h, point, leaves)
    assert at_three["processor"] < at_one["processor"]
    by_rate = pm.choose(front, f"rate:{front[1].rate}")
    assert by_rate.sessions == 2 and pm.needed(by_rate, f"rate:{front[1].rate}") == 2
    slow = model(parts__ingest__memory_per_rate_kib=1e6)
    a = pm.allotment(slow, {"W": 1}, h)
    assert all(ps.memory_mib >= 0 for s in pm.run(slow, h, a, 1) for ps in s.parts.values())


def test_faster_processors_carry_more():
    m = model(parts__consumer__wait_s=0.0)
    slow = pm.capacity(m, pm.Host(2, 1.0), pm.allotment(m, {"W": 2}, pm.Host(2)))[0]
    fast = pm.capacity(m, pm.Host(2, 2.0), pm.allotment(m, {"W": 2}, pm.Host(2)))[0]
    assert fast > slow


def test_a_configuration_is_computed_once_since_its_states_read_no_host_memory():
    """``configured`` computes a configuration once per model and processor set: the host's memory enters
    only through the sessions a configuration leaves room for. A model changed is computed again."""
    m = model()
    small, large = pm.Host(2, 1.0, 1024, 0), pm.Host(2, 1.0, 1 << 20, 1 << 20)
    for rate in (100, 900):
        assert last(m, small, {"W": 2}, rate) == last(m, large, {"W": 2}, rate)
    retry = pm.retry_intervals(m)[0]
    keepalive = pm.keepalives(m, retry)[0]
    once = pm.configured(m, small, {"W": 2}, keepalive, retry)
    assert pm.configured(m, large, {"W": 2}, keepalive, retry) == once
    heavier = model(parts__ingest__work=0.004)
    assert pm.configured(heavier, small, {"W": 2}, keepalive, retry)[1][0] < once[1][0]


def test_a_host_outside_the_checked_resources_is_an_extrapolation():
    assert pm.extrapolated(MODEL, pm.Host(8), 500)
    assert not pm.extrapolated(MODEL, pm.Host(4), 500)
    # A fleet opening a connection per reading, past the new connections the edge was checked at.
    m = model(ingest__reading_interval_s=5.0)
    assert pm.extrapolated(m, pm.Host(4), 500, _edge(m, 1.5))
    assert not pm.extrapolated(m, pm.Host(4), 500, _edge(m, 5.5))


def test_processes_past_the_checked_count_are_an_extrapolation():
    m = model(checked__processes={"W": 2})
    assert not pm.extrapolated(m, pm.Host(4), 500, pm.allotment(m, {"W": 2}, pm.Host(4)))
    assert pm.extrapolated(m, pm.Host(4), 500, pm.allotment(m, {"W": 3}, pm.Host(4)))


def test_a_weight_outside_the_checked_ones_is_an_extrapolation():
    """ADR-0051 dec 6: how the kernel shares the processors at a weight the model was not checked at is not
    measured; a part not named in [checked.weights] was checked only at its reference weight."""
    m = model()
    a = pm.allotment(m, {"W": 1}, pm.Host(4))
    assert not pm.extrapolated(m, pm.Host(4), 500, a)
    a["edge"].weight = 0.12
    assert pm.extrapolated(m, pm.Host(4), 500, a)
    assert not pm.extrapolated(model(checked__weights={"edge": [0.06, 1.0]}), pm.Host(4), 500, a)
    with pytest.raises(ValueError, match="no_such_part"):
        pm.checked_weights(model(checked__weights={"no_such_part": [1.0, 1.0]}))


def test_the_evaluation_gives_the_edge_only_a_checked_weight():
    h = pm.Host(4, 1.0, 8192, 4096)
    point, _ = pm.evaluate(model(), h, lambda procs, allot: 3 - procs["W"])
    assert point.allot["edge"].weight == 1.0 and not pm.extrapolated(model(), h, point.rate, point.allot)
    wide = model(checked__weights={"edge": [0.25, 1.0]})
    point, _ = pm.evaluate(wide, h, lambda procs, allot: 3 - procs["W"])
    assert 0.25 <= point.allot["edge"].weight <= 1.0 and point.allot["edge"].weight in pm.EDGE_WEIGHTS



def test_where_no_checked_weight_carries_the_rate_the_edge_keeps_one_never_an_unchecked_one():
    # A target past what the host carries at any weight: the edge falls back inside its checked range, never to a
    # weight no point was measured at (dec 6); with no listed weight inside the range, both its ends are tried.
    h = pm.Host(1, 1.0, 8192, 4096)
    for m, lo, hi in ((model(), 1.0, 1.0), (model(checked__weights={"edge": [0.3, 0.45]}), 0.3, 0.45)):
        a = pm.allotment(m, {"W": 1}, h)
        w = pm.edge_weight(m, h, a, 100_000, 300_000)
        assert lo <= w <= hi

def _edge(m, keepalive):
    a = pm.allotment(m, {"W": 1}, pm.Host(4))
    a["edge"].keepalive_s = keepalive
    return a


def test_a_device_that_outwaits_the_keepalive_pays_a_handshake_per_reading():
    """ADR-0052 dec 3: a device waiting longer between readings than the edge keeps its connection opens one
    per reading, and the edge takes fewer readings per processor than for one that keeps it."""
    m = model(ingest__reading_interval_s=5.0)
    kept = pm.edge_ceiling(m, pm.Host(4), _edge(m, 5.5))
    new = pm.edge_ceiling(m, pm.Host(4), _edge(m, 1.5))
    assert pm.new_connection_share(m, _edge(m, 5.5)) == 0 and pm.new_connection_share(m, _edge(m, 1.5)) == 1
    assert new < kept / 5


def test_the_connections_held_are_the_devices_or_the_readings_within_the_keepalive():
    m = model(ingest__reading_interval_s=5.0)
    assert pm.held_connections(m, _edge(m, 5.5), 100) == 100 * 5.0      # one per device
    assert pm.held_connections(m, _edge(m, 1.5), 100) == 100 * 1.5      # one per reading within it


def test_the_keepalives_outlast_a_retry_and_the_longer_one_the_fleets_interval():
    """ADR-0052 dec 1, 3: a refused device's retry finds its connection; the evaluation weighs keeping every
    device's connection against a handshake per reading."""
    m = model(ingest__reading_interval_s=5.0)
    margin = m["criteria"]["p95_ms"] / 1000
    assert pm.keepalives(m, 1) == (5.0 + margin, 1 + margin)
    assert pm.keepalives(m, 2) == (5.0 + margin, 2 + margin, 1 + margin)
    assert len(pm.keepalives(model(ingest__reading_interval_s=0.2), 1)) == 2


def test_a_retry_past_the_keepalive_pays_a_handshake():
    m = model(ingest__reading_interval_s=30.0)
    a = _edge(m, 1.5)
    a["ingest"].retry_after_s = 30
    assert pm.new_retry_share(a, m) == 1
    a["ingest"].retry_after_s = 1
    assert pm.new_retry_share(a, m) == 0


def test_short_of_memory_the_evaluation_admits_the_rate_that_fits():
    """ADR-0051 dec 2: when a configuration's states at its capacity leave no room for one session, the
    front holds the highest rate whose states do."""
    m = model()
    h = pm.Host(4, 1.0, 8192, 4096)
    full, _ = pm.evaluate(m, h, lambda procs, allot: 1)
    # Room for one session only while the ingest path holds no more in flight than at half the capacity.
    procs, keepalive, retry = full.states["processes"], full.states["keepalive"], full.states["retry_after"]
    limit = pm.sized_capacity(m, h, procs, keepalive, retry, rate=full.rate // 2)[2]["ingest"].bound
    tight, _ = pm.evaluate(m, h, lambda p, allot: 1 if allot["ingest"].bound <= limit else 0)
    assert 0 < tight.rate < full.rate and tight.allot["ingest"].bound <= limit


def test_the_edge_saturates_not_linearly():
    """ADR-0051 premise 3: the edge's wait hardly moves at low utilisation and grows without bound near its
    workers' capacity: twice the handshakes cost far more than twice the wait."""
    m = model(ingest__reading_interval_s=5.0)
    h = pm.Host(4)
    a = _edge(m, 1.5)
    low, mid, high = (pm.run(m, h, a, r)[-1].p95_ms for r in (200, 400, 600))
    assert (high - mid) > 2 * (mid - low) > 0


def test_the_edge_refuses_cleanly_what_a_fleet_sized_to_the_rate_retries():
    """ADR-0052 dec 1: a device retries after the interval a refusal names, or its own if shorter: a fleet
    sized to the rate offers at most the rate times its interval over the retry interval, at least twice it."""
    assert pm.retried(model(ingest__reading_interval_s=0.5), 100, 1) == 100
    assert pm.retried(model(ingest__reading_interval_s=30.0), 100, 1) == 3000
    # A longer retry interval spreads the retries: at the fleet's own interval, the rate itself again.
    assert pm.retried(model(ingest__reading_interval_s=30.0), 100, 30) == 100


def test_a_refusal_names_at_most_the_fleets_interval():
    """ADR-0052 dec 1: a retry never comes after the device's next reading."""
    assert pm.retry_intervals(model(ingest__reading_interval_s=0.5)) == (1,)
    assert pm.retry_intervals(model(ingest__reading_interval_s=30.0)) == (1, 2, 5, 10, 20, 30)


def test_a_worker_holds_its_share_of_the_slots_and_the_spread():
    assert pm.worker_share(400, 4) == 100 + 30
    assert pm.worker_share(1, 4) == 2


def test_no_capacity_above_the_rate_the_need_was_measured_at():
    """ADR-0050 Deferred: above the reference rate the platform's need is not measured; the evaluation
    carries no more, and names the measurement as the bound."""
    m = model()
    h = pm.Host(16, 1.0, 1 << 20, 4096)
    rate, why, _ = pm.sized_capacity(m, h, {"W": 2}, 1.5, 1)
    assert rate == m["reference_rate"] and why == pm.MEASURED


def test_a_part_runs_no_more_processes_than_its_role_s_connections_hold():
    """A part whose processes each open a database pool (the alert worker's members, ADR-0005 dec 7) is
    tried at no more processes than its role's CONNECTION LIMIT holds: the first process's pool and each
    other's, as the worker sizes them."""
    m = copy.deepcopy(MODEL)
    m["parts"]["stream"].update({"var": "D", "processes_max": 2})
    counts = {c["D"] for c in pm.candidates(m, 4)}
    assert counts == {1, 2}
    assert {c["W"] for c in pm.candidates(m, 4)} == {1, 2, 3, 4}


def test_the_alert_worker_s_pools_are_the_model_s():
    """The connections the model counts per member are the pools the worker opens (one home each: the
    worker's sizes, held here to the model's parameters)."""
    import re
    model = pm.load()
    detector = model["parts"]["alert-service-detector"]
    main = (ROOT / "services" / "alert_service" / "worker" / "main.py").read_text()
    first = int(re.search(r"^FIRST_MEMBER_CONNECTIONS = (\d+)$", main, re.M)[1])
    other = int(re.search(r"^MEMBER_CONNECTIONS = (\d+)$", main, re.M)[1])
    assert (first, other) == (int(detector["connections_first"]), int(detector["connections_per_process"]))
    limit = pm.role_limit(detector["connections_role"])
    assert first + other * (int(detector["processes_max"]) - 1) <= limit


def test_a_pooled_fleet_opens_connections_for_its_requests_and_only_idle_ones_close():
    m = model()
    m["pool"] = {"spread": 2.0, "spread_exponent": 0.5, "lifetime_s": 4.0, "max_per_rate": 1.0}
    prev = pm.State(rate=100.0, in_use=16.0)
    assert pm.pool(m, 100.0, prev) == (0.0, 0.0)                       # devices keep their own connection
    m["ingest"]["fleet"] = "pooled"
    need = 16.0 + 2.0 * 16.0 ** 0.5
    assert pm.pool(m, 100.0, prev) == pytest.approx((need, need))      # grows at once: each a handshake
    prev.pool = need
    churn = (need - 16.0) * (1 - math.exp(-0.25))                      # steady: in use stay, the peaks' reopen
    assert pm.pool(m, 100.0, prev) == pytest.approx((need, churn))
    prev.pool, prev.in_use = 10 * need, 16.0
    idle = 10 * need - 16.0
    assert pm.pool(m, 100.0, prev) == pytest.approx((10 * need - idle * (1 - math.exp(-0.25)), 0.0))  # idle close
    prev.pool, prev.in_use = 0.0, 1e6
    assert pm.pool(m, 100.0, prev)[0] == pytest.approx(100.0)          # at most max_per_rate per reading/s


def test_the_fleet_sends_no_more_than_its_connections_carry():
    m = model()
    host = pm.Host(4, 1.0)
    allot = pm.allotment(m, {}, host)
    prev = pm.step(m, host, allot, 100.0, None)
    prev.mean_ms = 2000.0                                              # each request held for 2 s
    s = pm.step(m, host, allot, 100.0, prev)
    carried = pm.fleet_connections(m, 100.0) / 2.0
    assert s.taken == pytest.approx(min(100.0, carried))
    assert s.waiting_outside == pytest.approx(100.0 - s.taken)         # the rest waits with the clients
    later = pm.step(m, host, allot, 100.0, s)
    assert later.taken + later.waiting_outside == pytest.approx(100.0 + s.waiting_outside)  # offered again


def test_the_controllers_model_carries_every_part_its_kind_its_parameters_and_its_allotment():
    m = model()
    h = pm.Host(2, 1.0, 4096, 1024)
    point, _ = pm.evaluate(m, h, lambda procs, allot: 3 - procs["W"])
    out = pm.controller_model(m, h, point.allot)
    json.dumps(out, allow_nan=False)
    assert set(out["parts"]) == set(m["parts"]) == set(out["allotment"])
    assert {k: p["kind"] for k, p in out["parts"].items()} == {
        k: {"edge": "edge", "ingest": "path"}.get(p.get("path"), "consumer") for k, p in m["parts"].items()}
    for k, p in m["parts"].items():
        numbers = {n for n, v in p.items() if isinstance(v, (int, float)) and n != "measured"}
        assert numbers <= set(out["parts"][k]), k
    assert out["flow"]["edge"] == m["ingest"]["edge"] and out["flow"]["admission"] == m["ingest"]["part"]
    assert out["allotment"]["ingest"]["bound"] == point.allot["ingest"].bound
    assert out["host"] == {"processors": 2, "speed": 1.0, "memory_mib": 4096, "swap_mib": 1024, "outside": 0.0}
    assert out["reference"]["rate"] == m["reference_rate"]


def test_the_platforms_own_model_exports_whole():
    m = pm.load()
    h = pm.Host(4, 1.0, 7765, 4095)
    allot = pm.allotment(m, {"INGESTION_WORKERS": 3, "ALERT_DETECTOR_WORKERS": 3}, h)
    out = pm.controller_model(m, h, allot)
    json.dumps(out, allow_nan=False)
    assert all(p["kind"] in ("edge", "path", "consumer") for p in out["parts"].values())
    assert all("memory_base_mib" in p for p in out["parts"].values())
    c = out["identified"]["checked"]
    keys = ("processors_min", "processors_max", "rate_max", "busy_max", "busy_rate_max")
    assert {k: c[k] for k in keys} == {k: m["checked"][k] for k in keys}
    assert c["processes"] == {k: m["checked"]["processes"][p["var"]] for k, p in m["parts"].items()
                              if p.get("var") in m["checked"]["processes"]}
    assert set(c["processes"]) <= set(out["parts"])
    assert c["weights"] == {k: list(w) for k, w in pm.checked_weights(m).items()}
    assert c["weights"]["stream-engines"] == [2 * pm.kernel_weight(256)] * 2


def test_the_controllers_model_never_leaves_out_its_checked_range():
    m = pm.load()
    h = pm.Host(4, 1.0, 7765, 4095)
    allot = pm.allotment(m, {"INGESTION_WORKERS": 3, "ALERT_DETECTOR_WORKERS": 3}, h)
    without = {k: v for k, v in m.items() if k != "checked"}
    with pytest.raises(KeyError):
        pm.controller_model(without, h, allot)
    for key in ("busy_max", "busy_rate_max"):
        short = {**m, "checked": {k: v for k, v in m["checked"].items() if k != key}}
        with pytest.raises(KeyError, match=key):
            pm.controller_model(short, h, allot)
    stray = {**m, "checked": {**m["checked"], "processes": {**m["checked"]["processes"], "NO_SUCH_WORKERS": 2}}}
    with pytest.raises(ValueError, match="NO_SUCH_WORKERS"):
        pm.controller_model(stray, h, allot)


def test_the_controllers_model_carries_a_manifest_of_where_it_came_from():
    m = pm.load()
    h = pm.Host(4, 1.0, 7765, 4095)
    out = pm.controller_model(m, h, pm.allotment(m, {"INGESTION_WORKERS": 3, "ALERT_DETECTOR_WORKERS": 3}, h))
    man = pm.controller_manifest(out, "877ff0c3", "scripts/host-memory.py at 877ff0c3", "2026-12-08T17:44:03Z")
    assert set(man) == {"system", "system_version", "produced_by", "produced_at", "checked", "errors", "parent"}
    assert man["system_version"] == "877ff0c3" and man["checked"] == out["identified"]["checked"]
    assert man["parent"] is None and man["errors"] == {}
    json.dumps(man, allow_nan=False)


def test_the_model_is_written_before_its_manifest_each_whole(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("host_memory", ROOT / "scripts" / "host-memory.py")
    hm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hm)
    order = []
    real = hm.os.replace
    monkeypatch.setattr(hm.os, "replace", lambda a, b: (order.append(pathlib.Path(b).name), real(a, b)))
    hm.write_controller_model(tmp_path / "model.json", {"m": 1}, {"system_version": "x"})
    assert order == ["model.json", "model.json.manifest"]
    assert json.loads((tmp_path / "model.json.manifest").read_text()) == {"system_version": "x"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["model.json", "model.json.manifest"]
