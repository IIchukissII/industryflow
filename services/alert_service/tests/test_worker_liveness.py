# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker process must not outlive its loops, and its health check must see a dead loop.

Before: main gathered the loops with return_exceptions=True, so a consumer loop that ended left the
other loops running and the process up; the health check only asked whether PID 1 was python.
"""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import healthcheck  # noqa: E402
from main import wait_for_first_exit  # noqa: E402


async def _forever():
    await asyncio.Event().wait()


async def _ends():
    return None


async def _raises():
    raise RuntimeError("consumer died")


def _supervise(*coros, running=True):
    async def go():
        tasks = {asyncio.create_task(c): f"loop{i}" for i, c in enumerate(coros)}
        # Bounded: a supervisor that waits on the surviving loops would otherwise hang forever.
        await asyncio.wait_for(wait_for_first_exit(tasks, lambda: running), timeout=5)
        return tasks
    return asyncio.run(go())


def test_a_loop_that_raises_fails_the_service():
    with pytest.raises(RuntimeError, match="loop1 ended unexpectedly.*consumer died"):
        _supervise(_forever(), _raises())


def test_a_loop_that_returns_while_running_fails_the_service():
    with pytest.raises(RuntimeError, match="loop0 ended unexpectedly"):
        _supervise(_ends(), _forever())


def test_the_surviving_loops_are_cancelled():
    async def go():
        survivor = asyncio.create_task(_forever())
        tasks = {survivor: "survivor", asyncio.create_task(_raises()): "dead"}
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(wait_for_first_exit(tasks, lambda: True), timeout=5)
        return survivor
    assert asyncio.run(go()).cancelled()


def test_loops_ending_on_shutdown_are_not_a_failure():
    _supervise(_ends(), _forever(), running=False)


def test_health_check_fails_on_a_stale_or_missing_heartbeat(tmp_path, monkeypatch):
    hb = tmp_path / "hb"
    monkeypatch.setattr(healthcheck.config, "HEARTBEAT_FILE", str(hb))
    monkeypatch.setattr(healthcheck.config, "HEARTBEAT_MAX_AGE_SECONDS", 120.0)
    assert healthcheck.main() == 1          # never touched: the loop never started

    hb.touch()
    assert healthcheck.main() == 0

    old = time.time() - 300
    os.utime(hb, (old, old))
    assert healthcheck.main() == 1          # the loop stopped polling


def test_health_check_fails_when_any_member_s_heartbeat_is_stale(tmp_path, monkeypatch):
    """Each group member touches its own file (ADR-0005 dec 7): a member that stopped consuming leaves its
    partitions unread, and the check sees it though the others are fresh."""
    hb = tmp_path / "hb"
    monkeypatch.setattr(healthcheck.config, "HEARTBEAT_FILE", str(hb))
    monkeypatch.setattr(healthcheck.config, "HEARTBEAT_MAX_AGE_SECONDS", 120.0)
    monkeypatch.setattr(healthcheck.config, "ALERT_DETECTOR_WORKERS", 3)
    files = [healthcheck.member_heartbeat(str(hb), m) for m in range(3)]
    assert len(set(files)) == 3
    for f in files[:2]:
        open(f, "a").close()
    assert healthcheck.main() == 1          # the third member never started
    open(files[2], "a").close()
    assert healthcheck.main() == 0
    old = time.time() - 300
    os.utime(files[1], (old, old))
    assert healthcheck.main() == 1          # the second stopped polling


class _Member:
    def __init__(self, alive=True):
        self.name, self.exitcode, self.alive = "member-1", None, alive

    def is_alive(self):
        return self.alive


def test_the_first_member_stops_when_another_exits():
    """A member that exits leaves its partitions to a rebalance among fewer members than the evaluation
    chose: the first member's loops end, and the worker is restarted whole."""
    from main import watch_members
    member = _Member()

    async def go():
        task = asyncio.create_task(watch_members([member], interval=0.01))
        await asyncio.sleep(0.05)
        assert not task.done()
        member.alive, member.exitcode = False, 1
        await asyncio.wait_for(task, timeout=5)

    with pytest.raises(RuntimeError, match="member-1 exited with 1"):
        asyncio.run(go())


def test_a_member_stops_when_the_first_exits(monkeypatch):
    from main import watch_members
    import main
    monkeypatch.setattr(main.os, "getppid", lambda: 1)  # re-parented: the first member is gone
    with pytest.raises(RuntimeError, match="the first member exited"):
        asyncio.run(asyncio.wait_for(watch_members([], parent=4242, interval=0.01), timeout=5))


def test_no_members_is_refused():
    from main import serve
    assert serve(0) == 1
