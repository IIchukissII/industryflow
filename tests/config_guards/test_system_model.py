# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The system model (ADR-0053 dec 1, 2, 3, 6) against every other description of the platform's parts.

deploy/system-model.toml holds the parts once. Each test reads it and one other description, both ways: the
Compose services, the chart's workloads, the resource budget's services, the performance model's parts, and the
addresses, start order and topics Compose gives each service. A part added to one and not the other fails here.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib

import pytest
import yaml
from _repo import ALL_ON, CHART, ROOT, load_yaml
from industryflow_contracts import tenant_status

KINDS = {"service", "store", "broker", "one-shot", "scheduled", "image"}
RUNNING = {"service", "store", "broker"}
LISTS = ("helm", "reads", "writes", "creates", "stores", "calls", "hands_out", "after")
FIELDS = {"kind", "compose", "helm_absent", "measured", *LISTS}
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")


def _toml(rel: str) -> dict:
    return tomllib.loads((ROOT / rel).read_text())


@pytest.fixture(scope="module")
def model() -> dict:
    return _toml("deploy/system-model.toml")


@pytest.fixture(scope="module")
def parts(model) -> dict[str, dict]:
    return model["parts"]


@pytest.fixture(scope="module")
def compose() -> dict[str, dict]:
    return load_yaml("docker-compose.yml")["services"]


def _in_compose(parts: dict) -> set[str]:
    return {n for n, p in parts.items() if p.get("compose", True)}


def _environment(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) if "=" in e else (e, "") for e in env)
    return {k: str(v) for k, v in env.items()}


def _example_env() -> tuple[dict[str, str], dict[str, str]]:
    """The example environment's values, and the values its commented settings would give."""
    lines = (ROOT / ".env.example").read_text().splitlines()
    set_ = dict(line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))
    optional = dict(m.groups() for line in lines if (m := re.match(r"#\s*([A-Z][A-Z0-9_]*)=(\S+)$", line)))
    return set_, optional


EXAMPLE, EXAMPLE_COMMENTED = _example_env()


def _expand(value: str) -> str:
    """A value with each `${VAR}`, `${VAR:-x}` or `${VAR:+x}` taken as the example environment's value, and each
    alternative `x` added after it as words of its own."""
    alternatives = re.findall(r"\$\{\w+:?[-+]([^}]*)\}", value)
    alternatives += [EXAMPLE_COMMENTED[v] for v in re.findall(r"\$\{(\w+)", value) if v in EXAMPLE_COMMENTED]
    resolved = re.sub(r"\$\{(\w+)[^}]*\}", lambda m: EXAMPLE.get(m.group(1), ""), value)
    return " ".join([resolved, *alternatives])


def _addresses(service: dict, names: set[str]) -> set[str]:
    """The services a Compose service is given the address of: a URL's host, `host:port`, or a `*HOST*`
    variable whose value is a service's name."""
    found = set()
    for key, raw in _environment(service).items():
        value = _expand(raw)
        for name in names:
            n = re.escape(name)
            if (re.search(rf"(?:^|[\s/@,=]){n}:\d", value) or re.search(rf"://{n}(?![\w.-])", value)
                    or ("HOST" in key and name in value.split())):
                found.add(name)
    return found


def test_the_model_is_well_formed(model, parts):
    streams = set(model["streams"])
    problems = []
    for name, p in parts.items():
        if set(p) - FIELDS:
            problems.append(f"{name}: unknown fields {sorted(set(p) - FIELDS)}")
        if p.get("kind") not in KINDS:
            problems.append(f"{name}: kind {p.get('kind')!r} is not one of {sorted(KINDS)}")
        for field in LISTS:
            if not all(isinstance(x, str) for x in p.get(field, [])):
                problems.append(f"{name}: {field} is not a list of names")
        if "helm" not in p:
            problems.append(f"{name}: no helm list (an empty one with helm_absent when the chart has none)")
        elif bool(p["helm"]) == bool(p.get("helm_absent")):
            problems.append(f"{name}: helm_absent is given exactly when helm is empty")
        for field in ("reads", "writes", "creates"):
            problems += [f"{name}: {field} names no stream {s!r}" for s in p.get(field, []) if s not in streams]
        for field in ("calls", "hands_out", "stores", "after"):
            problems += [f"{name}: {field} names no part {q!r}" for q in p.get(field, []) if q not in parts]
            if name in p.get(field, []):
                problems.append(f"{name}: {field} names the part itself")
        problems += [f"{name}: stores names {q!r}, which is not a store" for q in p.get("stores", [])
                     if parts.get(q, {}).get("kind") != "store"]
        problems += [f"{name}: after names {q!r}, which is not a one-shot" for q in p.get("after", [])
                     if parts.get(q, {}).get("kind") != "one-shot"]
    for s, stream in model["streams"].items():
        if set(stream) - {"topic", "outside"} or set(stream["topic"]) != {"var", "default"}:
            problems.append(f"stream {s!r}: a topic (var, default) and at most an outside reader")
        if not any(s in p.get("writes", []) for p in parts.values()):
            problems.append(f"stream {s!r} has no writer")
        readers = [n for n, p in parts.items() if s in p.get("reads", [])]
        outside = stream.get("outside")
        if bool(readers) == bool(outside):
            problems.append(f"stream {s!r}: read by parts {readers} or by an outside tool {outside!r}, one of them")
        if outside and not (ROOT / outside).is_file():
            problems.append(f"stream {s!r}: its outside reader {outside} does not exist")
    assert not problems, "\n".join(problems)


