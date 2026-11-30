# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model's own behaviour (ADR-0051), on a model whose demand is written here: the shape of
the answers, not the platform's measured figures (those are the budget's guards)."""

from __future__ import annotations

import sys

from _repo import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import performance_model as pm  # noqa: E402

MODEL = {
    "reference": {"work_per_processor": 1000.0},
    "criteria": {"p95_ms": 500},
    "latency": {"base_ms": 20, "slope_ms": 10},
    "sessions": {"cpu_per_session": 0.5},
    "checked": {"processors_min": 2, "processors_max": 4, "rate_max": 1000},
    "parts": {
        "ingest": {"cpu_at_rest": 0.1, "cpu_per_reading": 0.001, "per_process": 400, "var": "W"},
        "stream": {"cpu_at_rest": 0.5, "cpu_per_reading": 0.0005},
    },
}


def test_the_rate_meets_the_pass_criteria_and_names_its_bound():
    p = pm.max_rate(MODEL, {"W": 1}, 1, 4, 1.0)
    assert p.p95_ms <= MODEL["criteria"]["p95_ms"]
    assert p.bound == "ingest" and 350 < p.rate < 400


def test_a_process_more_lifts_a_process_bound_until_the_processors_bound():
    one = pm.max_rate(MODEL, {"W": 1}, 1, 4, 1.0)
    two = pm.max_rate(MODEL, {"W": 2}, 1, 4, 1.0)
    four = pm.max_rate(MODEL, {"W": 4}, 1, 2, 1.0)
    assert two.rate > one.rate
    assert four.bound == "processors"


def test_faster_processors_carry_more_and_a_working_session_takes_processor_time():
    slow = pm.max_rate(MODEL, {"W": 4}, 1, 2, 1.0)
    fast = pm.max_rate(MODEL, {"W": 4}, 1, 2, 2.0)
    alone = pm.max_rate(MODEL, {"W": 4}, 0, 2, 1.0)
    many = pm.max_rate(MODEL, {"W": 4}, 9, 2, 1.0)
    assert fast.rate > slow.rate and alone.rate > slow.rate
    assert many.rate == slow.rate, "idle sessions hold memory, not processors"


def test_the_front_trades_rate_for_sessions_and_the_objective_picks_a_point():
    # Each process takes the room of one session: 4 sessions with one process, one fewer per process more.
    front = pm.front(MODEL, 2, 1.0, lambda procs: 5 - procs["W"])
    rates = [p.rate for p in front]
    assert [p.sessions for p in front] == sorted(p.sessions for p in front)
    assert rates == sorted(rates, reverse=True), "more sessions never carry more readings on this front"
    assert pm.choose(front, "rate").rate == max(rates)
    assert pm.choose(front, "sessions:4").sessions >= 4
    assert pm.choose(front, f"rate:{min(rates)}").sessions == max(p.sessions for p in front)


def test_an_objective_the_resources_cannot_meet_is_refused():
    front = pm.front(MODEL, 4, 1.0, lambda procs: 1)
    for goal in ("sessions:9", "rate:1000000", "fastest"):
        try:
            pm.choose(front, goal)
        except ValueError:
            continue
        raise AssertionError(goal)


def test_the_gradient_says_what_one_more_buys_where_it_binds():
    p = pm.max_rate(MODEL, {"W": 1}, 1, 4, 1.0)
    more = pm.gradient(MODEL, p, 4, 1.0)
    assert more["W"] > 0 and more["processor"] == 0, "a process bound is lifted by a process, not a processor"


def test_a_point_outside_the_checked_resources_is_an_extrapolation():
    assert not pm.max_rate(MODEL, {"W": 1}, 1, 4, 1.0).extrapolated
    assert pm.max_rate(MODEL, {"W": 8}, 1, 16, 1.0).extrapolated


def test_the_calibration_measures_work_per_processor():
    assert pm.calibrate(1, n=2000) > 0
