# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ingest path's bound on the readings it holds at once (ADR-0052 dec 1, 2, 4; ADR-0054 dec 1).

A device write beyond the process's share is refused at once with 503 and a Retry-After, counted apart
from the tenants' caps, and never queued; the paths that are not the device write answer whatever the
load; a freed place admits the next reading.
"""
import asyncio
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
    import main
    [mw] = [m for m in main.app.user_middleware if m.cls is admission.Admission]
    assert mw.kwargs["share"] == int(os.environ["INGESTION_IN_FLIGHT_PER_PROCESS"])
    assert mw.kwargs["retry_after"] == int(os.environ["INGESTION_RETRY_AFTER_SECONDS"])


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