def test_every_compose_service_is_a_part_and_every_part_a_service(parts, compose):
    assert set(compose) == _in_compose(parts), (
        f"in Compose, not in the model: {sorted(set(compose) - _in_compose(parts))}; "
        f"in the model as Compose services, not in Compose: {sorted(_in_compose(parts) - set(compose))}")


def test_a_part_runs_as_its_kind_says(parts, compose, chart):
    """service, store, broker: Compose restarts it; one-shot and scheduled: it runs and ends, the chart never runs a
    one-shot on a schedule and runs a chart-only scheduled part as a CronJob; image: Compose builds it and starts
    nothing in it; store: a part holds data in it; broker: a part on a stream calls it."""
    wrong = []
    for name, p in parts.items():
        kind, kinds = p["kind"], {k for w in p["helm"] for k, _ in chart.get(w, ())}
        if p.get("compose", True):
            c = compose[name]
            if (c.get("restart") == "unless-stopped") != (kind in RUNNING):
                wrong.append(f"{name}: kind {kind}, Compose restart {c.get('restart')!r}")
            if (kind == "image") != (c.get("command") == ["true"]):
                wrong.append(f"{name}: kind {kind}, Compose command {c.get('command')!r}")
        elif kind == "scheduled" and "CronJob" not in kinds:
            wrong.append(f"{name}: scheduled, no CronJob in the chart")
        if kind == "one-shot" and "CronJob" in kinds:
            wrong.append(f"{name}: a one-shot the chart runs as a CronJob")
        if kind == "scheduled" and kinds and "CronJob" not in kinds:
            wrong.append(f"{name}: scheduled, the chart runs it as {sorted(kinds)}")
        if kind == "store" and not any(name in q.get("stores", []) for q in parts.values()):
            wrong.append(f"{name}: a store no part holds data in")
        if kind == "broker" and not any(name in q.get("calls", []) for q in parts.values()
                                        if q.get("reads") or q.get("writes") or q.get("creates")):
            wrong.append(f"{name}: a broker no part on a stream calls")
    assert not wrong, "\n".join(wrong)


def _chart_workloads() -> dict[str, tuple[str, str]]:
    """Each rendered workload's name (app.kubernetes.io/name): its kind and the template it renders from."""
    out = subprocess.run([shutil.which("helm") or "helm", "template", "if", str(CHART), "--set",
                          "secrets.failOnPlaceholders=false", *ALL_ON], check=True, capture_output=True, text=True).stdout
    found = {}
    for chunk in out.split("\n---"):
        source = re.search(r"^# Source: (\S+)", chunk, re.M)
        doc = yaml.safe_load(chunk)
        if doc and doc.get("kind") in WORKLOADS:
            name = doc["metadata"]["labels"]["app.kubernetes.io/name"]
            found.setdefault(name, set()).add((doc["kind"], source.group(1) if source else ""))
    return found


@pytest.fixture(scope="module")
def chart() -> dict[str, set[tuple[str, str]]]:
    return _chart_workloads()


def test_the_charts_workloads_are_the_models(parts, chart):
    held = [w for p in parts.values() for w in p["helm"]]
    assert len(held) == len(set(held)), f"a workload held by two parts: {sorted({w for w in held if held.count(w) > 1})}"
    assert set(chart) == set(held), (
        f"in the chart, not in the model: {sorted(set(chart) - set(held))}; "
        f"in the model, not in the chart: {sorted(set(held) - set(chart))}")


def test_a_workload_belongs_to_the_part_it_renders_with(parts, chart):
    """A workload named as a part is that part's; every other workload of a part renders from the template of the
    part's own workload, or, for a part with none, all of its workloads from one template."""
    wrong = []
    for name, p in parts.items():
        wrong += [f"{w} is named as the part {w}, and the model gives it to {name}" for w in p["helm"]
                  if w in parts and w != name]
        if not p["helm"]:
            continue
        files = {w: {src for _, src in chart.get(w, ())} for w in p["helm"]}
        every = set().union(*files.values())
        home = files[name] if name in files else every if len(every) == 1 else None
        if not home:
            wrong.append(f"{name}: its workloads {p['helm']} render from several templates and none is named {name}")
            continue
        wrong += [f"{name}: {w} renders from {sorted(f)}, not from its part's {sorted(home)}"
                  for w, f in files.items() if not f <= home]
    assert not wrong, "\n".join(wrong)


