# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The facts the migrations give a tenant and the platform, read from a migrated database.

A tenant is provisioned through provision_company() (21-company-provisioning.sql), so its schema is
the one create_tenant_schema() builds; each test reads a fact one of the init scripts states:
the model record's columns (14, 18, 19, 20), the raw readings' retention (04, 16), the equipment's
columns (33) and the account's password-change mark (34).

Requires a running database with the init scripts applied (db-tenant-isolation.yml stands one
up); skips when none is reachable, and fails instead under IF_REQUIRE_LIVE_STACK=1.
"""
import os
import uuid

import pytest

# The parts of the system model this check verifies.
PARTS = ("db-migrate",)

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2 import errors  # noqa: E402
from industryflow_contracts import tenancy, testing  # noqa: E402


def _unavailable(reason):
    if os.getenv("IF_REQUIRE_LIVE_STACK") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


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
def cur():
    try:
        conn = _connect()
    except Exception as e:  # noqa: BLE001 - any connection failure means "no DB here"
        _unavailable(f"no database reachable: {e}")
    conn.autocommit = True
    c = conn.cursor()
    c.execute("SELECT 1 FROM pg_proc WHERE proname = 'provision_company'")
    if c.fetchone() is None:
        _unavailable("provision_company() not present — init scripts not applied")
    yield c
    conn.close()


@pytest.fixture(scope="module")
def schema(cur):
    cur.execute("SELECT company_id FROM public.provision_company(%s, TRUE)", (f"schema-{uuid.uuid4().hex[:8]}",))
    company_id = cur.fetchone()[0]
    yield tenancy.schema_name(company_id)
    cur.execute(testing.drop_tenant_schema_sql(tenancy.schema_name(company_id)))
    cur.execute(f'DROP ROLE IF EXISTS "{tenancy.sql_login_name(company_id)}"')
    cur.execute(f'DROP ROLE IF EXISTS "{tenancy.reader_role_name(company_id)}"')
    cur.execute("DELETE FROM public.companies WHERE company_id = %s", (str(company_id),))


def _column(cur, schema, table, column):
    """(data_type, is_nullable, column_default) of a column, or None when it does not exist."""
    cur.execute(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND column_name = %s",
        (schema, table, column),
    )
    return cur.fetchone()


def _model(cur, schema, **columns):
    """Insert an ml_models row with ``columns`` beside its two required ones; return its id."""
    names = ["model_name", "model_type", *columns]
    values = [f"m-{uuid.uuid4().hex[:6]}", "isolation_forest", *columns.values()]
    cur.execute(
        f'INSERT INTO "{schema}".ml_models ({", ".join(names)}) VALUES ({", ".join(["%s"] * len(values))}) '
        "RETURNING model_id",
        values,
    )
    return cur.fetchone()[0]


def _read(cur, schema, model_id, column):
    cur.execute(f'SELECT {column} FROM "{schema}".ml_models WHERE model_id = %s', (model_id,))
    return cur.fetchone()[0]


def test_a_model_registers_without_a_baseline_and_is_never_given_one(cur, schema):
    """ADR-0035 dec 4: a model without an accepted sample is still registered, with no baseline,
    never a guessed one: the column is nullable and has no default."""
    assert _column(cur, schema, "ml_models", "reference_profile") == ("jsonb", "YES", None)
    assert _read(cur, schema, _model(cur, schema), "reference_profile") is None


def test_compatibility_is_one_of_three_verdicts_or_none(cur, schema):
    """ADR-0027 dec 7: compatibility is a property of the registered model, one of three verdicts;
    a model never evaluated holds none (dec 10 marks it, it is not a fourth verdict)."""
    for verdict in ("compatible", "patch_drift", "incompatible"):
        assert _read(cur, schema, _model(cur, schema, compatibility_status=verdict), "compatibility_status") == verdict
    assert _read(cur, schema, _model(cur, schema), "compatibility_status") is None
    with pytest.raises(errors.CheckViolation):
        _model(cur, schema, compatibility_status="unknown")


def test_provenance_is_recorded_as_a_fact_not_synthesised(cur, schema):
    """ADR-0030 dec 8: provenance is a first-class fact, kernel or uploaded; no other value is
    stored, and a model registered before the distinction holds none rather than a guess."""
    assert _column(cur, schema, "ml_models", "provenance")[1:] == ("YES", None)
    for origin in ("kernel", "uploaded"):
        assert _read(cur, schema, _model(cur, schema, provenance=origin), "provenance") == origin
    with pytest.raises(errors.CheckViolation):
        _model(cur, schema, provenance="internal")
    assert _column(cur, schema, "ml_models", "artifact_uri")[0] == "text"


def test_the_detector_is_recorded_and_never_inferred(cur, schema):
    """ADR-0010 dec 6, ADR-0028 dec 1: the detector is recorded on the model, with no default, so a
    record naming none is refused by serving. ADR-0028 dec 2: the backfill names the compatibility
    detector only for a model the platform watched being made, never for an upload."""
    assert _column(cur, schema, "ml_models", "detector") == ("text", "YES", None)
    unrecorded = _model(cur, schema)
    kernel = _model(cur, schema, provenance="kernel")
    uploaded = _model(cur, schema, provenance="uploaded")
    cur.execute("SELECT add_detector_column_to_ml_models(%s)", (schema,))
    assert [_read(cur, schema, m, "detector") for m in (unrecorded, kernel, uploaded)] == ["sklearn", "sklearn", None]


def _retention_jobs(cur, schema):
    cur.execute(
        "SELECT count(*) FROM timescaledb_information.jobs "
        "WHERE proc_name = 'policy_retention' AND hypertable_schema = %s AND hypertable_name = 'sensor_measurements'",
        (schema,),
    )
    return cur.fetchone()[0]


def test_raw_readings_leave_only_through_the_cold_export(cur, schema):
    """ADR-0025 dec 2: raw readings carry no timed retention; a tenant is created without one, and a
    blind policy found on raw is removed, so a raw row leaves only through export, verify, drop."""
    assert _retention_jobs(cur, schema) == 0
    cur.execute(f"SELECT add_retention_policy('\"{schema}\".sensor_measurements', INTERVAL '30 days')")
    assert _retention_jobs(cur, schema) == 1
    cur.execute("SELECT ensure_cold_export_access(%s)", (schema,))
    assert _retention_jobs(cur, schema) == 0


PARTIAL_BATCH = ("batch_timeout_seconds", "require_complete_batch", "min_sensors_for_partial")


def test_equipment_carries_no_partial_batch_settings(cur, schema):
    """ADR-0044 dec 5: equipment carries no partial-batch settings, on a new tenant and on every
    tenant the database holds."""
    cur.execute(
        "SELECT table_schema, column_name FROM information_schema.columns "
        "WHERE table_name = 'equipment' AND table_schema LIKE 'tenant\\_%%' AND column_name = ANY(%s)",
        (list(PARTIAL_BATCH),),
    )
    assert cur.fetchall() == []
    assert _column(cur, schema, "equipment", "equipment_id") is not None


def test_an_account_is_held_to_a_password_change_only_when_marked(cur):
    """ADR-0004 dec 11: the first-run superuser is held to a password change; the mark is a
    column every other account holds as false, never unset."""
    assert _column(cur, "public", "user", "password_change_required") == ("boolean", "NO", "false")
