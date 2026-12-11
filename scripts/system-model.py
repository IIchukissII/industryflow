#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The system model read for a change (ADR-0053 dec 2) and for its trace (ADR-0053 dec 5).

    python3 scripts/system-model.py dependants <part> [--all]
    python3 scripts/system-model.py trace [ADR-NNNN [dec N]]
    python3 scripts/system-model.py gaps

dependants: the parts that list the part under calls, stores, hands_out or after, and the readers of the streams
it writes (and the outside tools that read them). --all follows them on, each named once with the path that
reaches it: `a <- b (calls)`, b calls a.

trace: each decision the parts' code cites, the parts whose code cites it and the checks that cite it on them.
A part's code is what its Compose service is built from (its build context and additional contexts, or those of
the service that builds its image) and the repository files it mounts; a part with no Compose service is read
from the chart rendered with every plane on (deploy/helm/every-plane.yaml): the templates of its workloads and of
the ConfigMaps and Secrets they mount, the chart files those load, and the build of each image it runs. A check
is a test file. A check verifies
the parts whose code holds it and the parts it names in a module-level ``PARTS`` tuple, by the model's keys or by
a repository path (the parts whose code holds it), each with the parts built from the same code.

gaps: each part whose code cites a decision that no check on that part cites, with the code citing it; then the
parts whose code the trace cannot read (neither a Compose service nor a chart workload) and the citing files
outside every part.
"""

from __future__ import annotations

import argparse
import ast
import pathlib
import re
import subprocess
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODEL = ROOT / "deploy" / "system-model.toml"
COMPOSE = ROOT / "docker-compose.yml"
CHART = ROOT / "deploy" / "helm" / "industryflow"
EVERY_PLANE = ROOT / "deploy" / "helm" / "every-plane.yaml"
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")
FILES = re.compile(r"\.Files\.(?:Get|Glob)\s+\"([^\"]+)\"")
LINKS = ("calls", "stores", "hands_out", "after")
# A check: a Python or JavaScript test, or a rule unit test promtool runs (``*_test.yml``).
CHECK = re.compile(r"(^|/)(test_[^/]*\.py|[^/]*_test\.py|[^/]*\.test\.[jt]sx?|[^/]*_test\.ya?ml)$")
# A citation: ADR-NNNN, optionally followed by its decisions: "dec 2", "dec 2, 5, 7", "dec 1-6", "dec 4/9",
# "dec 6, dec 8".
CITE = re.compile(r"ADR-(\d{4})(?:\s+decs?\s+(\d+(?:\s*(?:,|/|-|–|and)\s*(?:decs?\s+)?\d+)*))?")


def direct(model: dict, part: str) -> dict[str, str]:
    """Each part (or outside tool) that depends on ``part`` directly, and how."""
    parts, streams = model["parts"], model.get("streams", {})
    if part not in parts:
        raise KeyError(part)
    out: dict[str, str] = {}
    for name, p in parts.items():
        for link in LINKS:
            if part in p.get(link, []):
                out.setdefault(name, link)
    for stream in parts[part].get("writes", []):
        for name, p in parts.items():
            if stream in p.get("reads", []):
                out.setdefault(name, f"reads {stream}")
        if "outside" in streams.get(stream, {}):
            out.setdefault(streams[stream]["outside"], f"reads {stream} (outside)")
    out.pop(part, None)
    return out


def reached(model: dict, part: str) -> dict[str, list[str]]:
    """Every part a change to ``part`` reaches through its dependants, with the path to it."""
    seen: dict[str, list[str]] = {}
    todo = [(part, [part])]
    while todo:
        name, path = todo.pop(0)
        if name not in model["parts"]:
            continue  # an outside tool depends on nothing further
        for dep, how in direct(model, name).items():
            if dep != part and dep not in seen:
                seen[dep] = path + [f"<- {dep} ({how})"]
                todo.append((dep, seen[dep]))
    return seen


def citations(text: str) -> set[tuple[str, int | None]]:
    """Each decision ``text`` cites, as (ADR-NNNN, decision number); a record cited without a decision is (ADR, None)."""
    out: set[tuple[str, int | None]] = set()
    for m in CITE.finditer(text):
        adr = f"ADR-{m.group(1)}"
        if not m.group(2):
            out.add((adr, None))
            continue
        for piece in re.split(r"\s*(?:,|/|and)\s*", re.sub(r"decs?\s+", "", m.group(2))):
            a, _, b = piece.partition("-") if "-" in piece else piece.partition("–")
            lo, hi = int(a), int(b or a)
            out.update((adr, n) for n in range(lo, max(lo, hi) + 1))
    return out


def label(cite: tuple[str, int | None]) -> str:
    return cite[0] if cite[1] is None else f"{cite[0]} dec {cite[1]}"


def part_sources(model: dict, compose: dict) -> dict[str, list[str]]:
    """Each Compose part's code as repository paths, a file or a directory: its build context and additional
    contexts, or those of the service that builds its image, and the repository files and directories it
    mounts. A part not in Compose has none."""
    def contexts(c: dict) -> list[str]:
        b = c.get("build")
        if not b:
            return []
        if isinstance(b, str):
            return [b]
        return [b["context"], *(b.get("additional_contexts") or {}).values()]

    def norm(path: str) -> str:
        p = pathlib.PurePosixPath(path.removeprefix("./")).as_posix()
        return "" if p == "." else p

    out: dict[str, list[str]] = {}
    for name, p in model["parts"].items():
        if not p.get("compose", True) or name not in compose:
            continue
        c = compose[name]
        found = contexts(c)
        if not found and c.get("image"):
            found = next((contexts(o) for o in compose.values() if o.get("image") == c["image"] and contexts(o)), [])
        for v in c.get("volumes") or []:
            src = (v.split(":")[0] if isinstance(v, str) else v.get("source", "")) or ""
            if src.startswith("."):
                found.append(src)
        out[name] = sorted({norm(f) for f in found})
    return out


def chart_sources(model: dict, compose: dict, docs: list[dict], root: pathlib.Path = ROOT,
                  project: str = "industryflow") -> dict[str, list[str]]:
    """The code of each part with no Compose service, read from the rendered chart ``docs`` (each with its template
    as ``_source``): the templates its workloads render from, which hold their commands, and the templates of the
    ConfigMaps and Secrets they mount; the chart files those templates load; and the code of the Compose service
    that builds each image it runs (a Compose service builds ``<project>-<service>`` unless it names its image).
    A part with a Compose service is read from Compose only: each part is read from one plane."""
    builders: dict[str, list[str]] = {}
    for name, c in compose.items():
        b = c.get("build")
        if b:
            ctx = [b] if isinstance(b, str) else [b["context"], *(b.get("additional_contexts") or {}).values()]
            builders[c.get("image") or f"{project}-{name}"] = ctx
    mounted = {(d["kind"], d["metadata"]["name"]): d["_source"] for d in docs if d.get("kind") in ("ConfigMap", "Secret")}

    def pod(d: dict) -> dict:
        spec = d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
        return spec["template"]["spec"]

    def loaded(template: str) -> set[str]:
        out = set()
        text = (root / template).read_text()
        for pattern in FILES.findall(text):
            for f in (root / template).parents[1].glob(pattern):
                out.add(f.resolve().relative_to(root.resolve()).as_posix())
        return out

    out: dict[str, set[str]] = {}
    for name, p in model["parts"].items():
        if p.get("compose", True) and name in compose:
            continue
        names = set(p.get("helm", []))
        for d in docs:
            if d.get("kind") not in WORKLOADS or d["metadata"].get("labels", {}).get("app.kubernetes.io/name") not in names:
                continue
            spec = pod(d)
            templates = {d["_source"]}
            for v in spec.get("volumes") or []:
                refs = [("ConfigMap", (v.get("configMap") or {}).get("name")), ("Secret", (v.get("secret") or {}).get("secretName"))]
                for s in (v.get("projected") or {}).get("sources", []):
                    refs += [("ConfigMap", (s.get("configMap") or {}).get("name")), ("Secret", (s.get("secret") or {}).get("name"))]
                templates |= {mounted[r] for r in refs if r in mounted}
            found = out.setdefault(name, set())
            for t in templates:
                found |= {t, *loaded(t)}
            for c in [*spec.get("containers", []), *spec.get("initContainers", [])]:
                image = c["image"].rsplit("/", 1)[-1].split("@")[0].split(":")[0]
                found |= set(builders.get(image, []))
    return {name: sorted(pathlib.PurePosixPath(f.removeprefix("./")).as_posix() for f in fs) for name, fs in out.items()}


def render_chart() -> list[dict]:
    """The chart rendered with every plane on, each document with its template as ``_source`` (repository path)."""
    import yaml

    out = subprocess.run(["helm", "template", "if", str(CHART), "--set", "secrets.failOnPlaceholders=false",
                          "-f", str(EVERY_PLANE)], check=True, capture_output=True, text=True).stdout
    docs = []
    for chunk in out.split("\n---"):
        source = re.search(r"^# Source: (\S+)", chunk, re.M)
        doc = yaml.safe_load(chunk)
        if doc and source:
            doc["_source"] = (CHART.parent / source.group(1)).relative_to(ROOT).as_posix()
            docs.append(doc)
    return docs


def _within(path: str, sources: list[str]) -> bool:
    return any(s == "" or path == s or path.startswith(s + "/") for s in sources)


def named_parts(text: str) -> set[str]:
    """The parts a check names: the strings of its module-level ``PARTS`` tuple, each a part of the model or a
    repository path naming the parts whose code holds it."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PARTS" for t in node.targets):
            return {e.value for e in getattr(node.value, "elts", []) if isinstance(e, ast.Constant)}
    return set()


