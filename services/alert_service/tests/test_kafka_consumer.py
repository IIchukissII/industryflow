# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The alert worker's consumer loop: commit, rewind, dead-letter routing, and loop death (ADR-0005).

The Kafka client is faked at the boundary the loop uses (getmany / commit / committed / seek /
send_and_wait), so these run without a broker. Each scenario is a script of batches; the loop is
stopped when the script runs out.
"""
import asyncio
import json
import os
import sys
from collections import namedtuple
from types import SimpleNamespace

import asyncpg
import pytest
from aiokafka import AIOKafkaProducer, TopicPartition
from aiokafka.errors import CommitFailedError, KafkaError, OutOfOrderSequenceNumber

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kafka_consumer  # noqa: E402
from worker_config import worker_config  # noqa: E402
from errors import MessageValidationError, RulesUnavailable, is_infrastructure_error  # noqa: E402
from kafka_consumer import AlertKafkaConsumer  # noqa: E402
from industryflow_contracts import tenant_status  # noqa: E402

CO = "0b2f503a-6e59-4f4f-b0cd-b82547a20cf2"
SENSOR = "11111111-1111-1111-1111-111111111111"
TP = TopicPartition("sensor-data-raw", 0)
Record = namedtuple("Record", "topic partition offset value")


def _record(offset, payload):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return Record(TP.topic, TP.partition, offset, raw)


def _reading(**over):
    reading = {"company_id": CO, "sensor_id": SENSOR, "value": 1.0}
    reading.update(over)
    return reading


class FakeConsumer:
    def __init__(self, batches, owner):
        self.batches = list(batches)
        self.owner = owner
        self.commits = []
        self.commit_errors = []
        self.committed_offset = None
        self.seeks = []
        self.polls = []

    async def getmany(self, timeout_ms=None, max_records=None):
        self.polls.append(max_records)
        if not self.batches:
            self.owner.running = False
            return {}
        batch = self.batches.pop(0)
        if isinstance(batch, BaseException):
            raise batch
        return {TP: batch}

    async def commit(self, offsets=None):
        if self.commit_errors:
            raise self.commit_errors.pop(0)
        self.commits.append(dict(offsets))
        self.committed_offset = offsets[TP]

    def assignment(self):
        return {TP}

    async def committed(self, tp):
        return self.committed_offset

    def seek(self, tp, offset):
        self.seeks.append(offset)

    async def seek_to_beginning(self, tp):
        self.seeks.append("beginning")


class FakeProducer:
    """Like the worker's producer, which has no serializer: a value that is not bytes is refused."""

    def __init__(self):
        self.sent = []
        self.fail = False

    async def send_and_wait(self, topic, value=None, key=None):
        if not isinstance(value, (bytes, bytearray)):
            raise TypeError(f"the producer sends bytes, got {type(value).__name__}")
        if self.fail:
            raise OSError("broker unavailable")
        self.sent.append((topic, json.loads(value)))


class ScriptedEngine:
    """evaluate() raises the next scripted error (if any), else records the reading."""

    def __init__(self, errors=()):
        self.errors = list(errors)
        self.seen = []

    async def evaluate(self, sensor_data, company_id):
        if self.errors:
            raise self.errors.pop(0)
        self.seen.append(sensor_data)
        return []


@pytest.fixture
def sleeps(monkeypatch):
    delays = []

    async def fake_sleep(delay, *a, **k):
        delays.append(delay)

    monkeypatch.setattr(kafka_consumer.asyncio, "sleep", fake_sleep)
    return delays


def _consumer(batches, engine, tmp_path, **cfg):
    config = worker_config(**{
        "KAFKA_MAX_RETRIES": 3, "KAFKA_RETRY_BACKOFF_SECONDS": 1.0, "KAFKA_MAX_BACKOFF_SECONDS": 30.0,
        "KAFKA_TOPIC_DLQ": "sensor-data-raw.dlq", "HEARTBEAT_FILE": str(tmp_path / "heartbeat"),
        "HEARTBEAT_MAX_AGE_SECONDS": 120.0, **cfg})
    c = AlertKafkaConsumer(config, engine)
    c.consumer = FakeConsumer(batches, c)
    c.producer = FakeProducer()
    c.running = True
    return c


def _run(c):
    asyncio.run(c.consume_messages())


# --- commit ---------------------------------------------------------------------------------------

