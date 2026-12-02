# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The readings topic's partitions (ADR-0005 dec 8): at least as many as the members the alert worker runs
(ALERT_DETECTOR_WORKERS, the worker's one replica's processes), so each member owns whole partitions and one
sensor's readings stay in one.

    python topic_partitions.py           the topic created with them, or raised to them once drained
    python topic_partitions.py --due     prints "raise" when the topic holds fewer, else "none"
    python topic_partitions.py --ready   waits until the topic holds them (a pod's init container)

A topic that does not exist yet is created with the count: nothing is in it to reorder. One that holds
fewer is raised only drained: ingest paused, so its end offsets stay put, and every consumer group
reading it (the worker's own, and any other with members) committed up to them. A raise sends a sensor's
later readings to another partition than its earlier ones; drained, none of its earlier ones is still to
be handled. Pausing ingest is the deployment's step (scripts/box-deploy.sh, the chart's pre-upgrade
hook); this waits for the drain it leads to, at most DRAIN_SECONDS, and refuses past it. A count is never
lowered: Kafka cannot, and a deployment that shrinks keeps it.

The broker's own replication factor (default.replication.factor) is the topic's, as auto-creation would
give it.
"""
import asyncio
import logging
import sys
import time

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient, NewPartitions, NewTopic
from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType

from config import config

logger = logging.getLogger("topic_partitions")

# How long a raise waits for the drain the paused ingest leads to, and how long the end offsets must
# stay put to count as paused.
DRAIN_SECONDS = 900.0
STILL_SECONDS = 15.0
POLL_SECONDS = 1.0
TOPIC_ALREADY_EXISTS = 36  # Kafka's error code


class Kafka:
    """The broker, as this job reads and changes it."""

    def __init__(self, bootstrap: str):
        self.admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
        self.consumer = AIOKafkaConsumer(bootstrap_servers=bootstrap, enable_auto_commit=False)

    async def __aenter__(self):
        await self.admin.start()
        await self.consumer.start()
        return self

    async def __aexit__(self, *exc):
        await self.consumer.stop()
        await self.admin.close()

    async def partitions(self, topic: str) -> int | None:
        """The topic's partition count; None when it does not exist. Read from every topic's metadata: a
        request naming the topic lets a broker that auto-creates topics create it, with its default count."""
        for t in await self.admin.describe_topics(None):
            if t["topic"] == topic and t["error_code"] == 0:
                return len(t["partitions"])
        return None

    async def replication(self) -> int:
        cluster = await self.admin.describe_cluster()
        broker = str(cluster["brokers"][0]["node_id"])
        for response in await self.admin.describe_configs([ConfigResource(ConfigResourceType.BROKER, broker)]):
            for _, _, _, _, entries in response.resources:
                for entry in entries:
                    if entry[0] == "default.replication.factor":
                        return int(entry[1])
        raise RuntimeError("the broker reports no default.replication.factor")

    async def create(self, topic: str, count: int) -> bool:
        """Create the topic; False when it already exists (another client created it meanwhile). The broker
        answers each topic's error in its response, not as an exception."""
        response = await self.admin.create_topics([NewTopic(topic, count, await self.replication())])
        for t in response.topic_errors:
            if t[0] == topic and t[1] == TOPIC_ALREADY_EXISTS:
                return False
            if t[0] == topic and t[1] != 0:
                raise RuntimeError(f"{topic}: the broker refused its creation (error {t[1]})")
        return True

    async def raise_to(self, topic: str, count: int) -> None:
        await self.admin.create_partitions({topic: NewPartitions(count)})

    async def offsets(self, topic: str, count: int) -> tuple[dict, dict]:
        """Each partition's first and end offsets."""
        tps = [TopicPartition(topic, p) for p in range(count)]
        first = await self.consumer.beginning_offsets(tps)
        end = await self.consumer.end_offsets(tps)
        return ({tp.partition: o for tp, o in first.items()}, {tp.partition: o for tp, o in end.items()})

    async def readers(self, topic: str, own: str) -> dict[str, dict[int, int]]:
        """The committed offsets on the topic of each group reading it: the worker's own group whatever
        its state, and every other group that has members."""
        groups = {g[0] for g in await self.admin.list_consumer_groups()}
        active = {own}
        # One group per request: aiokafka 0.15 fails to decode the answer for several groups when one of
        # them has members, and closes the connection.
        for name in sorted(groups):
            for d in await self.admin.describe_consumer_groups([name]):
                # (error_code, group_id, state, protocol_type, protocol, members, ...)
                for group in d.groups:
                    if group[5]:
                        active.add(group[1])
        out = {}
        for group in sorted(active & (groups | {own})):
            committed = await self.admin.list_consumer_group_offsets(group)
            mine = {tp.partition: om.offset for tp, om in committed.items() if tp.topic == topic}
            if mine or group == own:
                out[group] = mine
        return out


def behind(first: dict, end: dict, readers: dict) -> dict[str, int]:
    """Each group's messages not yet committed, of those the topic holds; a partition a group never
    committed counts from its first offset."""
    out = {}
    for group, committed in readers.items():
        lag = sum(max(0, end[p] - max(committed.get(p, first[p]), first[p])) for p in end)
        if lag:
            out[group] = lag
    return out


async def drained(kafka, topic: str, count: int, own: str, clock=time.monotonic, sleep=asyncio.sleep,
                  drain_seconds: float = DRAIN_SECONDS, still_seconds: float = STILL_SECONDS) -> bool:
    """Whether the topic drains within ``drain_seconds``: its end offsets unchanged for ``still_seconds``
    (ingest paused) and every reader committed up to them."""
    deadline = clock() + drain_seconds
    last, since = None, clock()
    while True:
        first, end = await kafka.offsets(topic, count)
        if end != last:
            last, since = end, clock()
        lagging = behind(first, end, await kafka.readers(topic, own))
        if not lagging and clock() - since >= still_seconds:
            return True
        if clock() >= deadline:
            moving = "its end offsets still move (ingest is not paused)" if clock() - since < still_seconds else ""
            logger.error(f"{topic} did not drain in {drain_seconds:.0f} s: "
                         + "; ".join(filter(None, [moving] + [f"{g} {n} behind" for g, n in lagging.items()])))
            return False
        await sleep(POLL_SECONDS)


async def ensure(kafka, topic: str, least: int, own: str, **drain) -> bool:
    """The topic holding at least ``least`` partitions; False when a raise found it not drained."""
    have = await kafka.partitions(topic)
    if have is None:
        if await kafka.create(topic, least):
            logger.info(f"{topic}: created with {least} partitions")
            return True
        have = await kafka.partitions(topic)
        logger.info(f"{topic}: created meanwhile by another client, with {have} partitions")
    if have >= least:
        logger.info(f"{topic}: {have} partitions, at least the {least} members")
        return True
    logger.info(f"{topic}: {have} partitions for {least} members; waiting for it to drain")
    if not await drained(kafka, topic, have, own, **drain):
        return False
    await kafka.raise_to(topic, least)
    logger.info(f"{topic}: raised from {have} to {least} partitions")
    return True


async def due(kafka, topic: str, least: int) -> bool:
    """Whether the topic exists with fewer partitions than ``least``: a raise the upgrade pauses ingest for."""
    have = await kafka.partitions(topic)
    return have is not None and have < least


async def ready(kafka, topic: str, least: int, sleep=asyncio.sleep) -> None:
    """Return once the topic holds at least ``least`` partitions."""
    while True:
        have = await kafka.partitions(topic)
        if have is not None and have >= least:
            return
        logger.info(f"{topic}: {have or 0} partitions of {least}; waiting")
        await sleep(5)


async def main(argv: list[str]) -> int:
    topic, own = config.KAFKA_TOPIC_SENSOR_DATA, config.KAFKA_GROUP_ID
    least = config.ALERT_DETECTOR_WORKERS
    if not (topic and own and config.KAFKA_BOOTSTRAP_SERVERS) or least < 1:
        logger.error("KAFKA_BOOTSTRAP_SERVERS, KAFKA_TOPIC_SENSOR_DATA, KAFKA_GROUP_ID and "
                     "ALERT_DETECTOR_WORKERS (at least 1) are required")
        return 2
    async with Kafka(config.KAFKA_BOOTSTRAP_SERVERS) as kafka:
        if argv[1:] == ["--due"]:
            print("raise" if await due(kafka, topic, least) else "none")
            return 0
        if argv[1:] == ["--ready"]:
            await ready(kafka, topic, least)
            return 0
        if argv[1:]:
            logger.error(f"unknown arguments {argv[1:]}")
            return 2
        return 0 if await ensure(kafka, topic, least, own) else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    sys.exit(asyncio.run(main(sys.argv)))
