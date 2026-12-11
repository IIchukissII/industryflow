# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Unit tests for the aggregate-backed baseline path (ADR-0023 dec 7), read from the materialized per-tenant
table, the seam between producing and consuming features (ADR-0023 dec 2):

- the ``statistical`` transform reports an unavailable baseline for the engine's neutral value, never
  the raw sensor value, sources the mean from the baseline provider, and refuses a definition naming
  no window, or one the contract does not declare (ADR-0044 dec 2); and
- the ``AggregateBaselineProvider`` reads ``avg_value`` from the window's tenant aggregate table,
  caches within the TTL, answers ``None`` when its store cannot, and raises for a window or ids that
  are the caller's defect, without touching the database.
"""
import os
import sys

import asyncpg
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'api'))

from extensions import InvalidFeature, StatefulUnavailable, get_transform, TransformContext  # noqa: E402
from feature_engineering.baseline_provider import AggregateBaselineProvider, UnknownBaselineInput  # noqa: E402


EQUIPMENT_ID = "550e8400-e29b-41d4-a716-446655440100"
COMPANY_ID = "11111111-2222-3333-4444-555555555555"
STATISTICAL = get_transform("statistical")


# --------------------------------------------------------------------------- transform tests

class _FakeProvider:
    def __init__(self, mean=None, std=None, raises=False):
        self.mean = mean
        self.std = std
        self.raises = raises
        self.calls = []

    async def compute_baseline(self, company_id, equipment_id, sensor_name, granularity):
        self.calls.append({"company_id": company_id, "equipment_id": equipment_id,
                           "sensor_name": sensor_name, "granularity": granularity})
        if self.raises:
            raise RuntimeError("provider error")
        if self.mean is None:
            return None
        return {"mean": self.mean, "std": self.std}


def _transform(granularity="1min", stat_type="deviation_from_window_mean"):
    t = {"name": "pressure_deviation", "type": "statistical", "sensor": "pressure",
         "params": {"stat_type": stat_type}}
    if granularity is not None:
        t["params"]["granularity"] = granularity
    return t


def _ctx(provider, equipment_id=EQUIPMENT_ID, company_id=COMPANY_ID):
    return TransformContext(baseline_provider=provider, equipment_id=equipment_id,
                            company_id=company_id)


@pytest.mark.asyncio
async def test_deviation_happy_path():
    result = await STATISTICAL(_transform(), {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0)))
    assert result == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_a_provider_that_raises_is_not_served_neutral():
    """The provider answers None when its store cannot supply a baseline; what it raises is a defect,
    which fails the score rather than taking the neutral (ADR-0044 dec 3, 4)."""
    with pytest.raises(RuntimeError, match="provider error"):
        await STATISTICAL(_transform(), {"pressure": 72.5}, _ctx(_FakeProvider(raises=True)))


@pytest.mark.asyncio
async def test_unavailable_when_no_baseline():
    with pytest.raises(StatefulUnavailable):
        await STATISTICAL(_transform(), {"pressure": 72.5}, _ctx(_FakeProvider(mean=None)))


@pytest.mark.asyncio
async def test_unavailable_when_no_provider():
    with pytest.raises(StatefulUnavailable):
        await STATISTICAL(_transform(), {"pressure": 72.5}, _ctx(None))


@pytest.mark.parametrize("granularity", [None, "", "5mins", "1 min"])
@pytest.mark.asyncio
async def test_a_window_the_contract_does_not_declare_is_refused(granularity):
    """No default window: a definition names one of the declared windows (ADR-0044 dec 2)."""
    provider = _FakeProvider(mean=70.0)
    with pytest.raises(InvalidFeature, match="params.granularity"):
        await STATISTICAL(_transform(granularity=granularity), {"pressure": 72.5}, _ctx(provider))
    assert provider.calls == []


@pytest.mark.asyncio
async def test_granularity_passed_through():
    provider = _FakeProvider(mean=0.0)
    await STATISTICAL(_transform(granularity="5min"), {"pressure": 1.0}, _ctx(provider))
    assert provider.calls[0]["granularity"] == "5min"
    assert provider.calls[0]["company_id"] == COMPANY_ID


@pytest.mark.asyncio
async def test_unknown_stat_type_is_refused():
    t = {"name": "x", "type": "statistical", "sensor": "pressure",
         "params": {"stat_type": "nope"}}
    with pytest.raises(InvalidFeature, match="nope"):
        await STATISTICAL(t, {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0)))


@pytest.mark.asyncio
async def test_legacy_stat_type_still_resolves():
    """Configs naming the legacy stat_type keep working — the rename is not a silent break."""
    result = await STATISTICAL(_transform(stat_type="deviation_from_run_mean"),
                               {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0)))
    assert result == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_missing_stat_type_is_refused():
    """No default: a config that names no statistic must not silently receive a deviation.

    Regression for a real defect: configs emitted with `{"operation": "mean"}` params carried no
    stat_type at all, so they fell through to the deviation default — serving a *deviation* into a
    slot the model expected to hold a mean.
    """
    t = {"name": "pressure_run_mean", "type": "statistical", "sensor": "pressure",
         "params": {"operation": "mean", "groupby": "batch"}}
    with pytest.raises(InvalidFeature):
        await STATISTICAL(t, {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0)))


@pytest.mark.asyncio
async def test_window_mean_returns_the_mean():
    result = await STATISTICAL(_transform(stat_type="window_mean"),
                               {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0, std=1.5)))
    assert result == pytest.approx(70.0)


@pytest.mark.asyncio
async def test_window_std_returns_the_std():
    result = await STATISTICAL(_transform(stat_type="window_std"),
                               {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0, std=1.5)))
    assert result == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_a_window_without_its_spread_is_a_defect_not_an_outage():
    """Every written window carries its spread, zero for one reading (ADR-0006 dec 9): a window
    without one is a defect, which fails the score, never served neutral (ADR-0044 dec 3, 4)."""
    with pytest.raises(RuntimeError, match="carries no spread") as raised:
        await STATISTICAL(_transform(stat_type="window_std"),
                          {"pressure": 72.5}, _ctx(_FakeProvider(mean=70.0, std=None)))
    assert not isinstance(raised.value, StatefulUnavailable)


@pytest.mark.asyncio
async def test_a_definition_naming_no_sensor_is_refused():
    t = {"name": "bad", "type": "statistical", "params": {}}
    with pytest.raises(InvalidFeature, match="no sensor"):
        await STATISTICAL(t, {}, _ctx(_FakeProvider(mean=70.0)))


# --------------------------------------------------------------------------- provider tests

class _FakeTransaction:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.in_transaction = True
        return self

    async def __aexit__(self, *exc):
        self.conn.in_transaction = False
        return False


class _FakeConn:
    def __init__(self, row=None, raise_on_fetch=False):
        self.row = row
        self.raise_on_fetch = raise_on_fetch
        self.executed = []
        self.fetched = []
        self.args = []
        self.in_transaction = False

    def transaction(self):
        return _FakeTransaction(self)

    async def execute(self, sql, *args):
        self.executed.append((sql, args, self.in_transaction))

    async def fetchrow(self, sql, *args, timeout=None):
        self.fetched.append(sql)
        self.args.append(args)
        if self.raise_on_fetch:
            raise self.raise_on_fetch if isinstance(self.raise_on_fetch, BaseException) \
                else RuntimeError("relation does not exist")
        return self.row


class _FakeAcquire:
    def __init__(self, pool):
        self.pool = pool

    async def __aenter__(self):
        self.pool.acquire_count += 1
        return self.pool.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn
        self.acquire_count = 0

    def acquire(self):
        return _FakeAcquire(self)


@pytest.mark.asyncio
async def test_provider_returns_avg_value():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    mean = await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    assert mean == 70.0


@pytest.mark.asyncio
async def test_provider_returns_mean_and_std():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    baseline = await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    assert baseline == {"mean": 70.0, "std": 1.5}


@pytest.mark.asyncio
async def test_provider_std_may_be_none():
    """The provider reports a window's stored spread as it is; a missing one is the transform's to
    refuse (ADR-0006 dec 9)."""
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": None}))
    provider = AggregateBaselineProvider(pool)
    baseline = await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    assert baseline == {"mean": 70.0, "std": None}


@pytest.mark.asyncio
async def test_provider_selects_table_by_granularity():
    pool = _FakePool(_FakeConn(row={"avg_value": 1.0, "stddev_value": 0.5}))
    provider = AggregateBaselineProvider(pool)
    await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", granularity="5min")
    assert any("sensor_aggregations_5min" in sql for sql in pool.conn.fetched)


def test_the_provider_has_no_default_window():
    import inspect
    assert inspect.signature(AggregateBaselineProvider.compute_baseline).parameters["granularity"].default \
        is inspect.Parameter.empty
    assert inspect.signature(AggregateBaselineProvider.compute_rolling_mean).parameters["granularity"].default \
        is inspect.Parameter.empty


@pytest.mark.asyncio
async def test_provider_caches_within_ttl():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool, cache_ttl_seconds=60.0)
    await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    assert pool.acquire_count == 1  # second call served from cache


@pytest.mark.asyncio
async def test_provider_unknown_granularity_raises_without_the_db():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    with pytest.raises(ValueError, match="7min"):
        await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", granularity="7min")
    assert pool.acquire_count == 0


@pytest.mark.asyncio
async def test_provider_invalid_company_id_raises_without_the_db():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    with pytest.raises(ValueError):
        await provider.compute_rolling_mean("not-a-uuid", EQUIPMENT_ID, "pressure", "1min")
    assert pool.acquire_count == 0


@pytest.mark.asyncio
async def test_a_read_error_that_is_not_an_outage_fails_the_score():
    """A missing table, a permission or a bad column is a defect: served as a substitute it would be
    one for ever (ADR-0044 dec 4)."""
    pool = _FakePool(_FakeConn(raise_on_fetch=True))
    provider = AggregateBaselineProvider(pool)
    with pytest.raises(RuntimeError, match="relation does not exist"):
        await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")


@pytest.mark.parametrize("outage", [
    TimeoutError(), ConnectionResetError(),
    asyncpg.exceptions.ConnectionDoesNotExistError("gone"),
    asyncpg.exceptions.TooManyConnectionsError("full"),
    asyncpg.exceptions.AdminShutdownError("shutting down"),
    asyncpg.exceptions.QueryCanceledError("statement timeout"),
])
@pytest.mark.asyncio
async def test_an_outage_answers_none(outage):
    # The outage ADR-0024's per-call fallback bounds (ADR-0044 dec 3).
    provider = AggregateBaselineProvider(_FakePool(_FakeConn(raise_on_fetch=outage)))
    assert await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min") is None


@pytest.mark.asyncio
async def test_an_equipment_without_the_sensor_is_refused():
    """No sensor row: the equipment does not exist in this tenant, or has no such sensor. The
    caller's defect, refused, not an unavailable aggregate (ADR-0044 dec 1)."""
    pool = _FakePool(_FakeConn(row=None))
    provider = AggregateBaselineProvider(pool)
    with pytest.raises(UnknownBaselineInput, match="has no sensor 'pressure'"):
        await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    assert len(provider._cache) == 0


