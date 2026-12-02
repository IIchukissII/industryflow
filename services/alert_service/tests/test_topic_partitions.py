# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The readings topic's partitions (ADR-0005 dec 8), decided against a broker held in memory: created with
the members' count, left alone when it holds them, raised only drained, never lowered. The broker's own
answers are proven in test_topic_partitions_integration.py."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import topic_partitions as tp  # noqa: E402

OWN = "alert-detector"


class Broker:
    """A topic's partition count, its offsets and its readers' commits, as the job reads them; ``ingest``
    readings arrive on partition 0 at each read of the offsets while it runs."""

    def __init__(self, partitions=None, end=None, committed=None, ingest=0, raced=None):
        self.raced = raced
        self.count = partitions
        self.end = dict(end or ({p: 0 for p in range(partitions)} if partitions else {}))
        self.committed = committed if committed is not None else {OWN: dict(self.end)}
        self.ingest = ingest
        self.created = self.raised = None

    async def partitions(self, topic):
        return self.count

    async def create(self, topic, count):
        if self.raced is not None:  # another client created it first, with its own count
            self.count = self.raced
            self.end = {p: 0 for p in range(self.raced)}
            self.committed = {OWN: dict(self.end)}
            return False
        self.created, self.count = count, count
        return True

    async def raise_to(self, topic, count):
        assert count > self.count, "a count is never lowered"
        self.raised, self.count = count, count

    async def offsets(self, topic, count):
        self.end[0] += self.ingest
        return {p: 0 for p in self.end}, dict(self.end)

    async def readers(self, topic, own):
        return {g: dict(c) for g, c in self.committed.items()}


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


def _ensure(broker, least, **kw):
    clock = Clock()
    ok = asyncio.run(tp.ensure(broker, "readings", least, OWN, clock=clock, sleep=clock.sleep, **kw))
    return ok, clock.t


def test_a_new_topic_is_created_with_a_partition_per_member():
    b = Broker(None)
    assert _ensure(b, 3)[0]
    assert b.created == 3 and b.raised is None


def test_a_topic_created_meanwhile_with_fewer_is_raised_drained():
    b = Broker(None, raced=1)
    ok, waited = _ensure(b, 3)
    assert ok and b.created is None and b.raised == 3
    assert waited >= tp.STILL_SECONDS, "a topic another client created was raised without a drain"


def test_a_topic_holding_the_members_is_left_alone():
    b = Broker(4, end={p: 10 for p in range(4)})
    assert _ensure(b, 3)[0]
    assert b.created is None and b.raised is None


def test_a_drained_topic_is_raised_once_its_ends_stay_put():
    b = Broker(1, end={0: 50}, committed={OWN: {0: 50}})
    ok, waited = _ensure(b, 3)
    assert ok and b.raised == 3
    assert waited >= tp.STILL_SECONDS, "raised before the end offsets were seen to stay put"


def test_a_topic_still_written_is_not_raised():
    b = Broker(1, end={0: 50}, committed={OWN: {0: 50}}, ingest=5)
    ok, _ = _ensure(b, 3, drain_seconds=60)
    assert not ok and b.raised is None


def test_a_reader_behind_holds_the_raise():
    b = Broker(1, end={0: 50}, committed={OWN: {0: 50}, "other": {0: 49}})
    ok, _ = _ensure(b, 2, drain_seconds=60)
    assert not ok and b.raised is None


def test_a_group_that_never_committed_counts_from_the_first_offset():
    assert tp.behind({0: 0, 1: 0}, {0: 5, 1: 0}, {OWN: {}}) == {OWN: 5}
    # A partition whose earliest readings expired counts from what remains.
    assert tp.behind({0: 40}, {0: 50}, {OWN: {0: 10}}) == {OWN: 10}


def test_due_is_a_raise_only_for_a_topic_that_exists_short():
    assert asyncio.run(tp.due(Broker(1), "readings", 2))
    assert not asyncio.run(tp.due(Broker(2), "readings", 2))
    assert not asyncio.run(tp.due(Broker(None), "readings", 2)), "a new topic is created, not raised"


def test_ready_waits_for_the_count():
    b = Broker(1)
    sleeps = []

    async def sleep(s):
        sleeps.append(s)
        b.count = 3

    asyncio.run(tp.ready(b, "readings", 3, sleep=sleep))
    assert sleeps, "ready returned before the topic held the members' partitions"


def test_the_members_are_the_worker_s_processes(monkeypatch):
    """The count the job holds the topic to is the worker's members, its processes."""
    seen = {}

    async def ensure(kafka, topic, least, own, **_):
        seen["least"] = least
        return True

    class Fake:
        def __init__(self, _):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

    monkeypatch.setattr(tp, "Kafka", Fake)
    monkeypatch.setattr(tp, "ensure", ensure)
    for name, value in {"KAFKA_BOOTSTRAP_SERVERS": "k:9092", "KAFKA_TOPIC_SENSOR_DATA": "readings",
                        "KAFKA_GROUP_ID": OWN, "ALERT_DETECTOR_WORKERS": 3}.items():
        monkeypatch.setattr(tp.config, name, value)
    assert asyncio.run(tp.main(["topic_partitions.py"])) == 0
    assert seen["least"] == 3


@pytest.mark.parametrize("workers", [0, -1])
def test_no_members_is_refused(monkeypatch, workers):
    monkeypatch.setattr(tp.config, "ALERT_DETECTOR_WORKERS", workers)
    monkeypatch.setattr(tp.config, "KAFKA_BOOTSTRAP_SERVERS", "k:9092")
    monkeypatch.setattr(tp.config, "KAFKA_TOPIC_SENSOR_DATA", "readings")
    monkeypatch.setattr(tp.config, "KAFKA_GROUP_ID", OWN)
    assert asyncio.run(tp.main(["topic_partitions.py"])) == 2
