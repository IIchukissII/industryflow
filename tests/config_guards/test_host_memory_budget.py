# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The resource budget of a single host (ADR-0050, ADR-0018 dec 6): every long-running Compose service
holds its measured need, the notebook pool and its swap are what the platform leaves of the host, and a
notebook session has no size: the pool guarantees it its profile's measured resident need.

A service without a limit takes memory from every other when it grows, and a limit that is a fraction of
the host is wrong on every host but one: a service's memory follows the software and the load. Both sides
of the list are held: every long-running service takes its limit from the budget, and the budget names no
service Compose does not run.
"""
from __future__ import annotations

import copy
import datetime
import importlib.util
import os
import re
import subprocess
import tomllib

import pytest
import yaml
from _repo import ROOT

COMPOSE_TEXT = (ROOT / "docker-compose.yml").read_text()
COMPOSE = yaml.safe_load(COMPOSE_TEXT)["services"]
NEED = tomllib.loads((ROOT / "deploy" / "host-memory.toml").read_text())

# The parts of the system model this check verifies: every long-running service, the budget's own list.
PARTS = ("alert-service-detector", "alertmanager", "api-gateway", "cadvisor", "device-crl-refresh", "frontend",
         "grafana", "ingestion-edge", "ingestion-service", "kafka", "kafka-exporter", "loki", "minio",
         "ml-service-api", "mlflow", "node-exporter", "notebook-cold-broker", "notebook-hub", "notebook-sql-proxy",
         "notebook-sso", "notebook-tracking-gateway", "ops-agent", "postgres-exporter", "prometheus", "promtail",
         "quota-redis", "redis", "redis-exporter", "spark-aggregations", "spark-streaming", "timescaledb",
         "zookeeper")
ENV_EXAMPLE = (ROOT / ".env.example").read_text()
# A host large enough that the whole budget is written.
LARGE_HOST_MIB = 64 * 1024
LARGE_SWAP_MIB = 64 * 1024
# The reference host's processors.
CPUS = 4

_spec = importlib.util.spec_from_file_location("host_memory", ROOT / "scripts" / "host-memory.py")
host_memory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(host_memory)


def _long_running():
    return {n for n, s in COMPOSE.items()
            if s.get("restart") not in (None, "no") and s.get("command") not in (True, "true", ["true"])}


def test_every_long_running_service_takes_its_limits_from_the_budget():
    for name in sorted(_long_running()):
        for key, var in (("mem_limit", host_memory.limit_var(name)), ("memswap_limit", host_memory.swap_limit_var(name))):
            limit = str(COMPOSE[name].get(key, ""))
            assert limit == "${%s:?run scripts/host-memory.py}" % var, f"{name}: {key} {limit!r} is not its part of the budget"


def test_the_budget_names_exactly_the_long_running_services():
    assert set(NEED["services"]) == _long_running()
    assert set(PARTS) == set(NEED["services"]), "the parts this check names are the budget's services"


def test_the_reserve_is_a_dated_measurement():
    assert isinstance(NEED["reserve"]["measured"], datetime.date)
    assert int(NEED["reserve"]["host_mib"]) > 0 and int(NEED["reserve"]["one_shot_mib"]) >= 0


def test_every_need_is_a_measurement_and_no_size_is_chosen():
    """ADR-0050 dec 1: each service's and each session's need is measured, at a dated reference; nothing in
    the file is an amount the host is given (a tier, a size, a share)."""
    ref = NEED["reference"]
    assert int(ref["readings_per_second"]) > 0 and int(ref["host_mib"]) > 0
    assert isinstance(ref["measured"], datetime.date)
    for name, s in NEED["services"].items():
        assert set(s) <= {"resident_mib", "cold_mib", "probe", "probe_mib", "heap", "processes", "profile"}, name
        assert int(s["resident_mib"]) >= 0 and int(s["cold_mib"]) >= 0, name
    for name, s in NEED["sessions"].items():
        assert set(s) == {"resident_mib", "cold_mib", "measured"}, name
        assert int(s["resident_mib"]) > 0 and isinstance(s["measured"], datetime.date), name
    assert not {"tier", "tiers"} & set(NEED)


def test_a_jvms_heap_is_its_live_set_and_its_need_was_measured_with_that_heap():
    """ADR-0050 dec 8: a JVM's heap is its measured live set times the collector's headroom, never a
    fraction of its memory; and its resident and cold need hold only for the heap they were measured with
    (``measured_heap_mib``): a heap that changes without a new measurement leaves the limit of the old one."""
    jvms = {n: s["heap"] for n, s in NEED["services"].items() if s.get("heap", {}).get("kind") in host_memory.JVM_HEAPS}
    assert jvms, "no JVM heap in the measurement"
    written = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    for name, heap in jvms.items():
        assert "fraction" not in heap and int(heap["live_mib"]) > 0, name
        assert isinstance(heap["measured"], datetime.date), name
        value = written[heap["var"]]
        derived = int(re.search(r"(\d+)m$", value).group(1))
        assert derived == int(heap["measured_heap_mib"]), (
            f"{name}: the heap is {derived} MiB, its need was measured with {heap['measured_heap_mib']} MiB; "
            "measure the need again (ADR-0050 dec 8)")


def test_on_the_floor_host_every_process_count_is_one_its_need_was_measured_with():
    """ADR-0050 dec 9: a need measured with another count is measured again. On the smallest deployment
    the platform is held to, the counts the model chooses are ones measured: the count the need was
    measured with, or one more, whose part per process was measured; a larger host's counts beyond them
    are the model's extrapolation, reported (ADR-0051 dec 6)."""
    counted = {n: s["processes"] for n, s in NEED["services"].items() if "processes" in s}
    assert counted, "no process count in the measurement"
    floor = NEED["floor"]
    written = host_memory.budget(NEED, int(floor["memory_mib"]), int(floor["swap_mib"]), processors=CPUS)
    for name, p in counted.items():
        assert isinstance(p["measured"], datetime.date), name
        measured = {int(p["measured_processes"])}
        if "resident_per_process_mib" in p:
            measured.add(int(p["measured_processes"]) + 1)
        assert int(written[p["var"]]) in measured, (
            f"{name}: the floor host gets {written[p['var']]} processes, its need was measured with "
            f"{sorted(measured)}; measure the need again (ADR-0050 dec 9)")