@pytest.mark.asyncio
async def test_a_known_sensor_with_no_window_yet_is_none():
    pool = _FakePool(_FakeConn(row={"sensor_id": "s", "avg_value": None, "stddev_value": None}))
    provider = AggregateBaselineProvider(pool)
    assert await provider.compute_rolling_mean(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min") is None


@pytest.mark.parametrize("granularity, at, stored", [
    # closed(t) = floor((t - lateness) / width) - 1, from the window contract (ADR-0023 dec 9); the
    # aggregation job stores that window's row at its end: 12:07-12:08 at 12:08, 10:00-11:00 at 11:00.
    ("1min", "2026-11-09T12:10:30+00:00", "2026-11-09T12:08:00+00:00"),
    ("1hour", "2026-11-09T12:10:30+00:00", "2026-11-09T11:00:00+00:00"),
])
@pytest.mark.asyncio
async def test_as_of_reads_the_window_written_by_that_instant(granularity, at, stored):
    from datetime import datetime
    pool = _FakePool(_FakeConn(row={"sensor_id": "s", "avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool, cache_ttl_seconds=60.0)
    await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", granularity,
                                    as_of=datetime.fromisoformat(at))
    assert pool.conn.args[-1][2] == datetime.fromisoformat(stored)
    assert "a.time <= $3::timestamptz" in pool.conn.fetched[-1]
    # A past window is not cached, so a drift pass cannot evict the live entries; live is read live.
    await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", granularity,
                                    as_of=datetime.fromisoformat(at))
    assert pool.acquire_count == 2 and len(provider._cache) == 0
    await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", granularity)
    assert pool.conn.args[-1][2] is None and len(provider._cache) == 1


@pytest.mark.asyncio
async def test_as_of_needs_an_aware_time():
    from datetime import datetime
    provider = AggregateBaselineProvider(_FakePool(_FakeConn(row={"avg_value": 1.0, "stddev_value": 0.0})))
    with pytest.raises(ValueError, match="aware"):
        await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min",
                                        as_of=datetime(2026, 11, 9, 12, 0))


# --------------------------------------------------------------------------- tenant path + cache bound

@pytest.mark.asyncio
async def test_provider_sets_the_tenant_path_transaction_locally():
    """ADR-0003 dec 6: a session-scoped SET would leave this tenant's path on the pooled connection
    for whoever borrows it next. It must be SET LOCAL (set_config(..., true)) inside a transaction."""
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    (sql, args, in_tx), = pool.conn.executed
    assert "set_config('search_path', $1, true)" in sql
    assert args[0].startswith("tenant_")
    assert in_tx, "the path must be set inside the transaction that scopes it"
    assert not any("SET search_path" in s for s, _, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_the_cache_is_bounded():
    """The keys come from the request: a caller naming a fresh equipment on every call must not grow
    the process's memory without limit."""
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool, cache_ttl_seconds=60.0, cache_max_entries=8)
    import uuid as _uuid
    for _ in range(50):
        await provider.compute_baseline(COMPANY_ID, str(_uuid.uuid4()), "pressure", "1min")
    assert len(provider._cache) == 8


@pytest.mark.asyncio
async def test_the_cache_evicts_the_least_recently_used():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool, cache_ttl_seconds=60.0, cache_max_entries=2)
    a, b, c = (f"550e8400-e29b-41d4-a716-44665544010{i}" for i in (1, 2, 3))
    await provider.compute_baseline(COMPANY_ID, a, "s", "1min")
    await provider.compute_baseline(COMPANY_ID, b, "s", "1min")
    await provider.compute_baseline(COMPANY_ID, a, "s", "1min")   # a is now the most recent
    await provider.compute_baseline(COMPANY_ID, c, "s", "1min")   # evicts b, not a
    reads = pool.acquire_count
    await provider.compute_baseline(COMPANY_ID, a, "s", "1min")
    assert pool.acquire_count == reads, "a was evicted although b was the least recently used"


