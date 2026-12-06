# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every uvicorn server runs its application's startup as required, never as optional.

Under uvicorn's default (`--lifespan auto`) an exception in an application's startup, its middleware
built included, is logged at INFO as "ASGI 'lifespan' protocol appears unsupported", and the worker serves
without its startup: no Kafka producer, no followers, and nothing looks wrong. With `on` the exception
stops the worker, and the failure is seen.
"""

from __future__ import annotations

import re

from _repo import ROOT

SOURCES = [p for p in ROOT.glob("services/**/*.py") if "tests" not in p.parts and "node_modules" not in p.parts]
DOCKERFILES = [p for p in ROOT.glob("services/**/Dockerfile*") if "node_modules" not in p.parts]


def _calls(text: str) -> list[str]:
    """Each `uvicorn.run(...)` call's text, to its closing parenthesis."""
    out = []
    for m in re.finditer(r"uvicorn\.run\(", text):
        depth, i = 1, m.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        out.append(text[m.start():i])
    return out


def test_every_uvicorn_run_requires_its_startup():
    calls = [(p, c) for p in SOURCES for c in _calls(p.read_text())]
    assert len(calls) >= 6, calls
    wrong = [f"{p.relative_to(ROOT)}: {c}" for p, c in calls if 'lifespan="on"' not in c]
    assert not wrong, "\n".join(wrong)


def test_every_uvicorn_command_requires_its_startup():
    commands = [(p, line) for p in DOCKERFILES for line in p.read_text().splitlines()
                if line.startswith(("CMD", "ENTRYPOINT")) and "uvicorn " in line]
    assert len(commands) >= 3, commands
    wrong = [f"{p.relative_to(ROOT)}: {line}" for p, line in commands if "--lifespan on" not in line]
    assert not wrong, "\n".join(wrong)