def test_a_handled_batch_commits_past_its_last_offset(tmp_path, sleeps):
    engine = ScriptedEngine()
    c = _consumer([[_record(5, _reading()), _record(6, _reading())]], engine, tmp_path)
    _run(c)
    assert len(engine.seen) == 2
    assert c.consumer.commits == [{TP: 7}]
    assert c.producer.sent == []


# --- dead-letter routing --------------------------------------------------------------------------

def test_malformed_record_is_dead_lettered_and_the_batch_still_commits(tmp_path, sleeps):
    engine = ScriptedEngine()
    c = _consumer([[_record(0, b"{not json"), _record(1, _reading())]], engine, tmp_path)
    _run(c)
    assert [t for t, _ in c.producer.sent] == ["sensor-data-raw.dlq"]
    dead = c.producer.sent[0][1]
    assert dead["offset"] == 0 and dead["original"] == "{not json" and "JSON" in dead["reason"]
    assert dead["consumer"] == "alert-service-detector"
    assert len(engine.seen) == 1
    assert c.consumer.commits == [{TP: 2}]


def test_reading_without_company_id_is_dead_lettered_not_silently_committed(tmp_path, sleeps):
    engine = ScriptedEngine()
    c = _consumer([[_record(0, {"sensor_id": SENSOR, "value": 1.0})]], engine, tmp_path)
    _run(c)
    assert len(c.producer.sent) == 1
    assert "company_id" in c.producer.sent[0][1]["reason"]
    assert engine.seen == []
    assert c.consumer.commits == [{TP: 1}]


def test_validation_error_from_the_engine_is_dead_lettered_without_retry(tmp_path, sleeps):
    engine = ScriptedEngine([MessageValidationError("sensor_id is not a UUID: 'x'")])
    c = _consumer([[_record(0, _reading())]], engine, tmp_path)
    _run(c)
    assert len(c.producer.sent) == 1
    assert sleeps == []  # no retry backoff for a reading no retry can fix
    assert c.consumer.commits == [{TP: 1}]


def test_unknown_error_is_retried_then_dead_lettered(tmp_path, sleeps):
    engine = ScriptedEngine([KeyError("boom")] * 3)
    c = _consumer([[_record(0, _reading())]], engine, tmp_path)
    _run(c)
    assert len(c.producer.sent) == 1
    assert "retries exhausted" in c.producer.sent[0][1]["reason"]
    assert sleeps == [1.0, 2.0]
    assert c.consumer.commits == [{TP: 1}]


def test_rules_unread_for_a_reason_no_retry_fixes_are_dead_lettered_at_once(tmp_path, sleeps):
    """Only the next rule reload can change it: retried in place, each reading held the loop seconds."""
    engine = ScriptedEngine([RulesUnavailable(CO, ValueError("column does not exist"))])
    c = _consumer([[_record(0, _reading())]], engine, tmp_path)
    _run(c)
    assert len(c.producer.sent) == 1 and "could not be read" in c.producer.sent[0][1]["reason"]
    assert sleeps == [] and c.consumer.commits == [{TP: 1}]


def test_rules_unread_because_the_database_is_down_rewind_and_retry(tmp_path, sleeps):
    engine = ScriptedEngine([RulesUnavailable(CO, ConnectionResetError("reset"))])
    rec = _record(3, _reading())
    c = _consumer([[rec], [rec]], engine, tmp_path)
    c.consumer.committed_offset = 3
    _run(c)
    assert c.producer.sent == [] and c.consumer.seeks == [3] and len(engine.seen) == 1


# --- infrastructure errors: never dead-lettered, rewound and retried ------------------------------

@pytest.mark.parametrize("error", [
    asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed"),
    asyncpg.exceptions.TooManyConnectionsError("too many connections"),
    asyncpg.exceptions.CannotConnectNowError("the database system is starting up"),
    ConnectionRefusedError("refused"),
    TimeoutError(),
])
def test_infrastructure_error_rewinds_and_retries_instead_of_dead_lettering(tmp_path, sleeps, error):
    engine = ScriptedEngine([error])
    rec = _record(3, _reading())
    c = _consumer([[rec], [rec]], engine, tmp_path)
    c.consumer.committed_offset = 3
    _run(c)
    assert c.producer.sent == []           # the reading is fine; it is never dead-lettered
    assert c.consumer.seeks == [3]         # rewound to the last commit
    assert len(engine.seen) == 1           # redelivered and processed once the DB is back
    assert c.consumer.commits == [{TP: 4}]