def test_the_budget_holds_every_running_part(parts):
    budget = set(_toml("deploy/host-memory.toml")["services"])
    running = {n for n in _in_compose(parts) if parts[n]["kind"] in RUNNING}
    assert budget == running, (
        f"running parts with no budget: {sorted(running - budget)}; budgeted, not a running part: "
        f"{sorted(budget - running)}")


def test_measured_parts_are_the_performance_models(parts):
    performance = _toml("deploy/performance-model.toml")["parts"]
    by_service = {s: p for p, v in performance.items() for s in v.get("services", [])}
    held = {n: p["measured"] for n, p in parts.items() if "measured" in p}
    assert held == by_service, (
        f"the model says measured: {dict(sorted(held.items()))}; the performance model's parts hold: "
        f"{dict(sorted(by_service.items()))}")


def test_compose_start_order_is_the_models(parts, compose):
    """A service's depends_on is an interface (a call, a store or an address it hands out) or a one-shot it waits
    for, and every one-shot the model says a part waits for is in its depends_on."""
    wrong = []
    for name in _in_compose(parts) & set(compose):
        p, depends = parts[name], set(compose[name].get("depends_on") or {})
        known = (set(p.get("calls", [])) | set(p.get("stores", [])) | set(p.get("after", []))
                 | set(p.get("hands_out", [])))
        wrong += [f"{name} waits for {d}, which the model does not join it to" for d in sorted(depends - known)]
        wrong += [f"{name}: the model has it after {a}, Compose does not wait for it"
                  for a in sorted(set(p.get("after", [])) - depends)]
    assert not wrong, "\n".join(wrong)


def _hosts(urls) -> set[str]:
    return {re.sub(r"^\w+://", "", u).split("/")[0].split(":")[0] for u in urls}


def _config_addresses() -> dict[str, set[str]]:
    """The addresses a service's mounted configuration gives it, for the services whose addresses live there."""
    prom = load_yaml("infrastructure/prometheus/prometheus.yml")
    targets = {t for job in prom["scrape_configs"] for sc in job.get("static_configs", []) for t in sc["targets"]}
    targets |= {t for a in prom["alerting"]["alertmanagers"] for sc in a["static_configs"] for t in sc["targets"]}
    sources = load_yaml("infrastructure/grafana/provisioning/datasources.yml")["datasources"]
    return {"prometheus": _hosts(targets) - {"localhost"},
            "grafana": _hosts(s["url"] for s in sources if "url" in s)}


CONFIG_ADDRESSES = _config_addresses()


def test_every_address_compose_gives_is_an_interface(parts, compose):
    """A service given another's address, in its Compose environment (with the example environment's values, set
    or commented) or its mounted configuration, calls it, stores in it or hands it out; and a part the model says
    it calls or stores in, it is given the address of or starts after."""
    names = set(compose)
    wrong = []
    for name in _in_compose(parts) & names:
        p = parts[name]
        given = _addresses(compose[name], names - {name}) | CONFIG_ADDRESSES.get(name, set())
        joined = set(p.get("calls", [])) | set(p.get("stores", []))
        known = joined | set(p.get("hands_out", [])) | set(p.get("after", []))
        wrong += [f"{name} is given the address of {a}, which the model does not join it to"
                  for a in sorted(given - known)]
        waits = set(compose[name].get("depends_on") or {})
        wrong += [f"{name}: the model joins it to {j}, Compose neither gives its address nor waits for it"
                  for j in sorted(joined - given - waits)]
    assert not wrong, "\n".join(wrong)


def test_a_service_naming_a_stream_reads_writes_or_creates_it(model, parts, compose):
    wrong = []
    for stream, s in model["streams"].items():
        var = s["topic"].get("var")
        if not var:
            continue
        for name in _in_compose(parts) & set(compose):
            if var in _environment(compose[name]):
                p = parts[name]
                if stream not in p.get("reads", []) + p.get("writes", []) + p.get("creates", []):
                    wrong.append(f"{name} is given {var}, and the model has it neither read, write nor create "
                                 f"{stream}")
    assert not wrong, "\n".join(wrong)


def test_a_part_on_a_stream_reaches_the_broker(model, parts):
    brokers = {n for n, p in parts.items() if p["kind"] == "broker"}
    wrong = [n for n, p in parts.items()
             if p.get("reads") or p.get("writes") or p.get("creates")
             if not brokers & set(p.get("calls", []))]
    assert not wrong, f"on a stream, calling no broker: {wrong}"