def test_a_process_more_holds_its_measured_part():
    """The memory follows the count: each process beyond the measured count adds its measured part."""
    p = NEED["services"]["ingestion-service"]["processes"]
    more = host_memory.counted(NEED, {p["var"]: int(p["measured_processes"]) + 1})["services"]["ingestion-service"]
    base = NEED["services"]["ingestion-service"]
    assert more["resident_mib"] == float(base["resident_mib"]) + float(p["resident_per_process_mib"])
    assert more["cold_mib"] == float(base["cold_mib"]) + float(p["cold_per_process_mib"])


def test_a_larger_capacity_gives_a_busy_service_more_processes():
    """The count scales with the rate the deployment carries, and a service with no work keeps one."""
    need = copy.deepcopy(NEED)
    rate = int(need["reference"]["readings_per_second"])
    need["services"]["ingestion-service"]["processes"].update(cpu_at_reference=0.9, cpu_on_journeys=0.1)
    var = need["services"]["ingestion-service"]["processes"]["var"]
    assert host_memory.processes(need, rate)[var] == "1"
    assert host_memory.processes(need, rate * 2)[var] == "2"
    assert host_memory.processes(need, 0)[var] == "1"


def test_no_deployment_chooses_a_process_count():
    """Both sides of dec 9: every uvicorn or MLflow server takes its count from the budget, and no image,
    compose service or chart value sets one."""
    texts = {str(f.relative_to(ROOT)): f.read_text() for f in [*ROOT.glob("services/**/Dockerfile*"),
             ROOT / "docker-compose.yml", *(ROOT / "deploy" / "helm" / "industryflow").rglob("*.yaml")]}
    for path, text in texts.items():
        # The chart's measured block is the budget's own output (scripts/host-memory.py --helm).
        text = re.sub(rf"{re.escape(host_memory.CHART_BEGIN)}.*?{re.escape(host_memory.CHART_END)}", "", text, flags=re.S)
        assert not re.search(r"--workers[\s\"',-]+\d", text), f"{path} sets a worker count"
        assert not re.search(r"^\s*(ENV\s+)?[A-Z_]*WORKERS[=:]\s*\"?\d", text, re.M), f"{path} sets a worker count"
        for m in re.finditer(r"--workers", text):
            line = text[m.start():text.find("\n", m.start())] + text[text.find("\n", m.start()):][:120]
            assert re.search(r"[A-Z_]+WORKERS", line), f"{path}: a --workers not from the budget"


