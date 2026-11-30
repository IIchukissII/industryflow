# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The gateway's latest-reading cache reads each sensor's latest reading of the last hour with one index
probe per sensor, whatever the rate.

The updater polls every active tenant every 2 s. Its earlier statement, a lateral probe per registered
sensor, read every row of the hour for a sensor without a reading in it: one poll took 4.2 s and held a
processor at 900 readings/s. This runs the updater's own statement as api_gateway_user on the gateway's
driver against a real tenant hypertable: the readings it returns, and the plan it is read by.

Requires a running database with the init scripts applied (db-tenant-isolation.yml stands one
up); skips when none is reachable.
"""
import json
import os
import uuid

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import service_sql  # noqa: E402
from industryflow_contracts import testing  # noqa: E402

GATEWAY = "api_gateway_user"
UPDATER = "services/api_gateway/messaging/cache_updater.py"
TEMPLATE = service_sql.literal(UPDATER, "LATEST_READINGS")
ROWS_PER_SENSOR = 40_000


def _connect():
    return psycopg2.connect(
        host=os.getenv("PGHOST", "localhost"),
        port=int(os.getenv("PGPORT", "5432")),
        dbname=os.getenv("PGDATABASE", os.getenv("DB_NAME", "industryflow")),
        user=os.getenv("PGUSER", os.getenv("DB_USER", "postgres")),
        password=os.getenv("PGPASSWORD", os.getenv("DB_PASSWORD", "postgres")),
        connect_timeout=int(os.getenv("PG_CONNECT_TIMEOUT", "5")),
    )


@pytest.fixture(scope="module")
def tenant():
    """A tenant with two sensors read every few milliseconds over the last 50 minutes, one whose only
    reading is two hours old, and one never read."""
    try:
        conn = _connect()
    except Exception as e:  # noqa: BLE001 - any connection failure means "no DB here"
        pytest.skip(f"no database reachable: {e}")
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM pg_proc WHERE proname = 'create_tenant_schema'")
    if cur.fetchone() is None:
        pytest.skip("create_tenant_schema() not present — init scripts not applied")
    company_id = uuid.uuid4()
    cur.execute("SELECT create_tenant_schema(%s, %s)", (str(company_id), f"test-{company_id}"))
    schema = cur.fetchone()[0]
    suffix = str(company_id).replace("-", "_")
    cur.execute(f'INSERT INTO "{schema}".equipment (equipment_type, name, sensor_count) '
                "VALUES ('pump', 'p1', 4) RETURNING equipment_id")
    equipment = cur.fetchone()[0]
    sensors = {}
    for position, name in enumerate(("busy", "also-busy", "stale", "silent")):
        cur.execute(f'INSERT INTO "{schema}".sensors (equipment_id, sensor_name, sensor_type, position) '
                    "VALUES (%s, %s, 'analog', %s) RETURNING sensor_id", (equipment, name, position))
        sensors[name] = str(cur.fetchone()[0])
    for name in ("busy", "also-busy"):
        # Reading i is i * 75 ms before now - 1 minute, its value i: the latest is value 0.
        cur.execute(f'INSERT INTO "{schema}".sensor_measurements (time, sensor_id, equipment_id, site_id, value) '
                    "SELECT now() - interval '1 minute' - i * interval '75 milliseconds', %s, %s, 'site', i "
                    "FROM generate_series(0, %s) i", (sensors[name], equipment, ROWS_PER_SENSOR - 1))
    cur.execute(f'INSERT INTO "{schema}".sensor_measurements (time, sensor_id, equipment_id, site_id, value) '
                "VALUES (now() - interval '2 hours', %s, %s, 'site', 7)", (sensors["stale"], equipment))
    cur.execute(f'ANALYZE "{schema}".sensor_measurements')
    try:
        yield schema, sensors
    finally:
        cur.execute(testing.drop_tenant_schema_sql(f'{schema}'))
        cur.execute(f'DROP ROLE IF EXISTS "tenant_sqlproxy_{suffix}"')
        cur.execute(f'DROP ROLE IF EXISTS "tenant_reader_{suffix}"')
        conn.close()


def test_each_sensor_read_in_the_last_hour_gives_its_latest_reading(tenant):
    schema, sensors = tenant
    stmt = service_sql.statement(UPDATER, "LATEST_READINGS", TEMPLATE.format(schema=schema))
    rows = service_sql.run(stmt, role=GATEWAY)
    assert {str(r["sensor_id"]): r["value"] for r in rows} == {sensors["busy"]: 0, sensors["also-busy"]: 0}


def _plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from _plan_nodes(child)


def test_the_latest_readings_are_read_by_one_index_probe_per_sensor(tenant):
    """A SkipScan over the (sensor_id, time DESC) index, no sort and no scan of the hour: the rows read
    are one per sensor, not the 80 000 of the hour."""
    schema, _ = tenant
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f'SET LOCAL ROLE "{GATEWAY}"')
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + TEMPLATE.format(schema=schema))
            [(raw,)] = cur.fetchall()
            [plan] = json.loads(raw) if isinstance(raw, str) else raw
    finally:
        conn.close()
    nodes = list(_plan_nodes(plan["Plan"]))
    assert any(n.get("Custom Plan Provider") == "SkipScan" for n in nodes), json.dumps(plan["Plan"], indent=1)
    assert not any(n["Node Type"] == "Sort" for n in nodes)
    scans = [n for n in nodes if "Index Name" in n]
    assert scans and all(n["Index Name"].endswith("sensor_measurements_sensor_time_idx") for n in scans)
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in scans) <= 4