@pytest.mark.asyncio
async def test_the_cache_is_keyed_by_tenant():
    """Two tenants naming the same equipment id are two baselines, read from two schemas."""
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool, cache_ttl_seconds=60.0)
    other = "660e8400-e29b-41d4-a716-446655440000"
    await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min")
    await provider.compute_baseline(other, EQUIPMENT_ID, "pressure", "1min")
    assert pool.acquire_count == 2
    paths = [args[0] for _, args, _ in pool.conn.executed]
    assert len(set(paths)) == 2


@pytest.mark.asyncio
async def test_a_value_that_is_not_an_equipment_id_is_neither_queried_nor_cached():
    pool = _FakePool(_FakeConn(row={"avg_value": 70.0, "stddev_value": 1.5}))
    provider = AggregateBaselineProvider(pool)
    with pytest.raises(ValueError):
        await provider.compute_baseline(COMPANY_ID, "'; drop table x; --", "pressure", "1min")
    assert pool.acquire_count == 0
    assert len(provider._cache) == 0



class _UnreachablePool:
    def acquire(self):
        raise ConnectionRefusedError("database down")


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_reached_answers_none():
    # The outage bound ADR-0024 keeps: a refused connection is an unavailable baseline (ADR-0044 dec 3).
    provider = AggregateBaselineProvider(_UnreachablePool())
    assert await provider.compute_baseline(COMPANY_ID, EQUIPMENT_ID, "pressure", "1min") is None