def test_the_need_was_held_by_the_host_it_was_measured_on():
    """A measurement is of a host that ran it: the services' resident need fits that host's memory."""
    resident = sum(int(s["resident_mib"]) for s in NEED["services"].values())
    assert resident < int(NEED["reference"]["host_mib"])


def test_compose_asks_for_exactly_the_variables_the_script_writes():
    """Both sides: a variable compose asks for and the script does not write stops every compose command; one
    the script writes and compose never passes on (the hub's pool) leaves its reader without it."""
    asked = set(re.findall(r"\$\{([A-Z0-9_]+):\?run scripts/host-memory\.py\}", COMPOSE_TEXT))
    written = set(host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS))
    assert asked == written, f"asked, not written: {sorted(asked - written)}; written, not asked: {sorted(written - asked)}"


def test_no_service_runs_without_a_limit():
    """Docker reads a limit of 0 as none, and refuses one under 6 MiB."""
    for swap in (0, None):
        for name, (mem, both) in host_memory.platform_limits(NEED, swap).items():
            assert 6 <= mem <= both, f"{name}: {mem}m memory, {both}m with swap"


def _python_probe(service: dict) -> bool:
    """Whether the service's healthcheck runs Python: compose's, else its image's HEALTHCHECK."""
    hc = service.get("healthcheck")
    if hc is not None:
        test = hc.get("test", [])
        return "python" in " ".join(test if isinstance(test, list) else [test])
    build = service.get("build")
    if not isinstance(build, dict):
        return False
    dockerfile = ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
    m = re.search(r"^HEALTHCHECK(?:[^\n]*\\\n)*[^\n]*", dockerfile.read_text(), flags=re.M)
    return bool(m and "python" in m.group(0))


def test_every_python_probe_is_in_the_budget():
    """Both sides: a Python healthcheck the budget does not count stops its container at the probe; one it
    counts that no longer exists holds memory for nothing."""
    probed = {n for n in _long_running() if _python_probe(COMPOSE[n])}
    counted = {n for n, s in NEED["services"].items() if s.get("probe") == "python"}
    assert probed == counted, f"probed, not counted: {sorted(probed - counted)}; counted, not probed: {sorted(counted - probed)}"


def test_the_hub_and_the_pool_are_given_the_pool_and_each_guarantee():
    """Both sides: every notebook value the script writes reaches the hub, and the hub reads each; the pool's
    cgroup gets its limits from the same values before the hub starts."""
    env = COMPOSE["notebook-hub"]["environment"]
    hub = (ROOT / "services" / "notebook_hub" / "jupyterhub_config.py").read_text()
    written = [k for k in host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
               if k.startswith("NOTEBOOK_") and not k.endswith(("_MEM_LIMIT", "_MEMSWAP_LIMIT"))]
    assert len(written) == 4 + len(NEED["sessions"])
    for name in written:
        assert env.get(name) == "${%s:?run scripts/host-memory.py}" % name, name
    assert '_mib_env("NOTEBOOK_MEMORY_SHARE_MIB")' in hub and '_mib_env("NOTEBOOK_SWAP_SHARE_MIB")' in hub
    assert 'f"NOTEBOOK_{p.upper()}_GUARANTEE_MIB"' in hub and '"NOTEBOOK_CGROUP_PARENT"' in hub
    # The pool's limits are applied before every start of the hub, a reboot's included (pool.py), from the
    # same pinned image the platform's other one-shots run.
    assert COMPOSE["notebook-hub"]["entrypoint"][-1].startswith("python /opt/hub/pool.py && exec jupyterhub ")
    assert env["NOTEBOOK_POOL_IMAGE"] == COMPOSE["db-cert-init"]["image"]


