# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The readings topic's partitions and the worker's group members against a real Kafka broker
(ADR-0005 dec 7, 8; ADR-0026 dec 11).

test_topic_partitions.py decides against a broker held in memory; here topic_partitions.Kafka reads and
changes the platform's broker image:

- a topic that does not exist is created with a partition per member, at the broker's replication;
- a raise waits while a reader of the topic has not committed what it holds, and is refused past its
  bound; once the reader has, and nothing more is written, the topic is raised;
- the group's members each own whole partitions, and one sensor's readings, keyed by it, all reach the
  member that owns its partition, in the order they were written.

Needs a broker at IF_TEST_KAFKA_BOOTSTRAP (default localhost:9092). It skips when none answers;
IF_REQUIRE_REAL_KAFKA=1, set by the CI job that starts the broker, turns that skip into a failure.
"""
import asyncio
import os
import sys
import time
import uuid

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "worker"))
sys.path.insert(0, os.path.join(HERE, ".."))

import topic_partitions as tp  # noqa: E402

pytestmark = pytest.mark.integration

BOOTSTRAP_ENV = "IF_TEST_KAFKA_BOOTSTRAP"
REQUIRE_ENV = "IF_REQUIRE_REAL_KAFKA"
BOOTSTRAP = os.environ.get(BOOTSTRAP_ENV) or "localhost:9092"
DEADLINE_S = 90


async def _broker_answers():
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP, request_timeout_ms=5000)
    try:
        await asyncio.wait_for(admin.start(), 15)
        await admin.list_topics()
        return True
    except Exception:
        return False
    finally:
        await admin.close()


@pytest.fixture(scope="module", autouse=True)
def broker():
    if not asyncio.run(_broker_answers()):
        if os.environ.get(REQUIRE_ENV) == "1":
            pytest.fail(f"{REQUIRE_ENV}=1 but no Kafka broker answers at {BOOTSTRAP}")
        pytest.skip(f"no Kafka broker at {BOOTSTRAP}")


@pytest.fixture
def topic():
    """A topic name of the test's own, deleted after it."""
    name = f"if-partitions-it-{uuid.uuid4().hex[:12]}"
    yield name

    async def delete():
        admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
        await admin.start()
        try:
            await admin.delete_topics([name])
        except Exception:  # noqa: BLE001 - a test that failed before creating it
            pass
        finally:
            await admin.close()
    asyncio.run(delete())


async def _produce(topic, readings):
    """``readings``: (sensor, sequence) pairs, each keyed by its sensor as the ingestion service keys them."""
    producer = AIOKafkaProducer(bootstrap_servers=BOOTSTRAP, acks="all", enable_idempotence=True)
    await producer.start()
    try:
        for sensor, seq in readings:
            await producer.send_and_wait(topic, f"{sensor}:{seq}".encode(), key=sensor.encode())
    finally:
        await producer.stop()


async def _consume_all(topic, group, count):
    """Read and commit ``count`` readings as one member of ``group``."""
    consumer = AIOKafkaConsumer(topic, bootstrap_servers=BOOTSTRAP, group_id=group,
                                auto_offset_reset="earliest", enable_auto_commit=False)
    await consumer.start()
    try:
        seen, deadline = 0, time.monotonic() + DEADLINE_S
        while seen < count and time.monotonic() < deadline:
            data = await consumer.getmany(timeout_ms=1000)
            seen += sum(len(v) for v in data.values())
            if data:
                await consumer.commit()
        assert seen == count
    finally:
        await consumer.stop()


def test_a_new_topic_is_created_with_a_partition_per_member(topic):
    async def go():
        async with tp.Kafka(BOOTSTRAP) as kafka:
            assert await tp.ensure(kafka, topic, 3, f"{topic}-group")
            assert await kafka.partitions(topic) == 3
            assert not await tp.due(kafka, topic, 3)
            assert await tp.due(kafka, topic, 4)
    asyncio.run(go())


def test_a_raise_waits_for_every_reader_and_then_raises(topic):
    group = f"{topic}-group"

    async def go():
        async with tp.Kafka(BOOTSTRAP) as kafka:
            await kafka.create(topic, 1)
            await _produce(topic, [("s1", i) for i in range(20)])
            # The worker's group has committed nothing of the 20: the raise is refused at its bound.
            assert not await tp.ensure(kafka, topic, 2, group, drain_seconds=4, still_seconds=1)
            assert await kafka.partitions(topic) == 1
            assert tp.behind(*await kafka.offsets(topic, 1), await kafka.readers(topic, group)) == {group: 20}
            # Drained: the group committed all 20 and nothing more is written. Another group with a live
            # member, reading another topic, is described beside it and holds nothing back.
            await _consume_all(topic, group, 20)
            other = AIOKafkaConsumer(f"{topic}-other", bootstrap_servers=BOOTSTRAP, group_id=f"{topic}-other",
                                     enable_auto_commit=False)
            await kafka.create(f"{topic}-other", 1)
            await other.start()
            try:
                deadline = time.monotonic() + DEADLINE_S
                while not other.assignment() and time.monotonic() < deadline:
                    await other.getmany(timeout_ms=500)
                assert other.assignment(), "the other group's member never joined"
                assert await tp.ensure(kafka, topic, 2, group, drain_seconds=30, still_seconds=2)
            finally:
                await other.stop()
                await kafka.admin.delete_topics([f"{topic}-other"])
            assert await kafka.partitions(topic) == 2
    asyncio.run(go())


def test_members_own_whole_partitions_and_a_sensor_stays_in_one(topic):
    group = f"{topic}-group"
    sensors = [f"sensor-{i}" for i in range(8)]

    async def member(seen):
        consumer = AIOKafkaConsumer(topic, bootstrap_servers=BOOTSTRAP, group_id=group,
                                    auto_offset_reset="earliest", enable_auto_commit=False)
        await consumer.start()
        try:
            deadline = time.monotonic() + DEADLINE_S
            while time.monotonic() < deadline and sum(len(v) for v in seen["all"].values()) < 8 * 25:
                for part, messages in (await consumer.getmany(timeout_ms=500)).items():
                    for m in messages:
                        sensor, seq = m.value.decode().split(":")
                        seen["mine"].setdefault(sensor, []).append(int(seq))
                        seen["all"].setdefault(sensor, []).append(int(seq))
                        seen["parts"].add(part.partition)
                await consumer.commit()
            seen["assigned"] = {p.partition for p in consumer.assignment()}
        finally:
            await consumer.stop()

    async def go():
        async with tp.Kafka(BOOTSTRAP) as kafka:
            assert await tp.ensure(kafka, topic, 2, group)
        everything = {}
        a = {"mine": {}, "all": everything, "parts": set()}
        b = {"mine": {}, "all": everything, "parts": set()}
        members = [asyncio.create_task(member(a)), asyncio.create_task(member(b))]
        await asyncio.sleep(8)  # both join (the broker delays a new group's first assignment) before the readings arrive
        await _produce(topic, [(s, i) for i in range(25) for s in sensors])
        await asyncio.gather(*members)
        return a, b, everything

    a, b, everything = asyncio.run(go())
    assert {s: sorted(v) for s, v in everything.items()} == {s: list(range(25)) for s in sensors}
    assert a["assigned"] and b["assigned"] and not a["assigned"] & b["assigned"], "each member owns its own"
    for s in sensors:
        owners = [m for m in (a, b) if s in m["mine"]]
        assert len(owners) == 1, f"{s} was handled by both members"
        assert owners[0]["mine"][s] == list(range(25)), f"{s} out of order"
