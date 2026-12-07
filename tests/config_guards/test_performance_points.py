# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The performance model against the measured points (ADR-0051 dec 6; deploy/performance-points.toml): the
points it was fitted on and, held out, those it was checked against. Each part's processors and the pass
verdict, predicted for the point's rate, processes, busy loops, sensors and probe."""

from __future__ import annotations

import math
import sys
import tomllib

import pytest
from _repo import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import performance_model as pm  # noqa: E402

POINTS = tomllib.loads((ROOT / "deploy" / "performance-points.toml").read_text())["point"]
# Each part's processors, root mean square over a role's points; the share of its verdicts the model gives.
PROCESSORS_RMS = {"fit": 0.06, "check": 0.12}
VERDICTS = {"fit": 0.9, "check": 0.7}
# The ingest p95 and mean, root mean square of the natural logarithm's error over a role's points the path served in
# its stages (below LATENCY_SERVED_MS; past it the backlog's time, not the law, sets the p95). A point the model does
# not serve (its edge leaves readings outside) is judged by its verdict: its latency is the backlog's and its
# connections the fleet's limit, not the laws these guards check.
P95_LOG_RMS = {"fit": 0.3, "check": 1.0}
MEAN_LOG_RMS = {"fit": 0.2, "check": 1.0}
LATENCY_SERVED_MS = 2000
# Each part's share of time waiting for a processor (capped at 1), root mean square over a role's points.
WAIT_RMS = {"fit": 0.05, "check": 0.2}
# The edge's established connections, root mean square of the natural logarithm's error over a role's points.
CONNECTIONS_LOG_RMS = {"fit": 0.4, "check": 0.6}


def served(last) -> bool:
    """Whether the model's edge takes every reading offered at a point (none left outside)."""
    return last.outside <= 1e-6 * max(last.rate, 1.0)


def rms_of(errors: list, role: str) -> float:
    assert errors, f"{role}: no point scored"
    return math.sqrt(sum(e * e for e in errors) / len(errors))