def test_infrastructure_backoff_doubles_and_is_capped(tmp_path, sleeps):
    outage = [OSError("db down")] * 7
    rec = _record(0, _reading())
    c = _consumer([[rec]] * 8, ScriptedEngine(outage), tmp_path, KAFKA_MAX_BACKOFF_SECONDS=10.0)
    _run(c)
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0]
    assert c.consumer.commits == [{TP: 1}]


def test_a_failure_inside_a_batch_commits_what_was_handled_and_redelivers_from_the_failure(tmp_path, sleeps):
    """A batch is what one fetch returns, so it may be large: the messages handled before an
    unhandled one are committed, and only that one and those after it come again."""
    engine = ScriptedEngine()
    batch = [_record(10 + i, _reading(value=float(i))) for i in range(5)]
    c = _consumer([batch, batch[2:]], engine, tmp_path)
    original = engine.evaluate

    async def outage_at_the_third(sensor_data, company_id):
        if sensor_data["value"] == 2.0 and not getattr(engine, "failed", False):
            engine.failed = True
            raise ConnectionRefusedError("db down")
        return await original(sensor_data, company_id)

    engine.evaluate = outage_at_the_third
    _run(c)
    assert c.consumer.commits == [{TP: 12}, {TP: 15}]   # the handled prefix, then the rest
    assert c.consumer.seeks == [12]                      # rewound to the unhandled message
    assert [r["value"] for r in engine.seen] == [0.0, 1.0, 2.0, 3.0, 4.0]   # each processed once


def test_a_poll_takes_the_whole_fetch(tmp_path, sleeps):
    """A fixed few records per poll made the commit's round trip bound the rate the worker keeps up
    with (about 700 readings/s at 10): the fetch's own size bounds the batch."""
    c = _consumer([[_record(0, _reading())]], ScriptedEngine(), tmp_path)
    _run(c)
    assert c.consumer.polls and all(cap is None for cap in c.consumer.polls)


def test_a_batch_that_runs_past_half_the_poll_interval_commits_and_polls_again(tmp_path, sleeps):
    """However large the fetch, the worker polls within the broker's interval: once a batch has run
    BATCH_SECONDS, what it handled is committed and the rest is fetched again, without a backoff."""
    engine = ScriptedEngine()
    batch = [_record(20 + i, _reading(value=float(i))) for i in range(4)]
    c = _consumer([batch, batch[2:]], engine, tmp_path)
    times = iter([0.0, 0.0, 0.0, kafka_consumer.BATCH_SECONDS + 1])
    c._clock = lambda: next(times, kafka_consumer.BATCH_SECONDS + 1)
    _run(c)
    assert c.consumer.commits == [{TP: 22}, {TP: 24}]
    assert c.consumer.seeks == [22]
    assert sleeps == []
    assert [r["value"] for r in engine.seen] == [0.0, 1.0, 2.0, 3.0]


def test_the_consumer_tells_the_broker_the_poll_interval_its_batches_are_bounded_by(tmp_path, monkeypatch):
    built = {}

    class Client:
        def __init__(self, *args, **kwargs):
            built.setdefault(type(self).__name__, kwargs)

        async def start(self):
            pass

    monkeypatch.setattr(kafka_consumer, "AIOKafkaConsumer", type("Consumer", (Client,), {}))
    monkeypatch.setattr(kafka_consumer, "AIOKafkaProducer", type("Producer", (Client,), {}))
    c = _consumer([], ScriptedEngine(), tmp_path, KAFKA_TOPIC_SENSOR_DATA="sensor-data-raw",
                  KAFKA_BOOTSTRAP_SERVERS="kafka:9092", KAFKA_GROUP_ID="alert-detector")
    asyncio.run(c.start())
    interval_ms = built["Consumer"]["max_poll_interval_ms"]
    assert interval_ms == kafka_consumer.MAX_POLL_INTERVAL_SECONDS * 1000
    assert kafka_consumer.BATCH_SECONDS * 1000 <= interval_ms / 2


def test_a_handling_past_message_seconds_is_an_infrastructure_failure_rewound_not_dead_lettered(tmp_path, monkeypatch):
    monkeypatch.setattr(kafka_consumer, "MESSAGE_SECONDS", 0.01)
    real_sleep = asyncio.sleep

    class Hangs(ScriptedEngine):
        async def evaluate(self, sensor_data, company_id):
            if not self.seen:
                self.seen.append("hung")
                await real_sleep(1)
            self.seen.append(sensor_data)
            return []

    engine = Hangs()
    rec = _record(5, _reading())
    c = _consumer([[rec], [rec]], engine, tmp_path, KAFKA_RETRY_BACKOFF_SECONDS=0.0)
    c.consumer.committed_offset = 5
    _run(c)
    assert c.producer.sent == []                 # never dead-lettered
    assert c.consumer.seeks == [5]               # rewound
    assert c.consumer.commits == [{TP: 6}]       # handled when it answers in time