def test_every_notebook_profile_has_a_measured_session():
    """ADR-0050 dec 5: a session's need is measured per profile; the hub's profiles and the budget's
    sessions are the same set."""
    hub = (ROOT / "services" / "notebook_hub" / "jupyterhub_config.py").read_text()
    resources = re.search(r"PROFILE_RESOURCES = \{(.*?)\n\}", hub, flags=re.S).group(1)
    profiles = {m.lower() for m in re.findall(r"ident\.PROFILE_([A-Z]+):", resources)}
    assert profiles == set(NEED["sessions"])


def test_a_larger_host_gives_the_pool_what_it_adds():
    """ADR-0050 dec 4: the platform's limits follow its measured need, not the host; a larger host gives the
    pool every MiB it adds, and the guarantees stay the measured ones."""
    small = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    large = host_memory.budget(NEED, 2 * LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    fixed = [k for k in small if k.endswith(("_MEM_LIMIT", "_GUARANTEE_MIB"))]
    assert {k: small[k] for k in fixed} == {k: large[k] for k in fixed}, "limits grew with the host"
    added = int(large["NOTEBOOK_MEMORY_SHARE_MIB"]) - int(small["NOTEBOOK_MEMORY_SHARE_MIB"])
    assert added == LARGE_HOST_MIB


def test_a_host_without_room_for_one_session_is_refused_naming_what_it_lacks():
    """ADR-0050 dec 4: the platform, the reserve and one authoring session's guarantee, or nothing starts. The
    platform's memory is its states' at the allotment (ADR-0051 dec 7), and a host short of it admits a lower
    rate (dec 2): it is refused only when no rate leaves one session room, naming what it lacks there; that
    much more memory holds exactly one session."""
    floor = NEED["floor"]
    swap = int(floor["swap_mib"])
    least = host_memory.guarantees(NEED)["authoring"]
    short = int(floor["memory_mib"]) - 200
    with pytest.raises(ValueError, match=r"it lacks \d+ MiB of memory") as refused:
        host_memory.budget(NEED, short, swap, processors=CPUS)
    lacks = int(re.search(r"it lacks (\d+) MiB", str(refused.value)).group(1))
    with pytest.raises(ValueError, match="it lacks 1 MiB of memory"):
        host_memory.budget(NEED, short + lacks - 1, swap, processors=CPUS)
    out = host_memory.budget(NEED, short + lacks, swap, processors=CPUS)
    assert int(out["NOTEBOOK_MEMORY_SHARE_MIB"]) >= least


def test_the_smallest_deployment_holds_the_platform_and_one_session():
    """ADR-0050 dec 6: the floor, one host of 8 GB as the reference host reports it and its swap, carries the
    platform's measured need, the reserve and one authoring session's guarantee; a measurement that no longer
    fits it fails here, at the change that records it, not on the smallest host after it."""
    floor = NEED["floor"]
    assert int(floor["memory_mib"]) <= 8 * 1024, "the floor is larger than 8 GB"
    try:
        out = host_memory.budget(NEED, int(floor["memory_mib"]), int(floor["swap_mib"]), processors=CPUS)
    except ValueError as e:
        pytest.fail(f"the floor of {floor['memory_mib']} MiB no longer holds the platform: {e}")
    assert int(out["NOTEBOOK_MEMORY_SHARE_MIB"]) >= host_memory.guarantees(NEED)["authoring"]


def test_without_swap_the_cold_pages_sit_in_memory():
    """A host without swap holds the whole need in memory; with half the swap, half the cold part."""
    full = host_memory.platform_limits(NEED, LARGE_SWAP_MIB)
    none = host_memory.platform_limits(NEED, 0)
    for name in full:
        assert none[name][0] == none[name][1] >= full[name][1] - 1, name
        assert none[name][1] == full[name][1], name
    cold = sum(b - m for m, b in full.values())
    half = host_memory.platform_limits(NEED, cold // 2)
    assert abs(sum(b - m for m, b in half.values()) - cold // 2) < len(full) + 1


def test_a_sessions_guarantee_is_its_measured_resident_need():
    """ADR-0050 dec 5: the resident part times the headroom, at least the margin over it; no size."""
    headroom, margin = float(NEED["headroom"]), int(NEED["margin_mib"])
    out = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    for name, s in NEED["sessions"].items():
        res = int(s["resident_mib"])
        assert out[host_memory.session_var(name)] == str(int(max(res * headroom, res + margin))), name


def test_the_pools_swap_is_what_the_platforms_cold_parts_leave():
    model = host_memory.performance_model.load()
    out = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, model=model)
    point, _ = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    counts = {p["var"]: int(out[p["var"]]) for s in NEED["services"].values() if (p := s.get("processes"))}
    need = host_memory.counted(host_memory.state_need(NEED, model, point.allot), counts)
    held = sum(b - m for m, b in host_memory.platform_limits(need, LARGE_SWAP_MIB).values())
    assert int(out["NOTEBOOK_SWAP_SHARE_MIB"]) == LARGE_SWAP_MIB - held
    assert host_memory.budget(NEED, LARGE_HOST_MIB, 0, processors=CPUS)["NOTEBOOK_SWAP_SHARE_MIB"] == "0"


def test_a_process_run_services_state_counts_its_processes_once():
    """The memory state at an allotment already holds its processes (ADR-0050 dec 9, ADR-0051 dec 7): the
    need the pool sees for that count is the state, not the state with the processes added again."""
    model = host_memory.performance_model.load()
    point, _ = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    allot = copy.deepcopy(point.allot)
    p = NEED["services"]["ingestion-service"]["processes"]
    allot["ingestion-service"].processes = int(p["measured_processes"]) + 2
    allot["ingestion-service"].memory_state_mib = 300.0
    need = host_memory.counted(host_memory.state_need(NEED, model, allot), {p["var"]: allot["ingestion-service"].processes})
    assert need["services"]["ingestion-service"]["resident_mib"] == pytest.approx(300.0)


def test_a_part_of_several_services_shares_its_states_growth_over_them():
    """What a part's memory state adds to its services' measured need is shared over them by that need (ADR-0051
    dec 7): the budget holds the whole growth once."""
    model = host_memory.performance_model.load()
    point, _ = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    k, p = next((k, p) for k, p in model["parts"].items() if len(p["services"]) > 1)
    allot = copy.deepcopy(point.allot)
    before = sum(float(NEED["services"][n]["resident_mib"]) for n in p["services"])
    allot[k].memory_state_mib = before + 100.0
    need = host_memory.state_need(NEED, model, allot)
    after = {n: need["services"][n]["resident_mib"] for n in p["services"]}
    assert sum(after.values()) == pytest.approx(before + 100.0)
    for n in p["services"]:
        r = float(NEED["services"][n]["resident_mib"])
        assert after[n] == pytest.approx(r + 100.0 * r / before)


def test_a_state_without_a_count_per_service_is_refused():
    """A part of several services holds no count per service, and a count past the measured one has nothing to
    take without a part per process: both refused, naming the cause, never counted twice or guessed."""
    model = host_memory.performance_model.load()
    point, _ = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    k, p = next((k, p) for k, p in model["parts"].items() if len(p["services"]) > 1)
    need = copy.deepcopy(NEED)
    need["services"][p["services"][0]]["processes"] = {"var": "X", "measured_processes": 1,
                                                       "resident_per_process_mib": 10.0}
    with pytest.raises(ValueError, match="no count per service"):
        host_memory.state_need(need, model, point.allot)
    k, p = next((k, p) for k, p in model["parts"].items()
                if len(p["services"]) == 1 and NEED["services"].get(p["services"][0], {}).get("processes"))
    need = copy.deepcopy(NEED)
    procs = need["services"][p["services"][0]]["processes"]
    del procs["resident_per_process_mib"]
    allot = copy.deepcopy(point.allot)
    allot[k].processes = int(procs["measured_processes"]) + 1
    with pytest.raises(ValueError, match="no part per process"):
        host_memory.state_need(need, model, allot)


def test_the_pools_cgroup_follows_dockers_driver():
    """Under systemd a slice, which systemd nests by its name; under cgroupfs a path of its own."""
    assert host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, "systemd", processors=CPUS)["NOTEBOOK_CGROUP_PARENT"].endswith(".slice")
    assert host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, "cgroupfs", processors=CPUS)["NOTEBOOK_CGROUP_PARENT"].startswith("/")


