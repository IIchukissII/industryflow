# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Broker orchestration tests (ADR-0025 dec 5, read side): bearer auth, tenant-prefix scoping,
read-only presigned-GET redirects, cross-tenant refusal — driven through a fake object store (no
S3) and industryflow_contracts.testing's capability store (a real Redis in CI).
"""
import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from industryflow_contracts import tenancy, testing

import broker  # noqa: E402

CID = "0b2f503a-6e59-4f4f-b0cd-b82547a20cf2"
PREFIX = f"tenant_{CID}/"


def _store(entries):
    """The capability store holding ``entries``, connected as broker.py connects (bytes back): one
    client per event loop, as TestClient runs the app on its own."""
    return testing.AnyLoopRedis(entries)


def _events(store, kind=None):
    return asyncio.run(testing.audit_events(store, kind))


class FakeColdStore:
    def __init__(self):
        self.presigned = []
        # keys the tenant "owns" in the object store, relative paths returned by list
        self.objects = {
            PREFIX + "year=2026/month=07/day=06/measurements.parquet": 4961,
            PREFIX + "year=2026/month=07/day=06/_manifest.json": 80,
        }

    def presign_get(self, key):
        self.presigned.append(key)
        return f"https://obj.store/{key}?sig=abc"

    def list_files(self, prefix):
        p = prefix.rstrip("/") + "/"
        return [{"path": k[len(p):], "size": v} for k, v in self.objects.items() if k.startswith(p)]


def _handle(mapping, audience="cold", cid=CID):
    mapping["nbcap:tok"] = json.dumps({"user": "u", "company_id": cid, "audience": audience})
    return "tok"


def _client(store_map, cold, store=None):
    return TestClient(broker.build_app(store or _store(store_map), cold))


def _auth(tok):
    return {"authorization": f"Bearer {tok}"}


def test_health_open():
    assert _client({}, FakeColdStore()).get("/health").json() == {"status": "ok"}


def test_missing_bearer_denied():
    r = _client({}, FakeColdStore()).get("/cold/files")
    assert r.status_code == 401


def test_wrong_audience_denied():
    m = {}
    tok = _handle(m, audience="sql")
    r = _client(m, FakeColdStore()).get("/cold/files", headers=_auth(tok))
    assert r.status_code == 401


def test_list_files_scoped_to_tenant():
    m = {}; tok = _handle(m); cold = FakeColdStore()
    r = _client(m, cold).get("/cold/files", headers=_auth(tok))
    assert r.status_code == 200
    files = {f["path"] for f in r.json()["files"]}
    # paths are RELATIVE to the tenant prefix (the kernel never sees tenant_<uuid>/)
    assert "year=2026/month=07/day=06/measurements.parquet" in files
    assert all(not p.startswith("tenant_") for p in files)


def test_get_object_redirects_to_presigned_scoped_key():
    """The kernel gets a presigned address, never a durable object-store credential (ADR-0012 dec 1)."""
    m = {}; tok = _handle(m); cold = FakeColdStore()
    r = _client(m, cold).get("/cold/object/year=2026/month=07/day=06/measurements.parquet",
                             headers=_auth(tok), follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"].startswith(f"https://obj.store/{PREFIX}")
    # the broker presigned a key under the caller's prefix only
    assert cold.presigned == [PREFIX + "year=2026/month=07/day=06/measurements.parquet"]


def test_cross_tenant_path_lands_under_caller_prefix():
    # A crafted absolute other-tenant path is treated as relative and re-prefixed under the caller.
    other = str(uuid.uuid4())
    m = {}; tok = _handle(m); cold = FakeColdStore()
    r = _client(m, cold).get(f"/cold/object/tenant_{other}/steal.parquet",
                             headers=_auth(tok), follow_redirects=False)
    assert r.status_code == 307
    assert cold.presigned[0].startswith(PREFIX)
    assert f"tenant_{other}/steal.parquet" in cold.presigned[0]  # nested under caller, not the other tenant


def test_dotdot_path_rejected():
    # A URL-path '..' is normalised away by the HTTP layer before routing (so it can't traverse);
    # the query-param surface is where '..' survives literally, and scope_key rejects it -> 400.
    m = {}; tok = _handle(m)
    r = _client(m, FakeColdStore()).get("/cold/files", params={"path": "../tenant_other"},
                                        headers=_auth(tok))
    assert r.status_code == 400


@pytest.mark.parametrize("path", ["year=2026/./x.parquet", "year=2026//x.parquet", "year=2026\\..\\x"])
def test_a_path_that_is_not_plain_is_rejected(path):
    # The broker held only '..' before ADR-0039; the tracking side refused these all along.
    m = {}; tok = _handle(m); cold = FakeColdStore()
    c = _client(m, cold)
    assert c.get("/cold/files", params={"path": path}, headers=_auth(tok)).status_code == 400
    # On the URL path the HTTP layer may normalise a segment away first; whatever reaches the store
    # is refused or plain, never signed as spelled.
    r = c.get(f"/cold/object/{path}", headers=_auth(tok), follow_redirects=False)
    assert r.status_code in (307, 400)
    assert all(tenancy.is_plain_key(key) for key in cold.presigned)


def test_read_only_no_write_verbs():
    m = {}; tok = _handle(m)
    c = _client(m, FakeColdStore())
    assert c.put("/cold/object/x.parquet", headers=_auth(tok)).status_code == 405
    assert c.delete("/cold/object/x.parquet", headers=_auth(tok)).status_code == 405


def test_every_part_of_a_day_is_listed_and_readable():
    # A day topped up with late rows holds a further part next to the first (cold export). The
    # broker lists and presigns every object under the tenant prefix, so the reader can read each
    # part the day's manifest names.
    m = {}; tok = _handle(m); cold = FakeColdStore()
    cold.objects[PREFIX + "year=2026/month=07/day=06/measurements-0001.parquet"] = 812
    c = _client(m, cold)
    files = {f["path"] for f in c.get("/cold/files", headers=_auth(tok)).json()["files"]}
    assert {"year=2026/month=07/day=06/measurements.parquet",
            "year=2026/month=07/day=06/measurements-0001.parquet",
            "year=2026/month=07/day=06/_manifest.json"} <= files
    r = c.get("/cold/object/year=2026/month=07/day=06/measurements-0001.parquet",
              headers=_auth(tok), follow_redirects=False)
    assert r.status_code == 307
    assert cold.presigned == [PREFIX + "year=2026/month=07/day=06/measurements-0001.parquet"]


# --- the capability-use record (ADR-0042) ------------------------------------------------------

def test_first_use_is_recorded_once_and_an_unknown_value_once_by_digest():
    hid = str(uuid.uuid4())
    m = {"nbcap:secret-ok": json.dumps({"user": "u", "company_id": CID, "audience": "cold",
                                        "handle_id": hid}),
         "nbcap:secret-sql": json.dumps({"user": "u", "company_id": CID, "audience": "sql",
                                         "handle_id": hid})}
    store = _store(m)
    c = _client(m, FakeColdStore(), store)
    for tok, status in (("secret-ok", 200), ("secret-ok", 200), ("secret-sql", 401),
                        ("secret-gone", 401), ("secret-gone", 401)):
        assert c.get("/cold/files", headers=_auth(tok)).status_code == status

    [first] = _events(store, "first_use")
    assert (first["plane"], first["handle_id"], first["company_id"], first["user"], first["audience"]) == (
        "cold_broker", hid, CID, "u", "cold")
    refusals = _events(store, "refused")
    # An unknown value once per window by its digest; a real entry's refusal every time, without one
    # (ADR-0042 dec 2, 8).
    assert [e["reason"] for e in refusals] == ["wrong_audience", "no_entry"]
    assert (refusals[0]["company_id"], refusals[0]["audience"]) == (CID, "sql")
    assert refusals[1]["company_id"] is None and refusals[1]["digest"] is not None
    assert refusals[0]["digest"] is None
    assert not any("secret-" in v for e in asyncio.run(testing.audit_stream(store)) for v in e.values())


def test_a_request_without_a_bearer_and_an_old_handle_record_nothing():
    m = {}; tok = _handle(m)  # minted before the record existed: no handle_id
    store = _store(m)
    c = _client(m, FakeColdStore(), store)
    assert c.get("/cold/files").status_code == 401
    assert c.get("/cold/files", headers=_auth(tok)).status_code == 200
    assert _events(store) == []
