# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ingest path's bound on the readings it holds at once (ADR-0052 dec 1, 2, 4; ADR-0054 dec 1).

A device write beyond the process's share is refused at once with 503 and a Retry-After, counted apart
from the tenants' caps, and never queued; the paths that are not the device write answer whatever the
load; a freed place admits the next reading.
"""
import asyncio
import json
import time
import os

import httpx
import pytest

import admission
import config


def _held_app(release: asyncio.Event, entered: list):
    """An inner app that holds each request until ``release`` is set."""
    async def app(scope, receive, send):
        entered.append(scope["path"])
        await release.wait()
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
    return app


def _refused() -> float:
    return admission.REFUSED._value.get()


async def _until(cond):
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


def test_a_reading_beyond_the_share_is_refused_at_once_with_a_retry_interval():
    async def run():
        release, entered = asyncio.Event(), []
        app = admission.Admission(_held_app(release, entered), share=2, retry_after=7)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            held = [asyncio.create_task(c.post("/ingest", json={})) for _ in range(2)]
            await _until(lambda: len(entered) == 2)
            before = _refused()
            refused = await asyncio.wait_for(c.post("/ingest", json={}), 1)
            assert refused.status_code == 503
            assert refused.headers["retry-after"] == "7"
            assert "capacity" in refused.json()["detail"]
            assert _refused() == before + 1
            assert len(entered) == 2, "the refused reading reached the service"
            release.set()
            assert [r.status_code for r in await asyncio.gather(*held)] == [202, 202]
            # The places are free again: the next reading is admitted.
            assert (await c.post("/ingest", json={})).status_code == 202
    asyncio.run(run())


def test_only_the_device_write_is_bounded():
    async def run():
        release, entered = asyncio.Event(), []
        app = admission.Admission(_held_app(release, entered), share=1, retry_after=1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            held = asyncio.create_task(c.post("/ingest", json={}))
            await _until(lambda: len(entered) == 1)
            others = [asyncio.create_task(c.get(p)) for p in ("/health", "/stats", "/metrics")]
            await _until(lambda: len(entered) == 4)
            release.set()
            await held
            assert [r.status_code for r in await asyncio.gather(*others)] == [202, 202, 202]
    asyncio.run(run())


def test_a_failed_reading_frees_its_place():
    async def run():
        async def failing(scope, receive, send):
            raise RuntimeError("boom")
        app = admission.Admission(failing, share=1, retry_after=1)
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await app({"type": "http", "method": "POST", "path": "/ingest"}, None, None)
        assert app.in_flight == 0
    asyncio.run(run())


def test_the_service_holds_its_derived_share():
    """Each process holds its share of the one bound (ADR-0052 dec 5), and the retry interval the evaluation
    chose (ADR-0052 dec 7)."""
    import main
    [mw] = [m for m in main.app.user_middleware if m.cls is admission.Admission]
    assert mw.kwargs["share"] == int(os.environ["INGESTION_IN_FLIGHT_PER_PROCESS"])
    assert mw.kwargs["retry_after"] == int(os.environ["INGESTION_RETRY_AFTER_SECONDS"])
    assert mw.kwargs["processes"] == main.settings.INGESTION_WORKERS
    assert mw.kwargs["control"] == main.settings.INGESTION_IN_FLIGHT_CONTROL


def test_a_controlled_bound_in_force_refuses_past_it(tmp_path):
    """The admission bound is an input written as a file beside the service, which it only reads (ADR-0055 dec 1,
    5)."""
    path = tmp_path / "admission.json"
    path.write_text(json.dumps({"value": 1, "until": time.time() + 60}))
    release, entered = asyncio.Event(), []
    app = admission.Admission(_held_app(release, entered), share=5, retry_after=1, processes=1, control=str(path))

    async def run():
        statuses = []

        async def send(m):
            if m["type"] == "http.response.start":
                statuses.append(m["status"])
        scope = {"type": "http", "method": "POST", "path": "/ingest"}
        first = asyncio.create_task(app(scope, None, send))
        await _until(lambda: entered)
        await app(scope, None, send)
        release.set()
        await first
        return statuses
    assert asyncio.run(run()) == [503, 202]


@pytest.mark.parametrize("value", ["", "0", "-1", "two"])
def test_an_unusable_process_count_stops_the_service(monkeypatch, value):
    monkeypatch.setenv("INGESTION_WORKERS", value)
    with pytest.raises(RuntimeError, match="INGESTION_WORKERS"):
        config.Settings()


@pytest.mark.parametrize("value", ["", "0", "-3", "many"])
def test_a_missing_or_unusable_share_stops_the_service(monkeypatch, value):
    monkeypatch.setenv("INGESTION_IN_FLIGHT_PER_PROCESS", value)
    with pytest.raises(RuntimeError, match="INGESTION_IN_FLIGHT_PER_PROCESS"):
        config.Settings()


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "soon"])
def test_a_missing_or_unusable_retry_interval_stops_the_service(monkeypatch, value):
    monkeypatch.setenv("INGESTION_RETRY_AFTER_SECONDS", value)
    with pytest.raises(RuntimeError, match="INGESTION_RETRY_AFTER_SECONDS"):
        config.Settings()


def test_the_readings_in_flight_and_the_bound_are_metrics():
    async def run():
        release, entered = asyncio.Event(), []
        app = admission.Admission(_held_app(release, entered), share=3, retry_after=1)
        assert admission.BOUND._value.get() == 3
        before = admission.IN_FLIGHT._value.get()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://edge") as client:
            held = [asyncio.create_task(client.post("/ingest", content=b"{}")) for _ in range(2)]
            await _until(lambda: len(entered) == 2)
            assert admission.IN_FLIGHT._value.get() == before + 2
            release.set()
            await asyncio.gather(*held)
        assert admission.IN_FLIGHT._value.get() == before
    asyncio.run(run())


def test_a_dead_processs_live_gauges_are_forgotten(tmp_path, monkeypatch):
    import subprocess
    import sys

    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True,
                          text=True, check=True).stdout.strip()
    (tmp_path / f"gauge_livesum_{dead}.db").write_bytes(b"")
    (tmp_path / f"gauge_livesum_{os.getpid()}.db").write_bytes(b"")
    (tmp_path / f"counter_{dead}.db").write_bytes(b"")
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    admission.forget_dead_processes()
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"counter_{dead}.db", f"gauge_livesum_{os.getpid()}.db"]


def test_a_dead_processs_files_already_gone_do_not_stop_a_start(tmp_path, monkeypatch):
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    (tmp_path / "gauge_livesum_notapid.db").write_bytes(b"")
    calls = []
    real = os.remove

    def gone(path):
        calls.append(path)
        real(path)
        raise FileNotFoundError(path)
    monkeypatch.setattr(os, "remove", gone)
    import subprocess
    import sys
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True,
                          text=True, check=True).stdout.strip()
    (tmp_path / f"gauge_livesum_{dead}.db").write_bytes(b"")
    admission.forget_dead_processes()
    assert len(calls) == 1


def test_a_starting_worker_holds_no_reading_in_flight():
    admission.IN_FLIGHT.set(7)
    admission.Admission(None, share=2, retry_after=1)
    assert admission.IN_FLIGHT._value.get() == 0


# The bound as a controller's input (ADR-0054 dec 2, 3, 5, 7; ADR-0055 dec 2-4)

class _Clocks:
    def __init__(self):
        self.t, self.m = 1000.0, 0.0


def _share(tmp_path, evaluated=100, processes=4):
    from admission import Share
    c = _Clocks()
    path = tmp_path / "admission.json"
    return Share(evaluated, processes, str(path), clock=lambda: c.t, monotonic=lambda: c.m), path, c


def test_the_controlled_bound_is_shared_over_the_processes_never_above_the_evaluated_share(tmp_path):
    s, path, c = _share(tmp_path)
    assert s.current() == 100                                   # no file: the evaluated share
    path.write_text(json.dumps({"value": 200, "until": 1100}))
    c.m += 1
    assert s.current() == 50                                    # 200 over 4 processes
    path.write_text(json.dumps({"value": 197, "until": 1100}))
    c.m += 1
    assert s.current() == 50                                    # rounded up, as the evaluation rounds it
    path.write_text(json.dumps({"value": 10_000, "until": 1100}))
    c.m += 1
    assert s.current() == 100                                   # never above the evaluated share
    path.write_text(json.dumps({"value": 1, "until": 1100}))
    c.m += 1
    assert s.current() == 1                                     # at least 1
    path.write_text(json.dumps({"value": 1, "until": None}))
    c.m += 1
    assert s.current() == 100                                   # no end: a return, never a value held forever


def test_the_controlled_bound_lapses_at_its_end_and_on_a_file_out_of_form(tmp_path):
    """Past its end or out of form, the bound returns to the evaluated one (ADR-0055 dec 3), so a controller that
    stops leaves the deployment at its evaluated allotment (ADR-0054 dec 4)."""
    s, path, c = _share(tmp_path)
    path.write_text(json.dumps({"value": 200, "until": 1100}))
    assert s.current() == 50
    path.write_text(json.dumps({"value": 200, "until": 1000 + admission.MAX_HOLD_S + 1}))
    c.m += 1
    assert s.current() == 100                                   # held longer than a controller renews: refused
    path.write_text(json.dumps({"value": 200, "until": 1100}))
    c.m += 1
    assert s.current() == 50
    for body in ('{"value": "x", "until": 1100}', '{"value": 200}x', '[200]', '{"value": true, "until": 1100}',
                 '{"value": 200, "until": "soon"}', '{"value": NaN, "until": 1100}', '{"value": 200}',
                 '{"value": 200, "until": null}', '{"value": 200, "until": Infinity}', '{"value": 200, "until": NaN}',
                 '{"value": 0, "until": 1100}', '{"value": -5, "until": 1100}', '{"value": 200, "until": 1e300}'):
        path.write_text(json.dumps({"value": 200, "until": 1100}))
        c.m += 1
        assert s.current() == 50
        path.write_text(body)
        c.m += 1
        assert s.current() == 100, body
    path.write_text(json.dumps({"value": 200, "until": 1100}))
    c.m += 1
    assert s.current() == 50
    c.t, c.m = 1100.0, c.m + 1
    assert s.current() == 100                                   # past its end: the evaluated share
    path.unlink()
    c.m += 1
    assert s.current() == 100


def test_the_control_file_is_read_at_most_once_a_second(tmp_path):
    s, path, c = _share(tmp_path)
    path.write_text(json.dumps({"value": 200, "until": 1100}))
    assert s.current() == 50
    path.write_text(json.dumps({"value": 40, "until": 1100}))
    c.m += 0.5
    assert s.current() == 50
    c.m += 0.5
    assert s.current() == 10


def test_without_a_control_file_the_evaluated_share_holds(tmp_path):
    from admission import Share
    s = Share(100, 4, None)
    assert s.current() == 100


def test_the_bound_gauge_shows_a_lapse_on_a_scrape_with_no_readings_arriving(tmp_path):
    path = tmp_path / "admission.json"
    path.write_text(json.dumps({"value": 2, "until": time.time() + 60}))
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["path"])
    app = admission.Admission(inner, share=5, retry_after=1, processes=1, control=str(path))
    scrape = {"type": "http", "method": "GET", "path": "/metrics"}
    asyncio.run(app(scrape, None, None))
    assert app.share.value == 2
    path.unlink()
    app.share.checked -= 1
    asyncio.run(app(scrape, None, None))
    assert app.share.value == 5 and seen == ["/metrics", "/metrics"]