def test_the_ingest_capacity_is_the_models_rate_at_the_chosen_point():
    """ADR-0050 dec 4, ADR-0051 dec 3: the capacity is the rate the model finds for the objective, never
    above the rate the need was measured at (ADR-0050 Deferred); more or faster processors carry more up to
    it, and a notebook-heavy objective carries no more than the rate one."""
    model = host_memory.performance_model.load()
    rate = lambda **kw: int(host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, **kw)  # noqa: E731
                            ["INGEST_CAPACITY_READINGS_PER_SECOND"])
    measured = int(NEED["reference"]["readings_per_second"])
    assert rate(processors=2) < rate(processors=CPUS) <= rate(processors=CPUS * 2) == measured
    assert rate(processors=2) < rate(processors=2, speed=2.0)
    assert rate(processors=CPUS, objective="sessions:20") <= rate(processors=CPUS)
    point, front = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    host = host_memory.performance_model.Host(CPUS, 1.0, LARGE_HOST_MIB, LARGE_SWAP_MIB)
    assert point.rate == rate(processors=CPUS)
    assert host_memory.performance_model.judge(model, host_memory.performance_model.run(model, host, point.allot, point.rate)).ok
    assert [q.sessions for q in front] == sorted(q.sessions for q in front)


def test_an_objective_comes_from_the_environment_before_the_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PERFORMANCE_OBJECTIVE=sessions:2\n")
    monkeypatch.delenv("PERFORMANCE_OBJECTIVE", raising=False)
    assert host_memory.objective(env) == "sessions:2"
    monkeypatch.setenv("PERFORMANCE_OBJECTIVE", "rate:300")
    assert host_memory.objective(env) == "rate:300"
    monkeypatch.delenv("PERFORMANCE_OBJECTIVE")
    assert host_memory.objective(tmp_path / "none") == "rate"


