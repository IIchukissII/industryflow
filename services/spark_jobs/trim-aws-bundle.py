# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Trim the AWS SDK v2 bundle to the services S3A reaches.

The bundle holds every AWS service's client, about 400 000 entries, and a JVM keeps the central
directory of every jar on its classpath on its heap: about 51 MiB for the bundle alone, in each Spark
job's live set (ADR-0050 dec 8). S3A reaches a few services. The kept services are derived from the
classes, never listed: a service is kept when a kept class or resource names it, by its internal
name (software/amazon/awssdk/services/<name>/) or its binary name (software.amazon.awssdk.services.
<name>.), starting from hadoop-aws and every entry of the bundle outside its services, to a fixed
point. Every kept entry is the pinned bundle's own bytes (patch-spark-jars.sh); the shaded
dependencies stay with the classes that were built against them.

Usage: trim-aws-bundle.py <bundle.jar> <root.jar>...   (the bundle is rewritten in place)
"""
from __future__ import annotations

import os
import re
import sys
import zipfile

PREFIX = "software/amazon/awssdk/services/"
NAMED = re.compile(rb"software[/.]amazon[/.]awssdk[/.]services[/.]([a-z0-9]+)[/.]")


def service_of(name: str) -> str | None:
    """The service an entry belongs to, or None for an entry outside the services."""
    if not name.startswith(PREFIX):
        return None
    rest = name[len(PREFIX):]
    return rest.split("/", 1)[0] if "/" in rest else None


def named_services(data: bytes) -> set[str]:
    return {m.decode() for m in NAMED.findall(data)}


def kept_services(bundle: zipfile.ZipFile, roots: list[zipfile.ZipFile]) -> set[str]:
    """Every service a kept entry names, closed over the services it adds."""
    by_service: dict[str, list[zipfile.ZipInfo]] = {}
    seen: set[str] = set()
    for jar in roots:
        for info in jar.infolist():
            if not info.is_dir():
                seen |= named_services(jar.read(info))
    for info in bundle.infolist():
        service = service_of(info.filename)
        if service is None:
            if not info.is_dir():
                seen |= named_services(bundle.read(info))
        else:
            by_service.setdefault(service, []).append(info)
    kept: set[str] = set()
    todo = [s for s in seen if s in by_service]
    while todo:
        service = todo.pop()
        if service in kept:
            continue
        kept.add(service)
        for info in by_service[service]:
            if not info.is_dir():
                todo.extend(s for s in named_services(bundle.read(info)) if s in by_service and s not in kept)
    return kept


def trim(bundle_path: str, root_paths: list[str]) -> tuple[set[str], int, int]:
    with zipfile.ZipFile(bundle_path) as bundle:
        roots = [zipfile.ZipFile(p) for p in root_paths]
        try:
            kept = kept_services(bundle, roots)
        finally:
            for jar in roots:
                jar.close()
        if "s3" not in kept:
            raise SystemExit(f"no root names the s3 service: {root_paths} are not S3A's jars")
        out_path = bundle_path + ".trimmed"
        total = written = 0
        with zipfile.ZipFile(out_path, "w") as out:
            for info in bundle.infolist():
                total += 1
                service = service_of(info.filename)
                if service is None or service in kept:
                    out.writestr(info, bundle.read(info), compress_type=info.compress_type)
                    written += 1
    os.replace(out_path, bundle_path)
    return kept, total, written


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    kept, total, written = trim(argv[1], argv[2:])
    print(f"aws sdk bundle trimmed: {written} of {total} entries kept, services {','.join(sorted(kept))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