@pytest.mark.parametrize("cfg", [dict(KAFKA_MAX_RETRIES=5), dict(HEARTBEAT_MAX_AGE_SECONDS=60.0)])
def test_settings_that_let_one_message_outlast_the_batch_or_the_heartbeat_refuse_to_start(tmp_path, cfg):
    with pytest.raises(ValueError, match="one message may take"):
        _consumer([], ScriptedEngine(), tmp_path, **cfg)


def test_each_handled_message_touches_the_heartbeat(tmp_path, sleeps, monkeypatch):
    """A long batch whose messages are retried with backoff keeps the heartbeat fresh while it
    progresses."""
    c = _consumer([[_record(i, _reading()) for i in range(4)]], ScriptedEngine(), tmp_path)
    beats = []
    monkeypatch.setattr(c, "_beat", lambda: beats.append(1))
    _run(c)
    assert len(beats) >= 4 + len(c.consumer.polls)


def test_dead_letter_failure_does_not_advance_the_offset(tmp_path, sleeps):
    c = _consumer([[_record(0, b"\xff")]], ScriptedEngine(), tmp_path)
    c.producer.fail = True
    _run(c)
    assert c.consumer.commits == []
    assert c.consumer.seeks == ["beginning"]


def test_constraint_violation_is_not_an_infrastructure_error():
    assert not is_infrastructure_error(asyncpg.exceptions.UniqueViolationError("dup"))
    assert not is_infrastructure_error(MessageValidationError("bad"))
    assert is_infrastructure_error(asyncpg.exceptions.DeadlockDetectedError("deadlock"))


# --- commit failures and loop death ---------------------------------------------------------------

def test_commit_lost_to_a_rebalance_rewinds_and_the_loop_carries_on(tmp_path, sleeps):
    engine = ScriptedEngine()
    rec = _record(0, _reading())
    c = _consumer([[rec], [rec]], engine, tmp_path)
    c.consumer.commit_errors = [CommitFailedError("group rebalanced")]
    _run(c)
    assert c.consumer.seeks == ["beginning"]
    assert c.consumer.commits == [{TP: 1}]  # the redelivered batch commits
    assert len(engine.seen) == 2            # processed twice; alert writes are idempotent


def test_unexpected_commit_error_propagates(tmp_path, sleeps):
    c = _consumer([[_record(0, _reading())]], ScriptedEngine(), tmp_path)
    c.consumer.commit_errors = [KafkaError("unexpected")]
    with pytest.raises(KafkaError):
        _run(c)


def test_unexpected_error_from_getmany_ends_the_loop_loudly(tmp_path, sleeps):
    """The loop used to log 'Fatal error' and return, leaving a live process consuming nothing."""
    c = _consumer([RuntimeError("consumer is broken")], ScriptedEngine(), tmp_path)
    with pytest.raises(RuntimeError, match="consumer is broken"):
        _run(c)


def test_every_poll_touches_the_heartbeat(tmp_path, sleeps):
    c = _consumer([[_record(0, _reading())]], ScriptedEngine(), tmp_path)
    hb = tmp_path / "heartbeat"
    _run(c)
    assert hb.exists()
    before = hb.stat().st_mtime
    os.utime(hb, (before - 600, before - 600))
    c.consumer.batches = [[_record(1, _reading())]]
    c.running = True
    _run(c)
    assert hb.stat().st_mtime > before - 600


# --- the shared producer ----------------------------------------------------------------------------

def _worker_producer(monkeypatch, tmp_path):
    """The real AIOKafkaProducer, built with exactly the arguments start() passes; never connected."""
    built = {}

    class Unstarted:
        def __init__(self, *args, **kwargs):
            built["args"], built["kwargs"] = args, kwargs

        async def start(self):
            pass

    monkeypatch.setattr(kafka_consumer, "AIOKafkaConsumer", Unstarted)
    monkeypatch.setattr(kafka_consumer, "AIOKafkaProducer", Unstarted)
    c = _consumer([], ScriptedEngine(), tmp_path, KAFKA_BOOTSTRAP_SERVERS="kafka:9092",
                  KAFKA_TOPIC_SENSOR_DATA="sensor-data-raw", KAFKA_GROUP_ID="alert-service")
    asyncio.run(c.start())

    async def build():
        return AIOKafkaProducer(**built["kwargs"])
    return asyncio.run(build())


