#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The system model's dependants of a part (ADR-0053 dec 2): what a change to it reaches, read from the model.

    python3 scripts/system-model.py dependants <part> [--all]

A part's dependants are the parts that list it under calls, stores, hands_out or after, and the readers of the
streams it writes (and the outside tools that read them). --all follows them on, each named once with the path
that reaches it: `a <- b (calls)`, b calls a.
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODEL = ROOT / "deploy" / "system-model.toml"
LINKS = ("calls", "stores", "hands_out", "after")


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dependants", help="the parts a change to a part reaches")
    d.add_argument("part")
    d.add_argument("--all", action="store_true", help="follow the dependants on")
    a = ap.parse_args(argv)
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


if __name__ == "__main__":
    sys.exit(main())