def test_every_measured_part_of_the_model_is_dated_and_names_a_process_count_the_budget_writes():
    model = host_memory.performance_model.load()
    written = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    for name, part in model["parts"].items():
        assert isinstance(part["measured"], datetime.date), name
        if part.get("var"):
            assert part["var"] in written, f"{name}: {part['var']} is not a variable the budget writes"


def test_the_ingest_bound_and_the_edge_come_from_the_evaluated_allotment():
    """ADR-0051 dec 3, 7, ADR-0052 dec 2, 3: the budget writes the bound, the edge's connections, its
    upstream pool and its descriptors from the allotment the model chose, never from a rule of one resource;
    each ingestion process holds its share, each edge worker (one per processor) its share."""
    model = host_memory.performance_model.load()
    point, _ = host_memory.evaluate(NEED, model, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0)
    out = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, speed=1.0, model=model)
    a = point.allot
    ingest, edge = model["ingest"]["part"], model["ingest"]["edge"]
    assert out["INGESTION_IN_FLIGHT_PER_PROCESS"] == str(-(-a[ingest].bound // a[ingest].processes))
    # Each worker its share of the edge's slots, to the clients and to the service; the edge's memory holds
    # every worker's slots.
    assert a[edge].connections % CPUS == 0 and a[edge].upstream % CPUS == 0
    slots = (a[edge].connections + a[edge].upstream) // CPUS
    assert out["INGESTION_EDGE_UPSTREAM_KEEPALIVE"] == str(a[edge].upstream // CPUS)
    assert out["INGESTION_EDGE_WORKER_CONNECTIONS"] == str(slots)
    assert int(out["INGESTION_EDGE_OPEN_FILES"]) == slots + int(model["parts"][edge]["descriptors_own"])
    assert int(model["parts"][edge]["descriptors_own"]) > 0
    assert out["INGESTION_EDGE_KEEPALIVE"] == f"{round(a[edge].keepalive_s * 1000)}ms"
    assert a[edge].keepalive_s in host_memory.performance_model.keepalives(model, a[ingest].retry_after_s)
    assert out["INGESTION_RETRY_AFTER_SECONDS"] == str(a[ingest].retry_after_s)
    assert a[ingest].retry_after_s in host_memory.performance_model.retry_intervals(model)
    assert out["INGEST_CAPACITY_READINGS_PER_SECOND"] == str(point.rate)
    # The edge's processor is a weight, never a limit.
    pm = host_memory.performance_model
    assert out["INGESTION_EDGE_CPU_SHARES"] == str(pm.shares_for(a[edge].weight))
    assert pm.kernel_weight(int(out["INGESTION_EDGE_CPU_SHARES"])) == a[edge].weight
    assert "INGESTION_EDGE_CPUS" not in out
    # Spark's share is its weight in the allotment over its two services: the model's per-service share.
    engines = model["parts"]["stream-engines"]
    assert pm.kernel_weight(int(out["SPARK_CPU_SHARES"])) == pm.kernel_weight(engines["cpu_shares"])
    assert a["stream-engines"].weight == 2 * pm.kernel_weight(engines["cpu_shares"])


def test_a_weight_is_the_kernels_for_the_share():
    """A part's weight is the cgroup v2 cpu.weight the container runtime writes for its share, over a default
    container's 100, as read on the reference host (runc 1.3): not shares / 1024. The share written for a weight
    is one the kernel weighs as that weight."""
    pm = host_memory.performance_model
    measured = {64: 12, 128: 21, 256: 35, 1024: 100}
    assert {s: round(pm.kernel_weight(s) * 100) for s in measured} == measured
    for weight in (0.06, 0.12, 0.25, 0.35, 0.5, 1.0, 2.0, 8.0):
        assert pm.kernel_weight(pm.shares_for(weight)) == weight
    assert pm.shares_for(1.0) == 1024
    assert host_memory.processor_shares({"parts": {"p": {"services": ["a"], "shares_var": "P"}}},
                                        {"p": type("A", (), {"weight": 0.12})()}) == {"P": "64"}


def test_a_share_never_rounds_to_the_default():
    """Docker reads cpu_shares 0 as unset, the default 1024: the lightest weight still writes at least 2."""
    model = {"parts": {"p": {"services": ["a", "b"], "shares_var": "P_SHARES"}}}
    light = type("A", (), {"weight": 0.0001})()
    assert host_memory.processor_shares(model, {"p": light}) == {"P_SHARES": "2"}


def test_the_chart_gives_a_pod_the_reference_deployments_allotment():
    """ADR-0052 dec 5: one evaluation for both deployments."""
    chart = host_memory.chart_resources(NEED)["admission"]
    values = yaml.safe_load((ROOT / "deploy" / "helm" / "industryflow" / "values.yaml").read_text())
    assert values["measuredResources"]["admission"] == chart
    assert values["apps"]["ingestion-service"]["admissionEnv"] == ["INGESTION_IN_FLIGHT_PER_PROCESS",
                                                                  "INGESTION_RETRY_AFTER_SECONDS"]


def test_the_session_capacity_is_the_pool_over_one_authoring_guarantee():
    """ADR-0050 dec 4, 5: the sessions the pool holds at once; a larger host holds more."""
    least = host_memory.guarantees(NEED)["authoring"]
    small = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    large = host_memory.budget(NEED, 2 * LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    for out in (small, large):
        assert out["NOTEBOOK_SESSION_CAPACITY"] == str(int(out["NOTEBOOK_MEMORY_SHARE_MIB"]) // least)
    assert int(large["NOTEBOOK_SESSION_CAPACITY"]) > int(small["NOTEBOOK_SESSION_CAPACITY"]) >= 1


def test_the_services_that_hold_a_tenant_to_a_share_get_its_capacity():
    """Both sides: every service that reads a derived cap's default reads the capacity it is a share of, or
    a share would be refused at its start (ADR-0049 dec 14)."""
    from industryflow_contracts import quotas

    for name, service in COMPOSE.items():
        env = service.get("environment") or {}
        for cap, capacity in quotas.DERIVED.items():
            if quotas.ENV[cap] in env:
                assert env.get(capacity) == "${%s:?run scripts/host-memory.py}" % capacity, (name, capacity)


def test_the_environment_template_sets_no_budget_variable():
    written = set(host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS))
    set_there = {line.split("=", 1)[0] for line in ENV_EXAMPLE.splitlines() if re.match(r"^[A-Z0-9_]+=", line)}
    assert not written & set_there, f".env.example sets budget variables: {sorted(written & set_there)}"


def test_each_measured_service_names_the_profile_compose_runs_it_under():
    """A service's profile decides whether it holds the host's memory: the budget's and compose's agree."""
    for name, s in NEED["services"].items():
        assert COMPOSE[name].get("profiles", []) == ([s["profile"]] if "profile" in s else []), name


def test_a_part_the_deployment_does_not_run_gives_the_pool_its_memory():
    """Only what runs holds the host: a profile left out of COMPOSE_PROFILES leaves its services' memory to
    the notebook pool, and its variables are still written, since Compose reads every service's."""
    every = {s["profile"] for s in NEED["services"].values() if "profile" in s}
    assert every == {"notebooks", "ops-agent"}
    full = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, profiles=every)
    assert full == host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS)
    core = host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, profiles={"notebooks"})
    agent = host_memory.limit_var("ops-agent")
    assert core.keys() == full.keys() and core[agent] == full[agent]
    gained = int(core["NOTEBOOK_MEMORY_SHARE_MIB"]) - int(full["NOTEBOOK_MEMORY_SHARE_MIB"])
    assert gained == int(full[agent].rstrip("m"))


def test_a_job_profile_is_refused_as_a_running_part():
    """`up` starts every service of a listed profile: a job's would run with every deploy."""
    with pytest.raises(ValueError, match="backup"):
        host_memory.budget(NEED, LARGE_HOST_MIB, LARGE_SWAP_MIB, processors=CPUS, profiles={"notebooks", "backup"})


def test_compose_profiles_come_from_the_environment_before_the_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('X=1\nCOMPOSE_PROFILES="notebooks, ops-agent"\n')
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    assert host_memory.compose_profiles(env) == {"notebooks", "ops-agent"}
    monkeypatch.setenv("COMPOSE_PROFILES", "")
    assert host_memory.compose_profiles(env) == set()
    assert host_memory.compose_profiles(tmp_path / "missing") == set()


def _deploy_profiles(value: str) -> subprocess.CompletedProcess:
    """box-deploy's own block that resolves the running parts, run with COMPOSE_PROFILES set."""
    deploy = (ROOT / "scripts" / "box-deploy.sh").read_text()
    block = deploy[deploy.index('echo "== running parts"'):deploy.index('echo "== memory budget"')]
    script = "set -euo pipefail\n" + block + 'printf "%s\\n" "${UP_PROFILES[*]:-}" "${PROFILES[*]}"\n'
    env = {**os.environ, "COMPOSE_PROFILES": value}
    return subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True)


