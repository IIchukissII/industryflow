# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The trace from a decision through the parts to the checks (ADR-0053 dec 5), read from the citations.

The reader is scripts/system-model.py; these tests hold its rules on a model written here, then show it sees
the repository: every part a check names is the model's, every Compose part's code is read, and a decision
known to be verified on a part is found verified there.
"""

from __future__ import annotations

import importlib.util

import pytest
from _repo import ROOT

_spec = importlib.util.spec_from_file_location("system_model", ROOT / "scripts" / "system-model.py")
sm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sm)


@pytest.mark.parametrize("text, cites", [
    ("ADR-0053", {("ADR-0053", None)}),
    ("ADR-0053 dec 5", {("ADR-0053", 5)}),
    ("(ADR-0054 dec 2, 5, 7; ADR-0055 dec 1, 2)",
     {("ADR-0054", 2), ("ADR-0054", 5), ("ADR-0054", 7), ("ADR-0055", 1), ("ADR-0055", 2)}),
    ("ADR-0034 dec 1, 4, 7-10", {("ADR-0034", n) for n in (1, 4, 7, 8, 9, 10)}),
    ("ADR-0050 dec 4/9", {("ADR-0050", 4), ("ADR-0050", 9)}),
    ("ADR-0007 dec 6, dec 8", {("ADR-0007", 6), ("ADR-0007", 8)}),
    ("ADR-0002 dec 3 and 4", {("ADR-0002", 3), ("ADR-0002", 4)}),
])
def test_citations_read_each_decision(text, cites):
    assert sm.citations(text) == cites


MODEL = {"parts": {"a": {}, "b": {}, "c": {}, "d": {"compose": False}}}
COMPOSE = {
    "a": {"image": "img-a", "build": {"context": "./services/a", "additional_contexts": {"lib": "./libs/l"}}},
    "b": {"image": "img-b", "volumes": ["./infra/b.conf:/etc/b.conf:ro"]},
    "c": {"image": "img-a"},
}


def _trace(files):
    return sm.read_trace(MODEL, COMPOSE, files)


def test_a_part_whose_code_cites_a_decision_no_check_on_it_cites_is_a_gap():
    tr = _trace({"services/a/x.py": "# ADR-0001 dec 2", "infra/b.conf": "# ADR-0001 dec 3"})
    assert {(p, c) for p, c, _ in tr["gaps"]} == {("a", ("ADR-0001", 2)), ("c", ("ADR-0001", 2)),
                                                  ("b", ("ADR-0001", 3))}


def test_a_check_in_a_parts_code_verifies_every_part_built_from_it():
    tr = _trace({"services/a/x.py": "# ADR-0001 dec 2", "services/a/tests/test_x.py": "# ADR-0001 dec 2"})
    assert tr["gaps"] == []
    assert tr["checks"]["services/a/tests/test_x.py"][0] == {"a", "c"}


def test_a_check_verifies_the_parts_it_names_and_only_the_decisions_it_cites():
    tr = _trace({"infra/b.conf": "# ADR-0001 dec 3, 4",
                 "tests/test_b.py": 'PARTS = ("b",)\n# ADR-0001 dec 3\n'})
    assert [(p, c) for p, c, _ in tr["gaps"]] == [("b", ("ADR-0001", 4))]


def test_a_named_part_brings_the_parts_built_from_the_same_code():
    tr = _trace({"services/a/x.py": "# ADR-0001 dec 2", "tests/test_a.py": 'PARTS = ("c",)\n# ADR-0001 dec 2\n'})
    assert tr["gaps"] == []


def test_a_record_cited_whole_covers_and_is_covered_by_any_of_its_decisions():
    tr = _trace({"services/a/x.py": "# ADR-0001 dec 2\n# ADR-0002",
                 "services/a/tests/test_x.py": "# ADR-0001\n# ADR-0002 dec 9"})
    assert tr["gaps"] == []


def test_the_shared_library_is_a_parts_code_and_a_file_in_no_part_is_reported():
    tr = _trace({"libs/l/m.py": "# ADR-0001 dec 1", "scripts/s.sh": "# ADR-0001 dec 1"})
    assert {p for p, _, _ in tr["gaps"]} == {"a", "c"}
    assert tr["outside"] == ["scripts/s.sh"]
    assert tr["unread"] == ["d"]


def test_a_check_naming_a_part_the_model_lacks_is_reported():
    tr = _trace({"tests/test_z.py": 'PARTS = ("zz",)\n'})
    assert tr["unknown"] == {"tests/test_z.py": {"zz"}}


@pytest.fixture(scope="module")
def trace():
    return sm.repo_trace()


def test_every_part_a_check_names_is_the_models(trace):
    assert trace["unknown"] == {}


def test_every_compose_part_has_code_the_trace_reads(trace):
    """Each part in Compose is read from at least one path that exists: an empty or wrong source would hide
    its citations and report it as constrained by nothing."""
    sources = sm.part_sources(sm.tomllib.loads(sm.MODEL.read_text()), _compose())
    empty = sorted(p for p, src in sources.items() if not src)
    missing = sorted(f"{p}: {s}" for p, src in sources.items() for s in src if s and not (ROOT / s).exists())
    assert missing == []
    assert set(empty) <= set(_image_only())


def _compose():
    import yaml
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]


def _image_only():
    """Compose services running a third-party image with nothing of the repository's: no code to read."""
    return {n for n, c in _compose().items() if not c.get("build") and not any(
        isinstance(v, str) and v.startswith(".") for v in c.get("volumes") or [])
        and not any(o.get("build") and o.get("image") == c.get("image") for o in _compose().values())}


def test_the_trace_sees_a_decision_verified_where_it_is(trace):
    """The admission bound's file input (ADR-0055 dec 2) lives in the ingestion service and is cited by its
    admission tests: the trace finds both, so a gap it reports is not its own blindness."""
    assert ("ADR-0055", 2) in trace["code"]["ingestion-service"]
    parts, cites = trace["checks"]["services/ingestion_service/tests/test_admission.py"]
    assert "ingestion-service" in parts and ("ADR-0055", 2) in cites
    assert ("ingestion-service", ("ADR-0055", 2)) not in {(p, c) for p, c, _ in trace["gaps"]}
