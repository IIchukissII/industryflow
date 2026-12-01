# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ingest path's bound on the readings it holds at once (ADR-0052 dec 1, 2, 4).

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