def test_the_deployment_names_its_running_parts_and_the_deploy_runs_them():
    """The template runs nothing optional; box-deploy brings up what COMPOSE_PROFILES names, builds every
    job's image whatever runs, and stops on a profile no long-running service has."""
    assert re.search(r"^COMPOSE_PROFILES=$", ENV_EXAMPLE, re.M)
    jobs = "--profile tenant-delete --profile backup --profile cold-export --profile tenant-usage"
    both = _deploy_profiles("notebooks, ops-agent")
    assert both.returncode == 0, both.stderr
    assert both.stdout.splitlines()[-2:] == ["--profile notebooks --profile ops-agent",
                                             f"{jobs} --profile notebooks --profile ops-agent"]
    none = _deploy_profiles("")
    assert none.returncode == 0, none.stderr
    assert none.stdout.splitlines()[-2:] == ["", jobs]
    job = _deploy_profiles("notebooks,backup")
    assert job.returncode != 0 and "backup" in job.stderr




def test_the_fleets_interval_is_the_operators_input(tmp_path, monkeypatch):
    """ADR-0052 dec 3: the time between a device's readings is the deployment's fleet, given beside its
    objective; unset, the reference fleet's; anything but a positive number refuses."""
    model = host_memory.performance_model.load()
    env = tmp_path / ".env"
    monkeypatch.delenv("FLEET_READING_INTERVAL_SECONDS", raising=False)
    env.write_text("")
    assert host_memory.fleet(model, env) is model
    env.write_text("FLEET_READING_INTERVAL_SECONDS=30\n")
    assert host_memory.fleet(model, env)["ingest"]["reading_interval_s"] == 30.0
    monkeypatch.setenv("FLEET_READING_INTERVAL_SECONDS", "0")
    with pytest.raises(ValueError, match="more than 0"):
        host_memory.fleet(model, env)