def test_the_tenant_status_message_passes_the_producer_unchanged(monkeypatch, tmp_path):
    """The producer is shared with the tenant-status publisher, whose contract hands it bytes. A JSON
    value serializer on it failed every status round ("Object of type bytes is not JSON
    serializable"), so ingestion never heard a suspension."""
    producer = _worker_producer(monkeypatch, tmp_path)
    key, value = tenant_status.encode("3926f3d5-d81f-4a81-a54b-b9ba8a3edf89", False)
    # aiokafka's own serialization step: what send() puts on the wire.
    assert producer._serialize(key, value, []) == (key, value)
    assert tenant_status.decode(value) == ("3926f3d5-d81f-4a81-a54b-b9ba8a3edf89", False)


# --- a producer whose state is broken ---------------------------------------------------------------

class BrokenProducer(FakeProducer):
    """A producer whose every send fails alike: a sticky error, or a send that never completes."""

    def __init__(self, error=None, hang=False, sender_done=False, stop_hangs=False):
        super().__init__()
        self.error, self.hang, self.stop_hangs, self.stopped = error, hang, stop_hangs, False
        if sender_done:
            self._sender = SimpleNamespace(sender_task=SimpleNamespace(done=lambda: True))
        self.attempts = 0

    async def send_and_wait(self, topic, value=None, key=None):
        self.attempts += 1
        if self.hang:
            await asyncio.Event().wait()
        raise self.error

    async def stop(self):
        if self.stop_hangs:
            await asyncio.Event().wait()
        self.stopped = True


class StartedProducer(FakeProducer):
    def __init__(self, start_error=None, start_hangs=False):
        super().__init__()
        self.start_error, self.start_hangs = start_error, start_hangs
        self.started = self.stopped = False

    async def start(self):
        if self.start_hangs:
            await asyncio.Event().wait()
        if self.start_error:
            raise self.start_error
        self.started = True

    async def stop(self):
        self.stopped = True


def _broken(tmp_path, monkeypatch, broken, *fresh):
    c = _consumer([], ScriptedEngine(), tmp_path, KAFKA_BOOTSTRAP_SERVERS="kafka:9092")
    c.producer = broken
    built = list(fresh)
    monkeypatch.setattr(c, "_new_producer", lambda: built.pop(0))
    return c


@pytest.mark.parametrize("error", kafka_consumer.STICKY_PRODUCER_ERRORS, ids=lambda e: e.__name__)
def test_a_producer_with_a_sticky_error_is_replaced_and_the_message_sent_on_the_new_one(tmp_path, monkeypatch, error):
    fresh = StartedProducer()
    broken = BrokenProducer(error=error())
    c = _broken(tmp_path, monkeypatch, broken, fresh)
    key, value = tenant_status.encode(CO, False)
    asyncio.run(c.send("tenant-status", value=value, key=key))
    assert c.producer is fresh and fresh.started and broken.stopped and c.producers_replaced == 1
    assert fresh.sent == [("tenant-status", {"company_id": CO, "active": False})]


def test_a_producer_whose_sender_ended_is_replaced_before_the_send(tmp_path, monkeypatch):
    fresh = StartedProducer()
    broken = BrokenProducer(hang=True, sender_done=True)
    c = _broken(tmp_path, monkeypatch, broken, fresh)
    asyncio.run(c.send("tenant-status", value=b"{}"))
    assert broken.attempts == 0 and c.producer is fresh and fresh.sent == [("tenant-status", {})]


def test_a_send_on_a_sender_that_ends_meanwhile_is_bounded_and_the_producer_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(kafka_consumer, "SEND_TIMEOUT_SECONDS", 0.05)
    fresh = StartedProducer()
    broken = BrokenProducer(hang=True)
    c = _broken(tmp_path, monkeypatch, broken, fresh)
    real = kafka_consumer.sender_ended
    monkeypatch.setattr(kafka_consumer, "sender_ended", lambda p: p is broken and broken.attempts > 0 or real(p))
    asyncio.run(c.send("tenant-status", value=b"{}"))
    assert broken.attempts == 1 and c.producer is fresh and fresh.sent == [("tenant-status", {})]


