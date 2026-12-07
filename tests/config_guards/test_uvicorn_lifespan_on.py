# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every uvicorn server runs its application's startup as required, never as optional.

Under uvicorn's default (`--lifespan auto`) an exception raised before the application's lifespan handlers
answer, its middleware stack's construction among them, is logged at INFO as "ASGI 'lifespan' protocol appears
unsupported", and the worker serves without its startup: no Kafka producer, no followers. With `on` the worker
exits and the failure is seen. A startup handler's own exception stops the server under either.
"""

from __future__ import annotations

import ast
import json
import re

from _repo import ROOT

SOURCES = [p for p in ROOT.glob("services/**/*.py") if "tests" not in p.parts and "node_modules" not in p.parts]
DOCKERFILES = [p for p in ROOT.glob("services/**/Dockerfile*") if "node_modules" not in p.parts]


def _uvicorn_calls(tree: ast.AST) -> list[ast.Call]:
    """Each call that starts or configures a uvicorn server: uvicorn.run / uvicorn.Config, under any alias,
    and run / Config imported from uvicorn."""
    modules = {"uvicorn"}
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "uvicorn"}
        elif isinstance(node, ast.ImportFrom) and node.module == "uvicorn":
            names |= {a.asname or a.name for a in node.names if a.name in ("run", "Config")}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr in ("run", "Config") and isinstance(f.value, ast.Name)
                and f.value.id in modules) or (isinstance(f, ast.Name) and f.id in names):
            calls.append(node)
    return calls


def _requires_startup(call: ast.Call) -> bool:
    return any(k.arg == "lifespan" and isinstance(k.value, ast.Constant) and k.value.value == "on"
               for k in call.keywords)


def test_every_uvicorn_run_requires_its_startup():
    calls = [(p, c) for p in SOURCES for c in _uvicorn_calls(ast.parse(p.read_text()))]
    assert len(calls) >= 6, calls
    wrong = [f"{p.relative_to(ROOT)}:{c.lineno}" for p, c in calls if not _requires_startup(c)]
    assert not wrong, "\n".join(wrong)


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, continuation lines joined."""
    return [line.strip() for line in re.sub(r"\\\n", " ", text).splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def _words(command: str) -> list[str]:
    """A CMD/ENTRYPOINT's words: the exec form's JSON list, or the shell form split on blanks."""
    rest = command.split(None, 1)[1] if " " in command else ""
    try:
        words = json.loads(rest)
        if isinstance(words, list):
            return [w for word in words for w in str(word).split()]
    except ValueError:
        pass
    return rest.split()


def test_every_uvicorn_command_requires_its_startup():
    commands = [(p, i) for p in DOCKERFILES for i in _instructions(p.read_text())
                if i.split(None, 1)[0].upper() in ("CMD", "ENTRYPOINT") and re.search(r"\buvicorn\b", i)]
    assert len(commands) >= 3, commands
    wrong = []
    for p, i in commands:
        w = [x.strip("\"'") for x in _words(i)]
        on = "--lifespan=on" in w or any(a == "--lifespan" and b == "on" for a, b in zip(w, w[1:]))
        if not on:
            wrong.append(f"{p.relative_to(ROOT)}: {i}")
    assert not wrong, "\n".join(wrong)


def test_the_guard_reads_every_form(tmp_path):
    """The forms a command or call may take are each found, and each read as on or not."""
    exec_form = 'CMD ["uvicorn", "main:app", "--lifespan", "on"]'
    shell_form = 'CMD sh -c "exec uvicorn main:app \\\n    --lifespan=on --workers 2"'
    assert [x.strip("\"'") for x in _words(exec_form)][-2:] == ["--lifespan", "on"]
    assert any("--lifespan=on" in x for x in _words(_instructions(shell_form)[0]))
    tree = ast.parse("from uvicorn import run as go\nimport uvicorn as u\n"
                     "go(app)\nu.Config(app, lifespan='on')\nprint('uvicorn.run(')\n")
    calls = _uvicorn_calls(tree)
    assert [c.lineno for c in calls] == [3, 4]
    assert [_requires_startup(c) for c in calls] == [False, True]