def tracked(root: pathlib.Path = ROOT) -> list[str]:
    """The repository's tracked files, the documents (*.md) left out: they are manuals or notes, not code."""
    files = subprocess.run(["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True).stdout
    return [f for f in files.splitlines() if not f.endswith(".md")]


def read_trace(model: dict, compose: dict, files: dict[str, str], chart: dict[str, list[str]] | None = None) -> dict:
    """The trace (ADR-0053 dec 5) over ``files`` (path -> text): ``code`` {part: {citation: [files]}}, ``checks``
    {file: (parts, citations)}, ``gaps`` [(part, citation, files)], ``unread`` parts with no code, ``outside``
    citing code files in no part, ``unknown`` {check: parts it names that the model lacks}."""
    sources = part_sources(model, compose)
    for name, found in (chart or {}).items():
        sources[name] = sorted({*sources.get(name, []), *found})
    code: dict[str, dict] = {p: {} for p in sources}
    checks: dict[str, tuple[set[str], set]] = {}
    outside: list[str] = []
    unknown: dict[str, set[str]] = {}
    for path, text in sorted(files.items()):
        cites = citations(text)
        holders = {p for p, src in sources.items() if _within(path, src)}
        if CHECK.search(path):
            named = named_parts(text) if path.endswith(".py") else set()
            # A name with a "/" is a repository path: the parts whose code holds it.
            paths = {n for n in named if "/" in n}
            by_code = {p for n in paths for p, src in sources.items() if _within(n.rstrip("/"), src)}
            lacking = (named - paths - set(model["parts"])) | {n for n in paths
                                                              if not any(_within(n.rstrip("/"), s) for s in sources.values())}
            if lacking:
                unknown[path] = lacking
            named = (named & set(model["parts"])) | by_code
            same = {q for q, src in sources.items() for n in named if sources.get(n) == src}
            checks[path] = (holders | named | same, cites)
        elif cites:
            if not holders:
                outside.append(path)
            for p in holders:
                for c in cites:
                    code[p].setdefault(c, []).append(path)
    gaps = []
    for part, cited in sorted(code.items()):
        on_part = set().union(*(c for parts, c in checks.values() if part in parts)) if checks else set()
        records = {adr for adr, _ in on_part}
        for c, where in sorted(cited.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
            covered = c in on_part or (c[0], None) in on_part if c[1] is not None else c[0] in records
            if not covered:
                gaps.append((part, c, where))
    unread = sorted(p for p in model["parts"] if p not in sources)
    return {"code": code, "checks": checks, "gaps": gaps, "unread": unread, "outside": outside, "unknown": unknown}


def repo_trace() -> dict:
    import yaml  # the guards' reader; only the trace needs it

    texts = {}
    for f in tracked():
        try:
            texts[f] = (ROOT / f).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
    model, compose = tomllib.loads(MODEL.read_text()), yaml.safe_load(COMPOSE.read_text())["services"]
    return read_trace(model, compose, texts, chart_sources(model, compose, render_chart()))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dependants", help="the parts a change to a part reaches")
    d.add_argument("part")
    d.add_argument("--all", action="store_true", help="follow the dependants on")
    t = sub.add_parser("trace", help="each decision the parts' code cites, its parts and the checks on them")
    t.add_argument("decision", nargs="*", help="ADR-NNNN [dec N]: only that record or decision")
    sub.add_parser("gaps", help="the parts whose code cites a decision no check on them cites")
    a = ap.parse_args(argv)
    if a.command == "trace":
        return _print_trace(repo_trace(), citations(" ".join(a.decision)) if a.decision else set())
    if a.command == "gaps":
        return _print_gaps(repo_trace())
    model = tomllib.loads(MODEL.read_text())
    if a.part not in model["parts"]:
        print(f"system-model: no part {a.part!r} in {MODEL.relative_to(ROOT)}", file=sys.stderr)
        return 2
    if a.all:
        for dep, path in sorted(reached(model, a.part).items()):
            print(f"{dep}\t{' '.join(path)}")
    else:
        for dep, how in sorted(direct(model, a.part).items()):
            print(f"{dep}\t{how}")
    return 0


def _print_trace(tr: dict, only: set) -> int:
    by_cite: dict[tuple, dict[str, list[str]]] = {}
    for part, cited in tr["code"].items():
        for c in cited:
            if not only or c in only or (c[0], None) in only:
                checks = sorted(f for f, (parts, cs) in tr["checks"].items()
                                if part in parts and (c in cs or (c[0], None) in cs or (c[1] is None and c[0] in {x for x, _ in cs})))
                by_cite.setdefault(c, {})[part] = checks
    for c in sorted(by_cite, key=lambda c: (c[0], c[1] or 0)):
        print(label(c))
        for part, checks in sorted(by_cite[c].items()):
            print(f"  {part}\t{len(checks)} check(s)" + ("" if checks else "\tGAP"))
            for f in checks:
                print(f"    {f}")
    return 0


def _print_gaps(tr: dict) -> int:
    for part, c, where in tr["gaps"]:
        print(f"{part}\t{label(c)}\t{', '.join(where)}")
    print(f"# {len(tr['gaps'])} gap(s): a part whose code cites a decision no check on it cites (ADR-0053 dec 5)")
    if tr["unread"]:
        print(f"# parts whose code the trace does not read (no Compose service, no chart workload): {', '.join(tr['unread'])}")
    if tr["outside"]:
        print(f"# {len(tr['outside'])} citing file(s) in no part: {', '.join(tr['outside'])}")
    for f, names in sorted(tr["unknown"].items()):
        print(f"# {f} names parts the model lacks: {', '.join(sorted(names))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