def test_a_send_that_times_out_on_a_live_producer_fails_and_keeps_the_producer(tmp_path, monkeypatch):
    monkeypatch.setattr(kafka_consumer, "SEND_TIMEOUT_SECONDS", 0.05)
    broken = BrokenProducer(hang=True)
    c = _broken(tmp_path, monkeypatch, broken)  # no new producer to build
    with pytest.raises(TimeoutError):
        asyncio.run(c.send("tenant-status", value=b"{}"))
    assert c.producer is broken and c.producers_replaced == 0


def test_a_retriable_failure_is_not_a_reason_to_replace_the_producer(tmp_path, monkeypatch):
    broken = BrokenProducer(error=KafkaError("broker unavailable"))
    c = _broken(tmp_path, monkeypatch, broken)
    with pytest.raises(KafkaError):
        asyncio.run(c.send("tenant-status", value=b"{}"))
    assert c.producer is broken


def test_concurrent_senders_replace_a_broken_producer_once(tmp_path, monkeypatch):
    fresh = StartedProducer()
    c = _broken(tmp_path, monkeypatch, BrokenProducer(error=OutOfOrderSequenceNumber()), fresh)

    async def both():  # a second replacement would find no producer to build
        await asyncio.gather(c.send("a", value=b"{}"), c.send("b", value=b"{}"))

    asyncio.run(both())
    assert c.producer is fresh and sorted(t for t, _ in fresh.sent) == ["a", "b"] and c.producers_replaced == 1


def test_a_replacement_the_broker_refuses_keeps_the_old_producer_to_try_again(tmp_path, monkeypatch):
    refused, fresh = StartedProducer(start_error=KafkaError("broker down")), StartedProducer()
    broken = BrokenProducer(error=OutOfOrderSequenceNumber())
    c = _broken(tmp_path, monkeypatch, broken, refused, fresh)
    with pytest.raises(KafkaError):
        asyncio.run(c.send("tenant-status", value=b"{}"))
    assert c.producer is broken and refused.stopped and not broken.stopped
    asyncio.run(c.send("tenant-status", value=b"{}"))
    assert c.producer is fresh and fresh.sent == [("tenant-status", {})]


def test_a_replacement_whose_start_hangs_is_bounded_and_the_old_producer_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(kafka_consumer, "PRODUCER_START_TIMEOUT_SECONDS", 0.05)
    hanging = StartedProducer(start_hangs=True)
    broken = BrokenProducer(error=OutOfOrderSequenceNumber())
    c = _broken(tmp_path, monkeypatch, broken, hanging)
    with pytest.raises(TimeoutError):
        asyncio.run(c.send("tenant-status", value=b"{}"))
    assert c.producer is broken and hanging.stopped


def test_a_broken_producer_whose_stop_hangs_does_not_hold_the_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(kafka_consumer, "PRODUCER_STOP_TIMEOUT_SECONDS", 0.05)
    fresh = StartedProducer()
    c = _broken(tmp_path, monkeypatch, BrokenProducer(error=OutOfOrderSequenceNumber(), stop_hangs=True), fresh)
    asyncio.run(asyncio.wait_for(c.send("tenant-status", value=b"{}"), 5))
    assert c.producer is fresh and fresh.sent == [("tenant-status", {})]


def test_a_dead_letter_survives_a_producer_that_lost_its_sequence(tmp_path, monkeypatch, sleeps):
    fresh = StartedProducer()
    c = _broken(tmp_path, monkeypatch, BrokenProducer(error=OutOfOrderSequenceNumber()), fresh)
    c.consumer = FakeConsumer([[_record(0, b"\xff")]], c)
    _run(c)
    assert [t for t, _ in fresh.sent] == ["sensor-data-raw.dlq"]
    assert c.consumer.commits == [{TP: 1}]


def test_sender_ended_reads_the_real_producers_sender_task():
    """sender_ended reads aiokafka internals; an upgrade that moves them must fail here, not silently."""
    async def check():
        producer = AIOKafkaProducer(bootstrap_servers="kafka:9092", enable_idempotence=True)
        assert hasattr(producer._sender, "sender_task")
        assert not kafka_consumer.sender_ended(producer)
        task = asyncio.get_running_loop().create_future()
        task.set_result(None)
        producer._sender._sender_task = task
        assert kafka_consumer.sender_ended(producer)
        await producer.client.close()

    asyncio.run(check())