def test_the_evaluation_names_every_unmeasured_running_part(parts):
    """The budget reports each running part the performance model does not measure, and only those (ADR-0053
    dec 3)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("host_memory", ROOT / "scripts" / "host-memory.py")
    host_memory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host_memory)
    need = _toml("deploy/host-memory.toml")
    assumed, unknown = host_memory.unmeasured(need, None)
    running = {n for n in _in_compose(parts) if parts[n]["kind"] in RUNNING}
    assert set(assumed) == {n for n in running if "measured" not in parts[n]}
    assert unknown == []


def test_the_topics_default_names_are_the_platforms(model):
    """A stream's default topic is the one the platform falls back to: the example environment's, else the shared
    contract's."""
    streams = model["streams"]
    assert streams["readings"]["topic"]["default"] == EXAMPLE["KAFKA_TOPIC_SENSOR_DATA"]
    assert streams["reading-dead-letters"]["topic"]["default"] == EXAMPLE["KAFKA_TOPIC_SENSOR_DATA"] + ".dlq"
    assert streams["tenant-status"]["topic"]["default"] == tenant_status.DEFAULT_TOPIC
    guard = (ROOT / "services" / "spark_jobs" / "reading_guard.py").read_text()
    assert f'DEFAULT_DLQ_TOPIC = "{streams["measurement-dead-letters"]["topic"]["default"]}"' in guard


def test_prometheus_and_grafana_call_what_their_configs_name(parts):
    """Prometheus scrapes and alerts the parts its configuration names, Grafana reads the sources its
    provisioning names: each exactly the model's calls."""
    for name, hosts in CONFIG_ADDRESSES.items():
        assert hosts == set(parts[name].get("calls", [])), name


def _code_dir(name: str, compose: dict) -> str | None:
    """The directory of a Compose service's code: its build context, or that of the service that builds its
    image."""
    def context(c):
        b = c.get("build")
        return (b.get("context") if isinstance(b, dict) else b) if b else None
    c = compose[name]
    if context(c):
        return context(c)
    image = c.get("image")
    for other in compose.values():
        if image and other.get("image") == image and context(other):
            return context(other)
    return None


def test_a_streams_variable_is_the_codes_and_a_part_on_it_names_it(model, parts, compose):
    """Each stream's variable is one the platform's code reads; a part on a stream whose code is in the
    repository names the stream's variable or its default topic there."""
    code = {p: (ROOT / d).resolve() for p in parts if parts[p].get("compose", True)
            if (d := _code_dir(p, compose)) and (ROOT / d).is_dir()}
    texts = {}

    def text(d):
        if d not in texts:
            texts[d] = "\n".join(f.read_text() for f in d.rglob("*.py") if "tests" not in f.parts)
        return texts[d]

    everywhere = "\n".join(text((ROOT / d)) for d in ("services", "libs"))
    wrong = []
    for stream, s in model["streams"].items():
        var, default = s["topic"]["var"], s["topic"]["default"]
        if not re.search(rf"""getenv\(\s*["']{var}["']|environ(?:\.get)?[\[(]\s*["']{var}["']""", everywhere):
            wrong.append(f"stream {stream}: no code reads {var}")
        for name, p in parts.items():
            if name in code and stream in p.get("reads", []) + p.get("writes", []) + p.get("creates", []):
                if var not in text(code[name]) and default not in text(code[name]):
                    wrong.append(f"{name} is on {stream}, and its code ({code[name].relative_to(ROOT)}) names "
                                 f"neither {var} nor {default}")
    assert not wrong, "\n".join(wrong)


def _query():
    import importlib.util
    spec = importlib.util.spec_from_file_location("system_model_query", ROOT / "scripts" / "system-model.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_parts_dependants_are_read_from_the_model(model):
    """ADR-0053 dec 2: what a change to a part reaches is the model's answer, both ways: each part naming it
    under a link, and each reader of a stream it writes, is a dependant, and nothing else is."""
    q = _query()
    parts = model["parts"]
    for name, p in parts.items():
        deps = q.direct(model, name)
        for other, o in parts.items():
            links = any(name in o.get(link, []) for link in q.LINKS)
            reads = any(s in o.get("reads", []) for s in p.get("writes", []))
            assert (other in deps) == ((links or reads) and other != name), (name, other)
    kafka = q.direct(model, "kafka")
    assert {"ingestion-service", "spark-streaming", "alert-service-detector"} <= set(kafka)
    reached = q.reached(model, "ingestion-service")
    assert reached["spark-streaming"][-1].startswith("<- spark-streaming (reads ")
    assert "scripts/dead-letters.sh" in reached          # the dead letters' outside reader
    with pytest.raises(KeyError):
        q.direct(model, "no-such-part")
