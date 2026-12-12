# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The symptom rows are data the agent owns, read as a contract; an alert's next step is its rule's
(ADR-0046 dec 9)."""

import re
import tomllib

import runbooks
from conftest import SERVICE

DATA = SERVICE / "runbook.toml"


def test_the_rows_load_and_every_field_is_filled():
    rows = runbooks.load(DATA)
    assert len(rows) >= 15, "the agent's symptom rows are there"
    assert all(r.symptom and r.cause and r.fix for r in rows)


def test_the_rows_keep_the_contract_shape():
    """A row with another key, or missing one, is a row the agent misreads; nothing else would say so. No
    alert table: the next step of an alert is its rule's annotation."""
    data = tomllib.loads(DATA.read_text())
    assert set(data) == {"symptom"}
    assert all(set(r) == {"symptom", "cause", "fix"} for r in data["symptom"])


def test_no_row_cites_a_decision():
    """A row states a failure and its fix; the decision it follows is the code's to cite, not the row's."""
    cited = [r.symptom for r in runbooks.load(DATA)
             if re.search(r"ADR-\d{4}", f"{r.symptom} {r.cause} {r.fix}")]
    assert not cited, f"rows citing a decision: {cited}"


def test_no_row_is_a_load_run_or_a_release_symptom():
    """The rows are the platform's own failures; a load generator's or a release's are their manuals'."""
    text = DATA.read_text()
    assert not [w for w in ("loadgen", "sample_host", "analyze.py", "box-e2e", "box-deploy", "box-validate")
                if w in text]


def test_rows_match_by_shared_words_best_first():
    rows = [runbooks.Row("Redis refuses writes", "memory limit reached", "raise maxmemory"),
            runbooks.Row("Kafka lag grows", "consumer stopped", "restart the consumer")]
    assert [r.fix for r in runbooks.match(rows, "IndustryFlowRedisMemoryHigh: Redis is near its memory limit")] == ["raise maxmemory"]
    assert runbooks.match(rows, "something else entirely") == []


def test_a_single_shared_word_is_not_a_match():
    """Measured on the box's alerts: one shared word (`warning`, `readings`) matched unrelated rows."""
    rows = [runbooks.Row("CRL refresh unhealthy", "a warning in the log", "re-sign")]
    assert runbooks.match(rows, "Readings were dead-lettered warning") == []