def predict(pt: dict):
    model = pm.load()
    model.setdefault("host", {})["outside"] = float(model["host"].get("outside", 0.0)) + pt["outside_extra"]
    # The points' clients: load generators multiplexing readings over pools of connections.
    model["ingest"]["fleet"] = "pooled"
    # Their sensors, and the busiest alert worker member's share of them as Kafka's hash laid them out.
    model["ingest"]["sensors"] = pt["sensors"]
    if "member_share" in pt:
        model["ingest"]["member_share"] = pt["member_share"]
    if pt["busy_loops"]:
        # Busy loops: a part that asks for one processor each, at the default weight, and serves nothing.
        model["parts"]["busy-loops"] = {"services": [], "rest": float(pt["busy_loops"]), "work": 0.0,
                                        "weight": float(pt["busy_loops"]), "memory_base_mib": 0.0, "cold_mib": 0.0}
    host = pm.Host(pt["processors"], 1.0)
    allot = pm.allotment(model, {"INGESTION_WORKERS": pt["ingestion_workers"],
                                 "ALERT_DETECTOR_WORKERS": pt["detector_workers"]}, host)
    states = pm.run(model, host, allot, pt["rate"])
    # A probe's window: the settled second half's mean.
    return pm.judge(model, states), pm.mean_state(states[len(states) // 2:])


@pytest.fixture(scope="module")
def predicted():
    # A bistable point was measured in both states of the edge's handshake loop: not scored.
    return [(pt, *predict(pt)) for pt in POINTS if not pt.get("bistable")]


def test_the_points_name_the_model_parts_and_both_roles():
    parts = set(pm.load()["parts"])
    assert {pt["role"] for pt in POINTS} == {"fit", "check"}
    for pt in POINTS:
        assert set(pt["cores"]) <= parts, pt
        assert pt["processors"] > 0 and pt["rate"] >= 0


@pytest.mark.parametrize("role", ["fit", "check"])
def test_each_parts_processors_are_predicted(predicted, role):
    errors = [last.parts[k].cores - c
              for pt, _, last in predicted if pt["role"] == role for k, c in pt["cores"].items()]
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    assert rms <= PROCESSORS_RMS[role], f"{role}: {rms:.3f} processors"


@pytest.mark.parametrize("role", ["fit", "check"])
def test_the_pass_verdicts_are_predicted(predicted, role):
    rows = [(pt, v) for pt, v, _ in predicted if pt["role"] == role]
    wrong = [(pt["sweep"], pt["block"], pt["rate"], pt["passed"], v.bound) for pt, v in rows if v.ok != pt["passed"]]
    assert 1 - len(wrong) / len(rows) >= VERDICTS[role], wrong


@pytest.mark.parametrize("role", ["fit", "check"])
def test_the_ingest_p95_is_predicted(predicted, role):
    # Points both served: measured below LATENCY_SERVED_MS, and the model's edge taking every reading (past its
    # processor the clients wait outside, without bound).
    rows = [(pt, last) for pt, _, last in predicted
            if pt["role"] == role and pt.get("p95_ms", math.inf) < LATENCY_SERVED_MS]
    errors = [math.log(max(last.p95_ms, 1.0)) - math.log(pt["p95_ms"])
              for pt, last in rows if served(last)]
    rms = rms_of(errors, role)
    assert rms <= P95_LOG_RMS[role], f"{role}: {rms:.3f} ({len(rows) - len(errors)} not served in the model)"


@pytest.mark.parametrize("role", ["fit", "check"])
def test_the_ingest_mean_is_predicted(predicted, role):
    rows = [(pt, last) for pt, _, last in predicted if pt["role"] == role and "mean_ms" in pt]
    errors = [math.log(max(last.mean_ms, 1.0)) - math.log(pt["mean_ms"])
              for pt, last in rows if served(last)]
    rms = rms_of(errors, role)
    assert rms <= MEAN_LOG_RMS[role], f"{role}: {rms:.3f} ({len(rows) - len(errors)} not served in the model)"


@pytest.mark.parametrize("role", ["fit", "check"])
def test_each_parts_processor_wait_is_predicted(predicted, role):
    errors = [min(1.0, last.parts[k].cpu_wait) - w
              for pt, _, last in predicted if pt["role"] == role for k, w in pt.get("waiting", {}).items()]
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    assert rms <= WAIT_RMS[role], f"{role}: {rms:.3f}"


@pytest.mark.parametrize("role", ["fit", "check"])
def test_the_edges_connections_are_predicted(predicted, role):
    rows = [(pt, last) for pt, _, last in predicted if pt["role"] == role and pt.get("connections")]
    errors = [math.log(max(last.connections, 1.0)) - math.log(pt["connections"])
              for pt, last in rows if served(last)]
    rms = rms_of(errors, role)
    assert rms <= CONNECTIONS_LOG_RMS[role], f"{role}: {rms:.3f} ({len(rows) - len(errors)} not served in the model)"


def test_the_checked_range_is_the_points_own():
    """The range the model was checked over is the one its points span (ADR-0054 dec 3): the rate and the
    processors taken by load beside the platform (busy loops) and the rate measured with it, and each part's
    process count, the controller may steer up to."""
    c = pm.load()["checked"]
    assert c["rate_max"] == max(p["rate"] for p in POINTS)
    assert c["busy_max"] == max(p["busy_loops"] for p in POINTS)
    assert c["busy_rate_max"] == max(p["rate"] for p in POINTS if p["busy_loops"])
    assert c["processes"] == {"INGESTION_WORKERS": max(p["ingestion_workers"] for p in POINTS),
                              "ALERT_DETECTOR_WORKERS": max(p["detector_workers"] for p in POINTS)}
    assert c["processors_min"] == min(p["processors"] for p in POINTS)
    assert c["processors_max"] == max(p["processors"] for p in POINTS)
