from datetime import UTC, datetime
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import orjson
import pytest
from aiokafka import ConsumerRecord
from aiokafka.partitioner import DefaultPartitioner

from order_book_simulator.common.events import validate_market_data_event
from order_book_simulator.matching import order_consumer as order_consumer_module
from order_book_simulator.matching.matching_engine import MatchingEngine
from order_book_simulator.matching.order_book import OrderRejectionError
from order_book_simulator.matching.order_consumer import OrderConsumer


class FakeKafkaConsumer:
    """Provide an async iterable Kafka consumer for start-loop tests."""

    queued_messages: ClassVar[list[ConsumerRecord]] = []
    last_instance: ClassVar[FakeKafkaConsumer | None] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.messages = list(self.__class__.queued_messages)
        self.commit_count = 0
        self.started = False
        self.stopped = False
        FakeKafkaConsumer.last_instance = self

    async def start(self) -> None:
        """Record that the fake consumer was started."""
        self.started = True

    async def stop(self) -> None:
        """Record that the fake consumer was stopped."""
        self.stopped = True

    async def commit(self) -> None:
        """Record an offset commit."""
        self.commit_count += 1

    def __aiter__(self) -> FakeKafkaConsumer:
        return self

    async def __anext__(self) -> ConsumerRecord:
        if not self.messages:
            raise StopAsyncIteration
        return self.messages.pop(0)


def make_record(value: bytes | None, key: bytes | None = None) -> ConsumerRecord:
    """Builds a minimal ConsumerRecord for tests."""
    return ConsumerRecord(
        topic="orders",
        partition=0,
        offset=42,
        timestamp=0,
        timestamp_type=0,
        key=key,
        value=value,
        checksum=None,
        serialized_key_size=-1,
        serialized_value_size=-1,
        headers=(),
    )


@pytest.fixture
def engine() -> AsyncMock:
    """Creates an AsyncMock standing in for the matching engine."""
    return AsyncMock()


@pytest.fixture
def consumer(engine: AsyncMock) -> OrderConsumer:
    """Creates an OrderConsumer wired to the mocked matching engine."""
    return OrderConsumer(matching_engine=cast(MatchingEngine, engine))


def valid_order_payload() -> bytes:
    """Build a well-formed order payload for consumer tests."""
    return orjson.dumps(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100",
            "quantity": "10",
            "gateway_received_at": datetime.now(UTC).isoformat(),
        }
    )


@pytest.mark.asyncio
async def test_process_order_message_calls_matching_engine(
    consumer: OrderConsumer, engine: AsyncMock
):
    """Tests that a well-formed order is forwarded to the matching engine."""
    order_id = str(uuid4())
    payload = orjson.dumps(
        {
            "type": "order",
            "id": order_id,
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100",
            "quantity": "10",
            "gateway_received_at": datetime.now(UTC).isoformat(),
        }
    )
    await consumer._process_message(make_record(payload))

    engine.process_order.assert_awaited_once()
    forwarded = engine.process_order.await_args.args[0]
    assert forwarded["id"] == order_id


@pytest.mark.asyncio
async def test_process_cancel_message_calls_cancel(
    consumer: OrderConsumer, engine: AsyncMock
):
    """Tests that a cancel message is routed to cancel_order."""
    payload = orjson.dumps(
        {
            "type": "cancel",
            "order_id": str(uuid4()),
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
        }
    )
    await consumer._process_message(make_record(payload))

    engine.cancel_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_check_is_skipped(consumer: OrderConsumer, engine: AsyncMock):
    """Tests that health check messages are silently ignored."""
    payload = orjson.dumps({"type": "health_check"})
    await consumer._process_message(make_record(payload))

    engine.process_order.assert_not_awaited()
    engine.cancel_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_json_is_skipped_with_context(
    consumer: OrderConsumer,
    engine: AsyncMock,
    caplog: pytest.LogCaptureFixture,
):
    """Tests that invalid JSON is logged with full context and does not raise."""
    caplog.set_level("ERROR")
    record = make_record(b"not valid json{{{", key=b"some-key")

    # Should not raise - this is a recoverable error.
    await consumer._process_message(record)

    engine.process_order.assert_not_awaited()
    assert "Skipping malformed Kafka message" in caplog.text
    assert "topic=orders" in caplog.text
    assert "partition=0" in caplog.text
    assert "offset=42" in caplog.text
    assert "key='some-key'" in caplog.text
    assert "JSONDecodeError" in caplog.text


@pytest.mark.asyncio
async def test_unknown_order_type_is_skipped(
    consumer: OrderConsumer,
    engine: AsyncMock,
    caplog: pytest.LogCaptureFixture,
):
    """Tests that an unrecognised message type is logged and skipped."""
    caplog.set_level("ERROR")
    payload = orjson.dumps({"type": "definitely-not-real"})

    await consumer._process_message(make_record(payload))

    assert "Unknown message type" in caplog.text
    assert "ValueError" in caplog.text
    engine.process_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_required_field_is_skipped_with_order_id(
    consumer: OrderConsumer, caplog: pytest.LogCaptureFixture
):
    """Tests that a missing field after parsing the order ID logs the ID."""
    caplog.set_level("ERROR")
    order_id = str(uuid4())
    # Missing required fields after order_id is set.
    payload = orjson.dumps({"type": "order", "id": order_id})

    await consumer._process_message(make_record(payload))

    assert "EventValidationError" in caplog.text
    assert f"order_id='{order_id}'" in caplog.text


@pytest.mark.asyncio
async def test_unexpected_exception_propagates(
    consumer: OrderConsumer, engine: AsyncMock
):
    """
    Tests that a non-recoverable exception (e.g. matching engine crash)
    propagates out of _process_message rather than being swallowed.
    """
    engine.process_order.side_effect = RuntimeError("matching engine exploded")
    payload = orjson.dumps(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100",
            "quantity": "10",
            "gateway_received_at": datetime.now(UTC).isoformat(),
        }
    )

    with pytest.raises(RuntimeError, match="matching engine exploded"):
        await consumer._process_message(make_record(payload))


@pytest.mark.asyncio
async def test_matching_engine_value_error_propagates(
    consumer: OrderConsumer,
    engine: AsyncMock,
):
    """Test that engine ValueErrors are not treated as malformed messages."""
    engine.process_order.side_effect = ValueError("engine invariant failed")

    with pytest.raises(ValueError, match="engine invariant failed"):
        await consumer._process_message(make_record(valid_order_payload()))


@pytest.mark.asyncio
async def test_matching_engine_type_error_propagates(
    consumer: OrderConsumer,
    engine: AsyncMock,
):
    """Test that engine TypeErrors are not treated as malformed messages."""
    engine.process_order.side_effect = TypeError("engine type bug")

    with pytest.raises(TypeError, match="engine type bug"):
        await consumer._process_message(make_record(valid_order_payload()))


@pytest.mark.asyncio
async def test_invalid_order_schema_is_skipped_before_engine(
    consumer: OrderConsumer,
    engine: AsyncMock,
    caplog: pytest.LogCaptureFixture,
):
    """Test that malformed order fields are skipped before engine handoff."""
    caplog.set_level("ERROR")
    payload = orjson.dumps(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": "not-a-uuid",
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100",
            "quantity": "10",
            "gateway_received_at": datetime.now(UTC).isoformat(),
        }
    )

    await consumer._process_message(make_record(payload))

    assert "stock_id must be a valid UUID" in caplog.text
    engine.process_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_truncates_oversized_payload_in_log(
    consumer: OrderConsumer, caplog: pytest.LogCaptureFixture
):
    """Tests that an oversized malformed payload is truncated in the log."""
    caplog.set_level("ERROR")
    # 2 KB of junk - should be truncated to 500 chars in the log.
    payload = b"x" * 2048

    await consumer._process_message(make_record(payload))

    # The truncated payload representation appears, not the full 2 KB.
    assert "payload='" in caplog.text
    assert "x" * 2049 not in caplog.text


@pytest.mark.asyncio
async def test_start_commits_after_skipping_malformed_message(
    consumer: OrderConsumer,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that deliberately skipped malformed messages still commit."""
    FakeKafkaConsumer.queued_messages = [make_record(b"not valid json{{{")]
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        FakeKafkaConsumer,
    )

    await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.kwargs["enable_auto_commit"] is False
    assert fake_consumer.kwargs["auto_offset_reset"] == "earliest"
    assert fake_consumer.commit_count == 1
    assert fake_consumer.stopped is True


@pytest.mark.asyncio
async def test_start_does_not_commit_when_engine_error_propagates(
    consumer: OrderConsumer,
    engine: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that engine failures leave the Kafka offset uncommitted."""
    engine.process_order.side_effect = ValueError("engine invariant failed")
    FakeKafkaConsumer.queued_messages = [make_record(valid_order_payload())]
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        FakeKafkaConsumer,
    )

    with pytest.raises(ValueError, match="engine invariant failed"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commit_count == 0
    assert fake_consumer.stopped is True


@pytest.mark.asyncio
async def test_start_commits_and_logs_domain_rejected_order(
    consumer: OrderConsumer,
    engine: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Commit and log deterministic OrderRejectionError without crashing."""
    caplog.set_level("WARNING")
    engine.process_order.side_effect = OrderRejectionError(
        "STOP orders are not supported."
    )
    FakeKafkaConsumer.queued_messages = [make_record(valid_order_payload())]
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        FakeKafkaConsumer,
    )

    await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commit_count == 1
    assert fake_consumer.stopped is True
    assert "Rejecting domain-invalid Kafka order" in caplog.text


@pytest.mark.asyncio
async def test_live_rejection_emits_rejected_market_data_event_before_commit(
    monkeypatch: pytest.MonkeyPatch,
):
    """Emit a validated REJECTED market-data event strictly before committing."""
    call_order: list[str] = []
    order_id = str(uuid4())
    stock_id = str(uuid4())
    user_id = str(uuid4())
    created_at = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat()

    engine = AsyncMock()
    engine.order_books = {}
    engine.process_order.side_effect = OrderRejectionError(
        "STOP orders are not supported."
    )

    async def spy_send_and_wait(
        topic: str, payload: bytes, *, key: bytes | None = None
    ) -> None:
        del payload
        assert key == UUID(stock_id).bytes
        call_order.append(f"publish:{topic}")

    engine.producer = AsyncMock()
    engine.producer.send_and_wait = AsyncMock(side_effect=spy_send_and_wait)

    class OrderedFakeConsumer(FakeKafkaConsumer):
        async def commit(self) -> None:
            call_order.append("commit")
            await super().commit()

    payload = orjson.dumps(
        {
            "schema_version": 2,
            "type": "order",
            "id": order_id,
            "user_id": user_id,
            "stock_id": stock_id,
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "STOP",
            "price": "100.00",
            "quantity": "10",
            "time_in_force": "GTC",
            "client_order_id": "stop-cid-1",
            "gateway_received_at": created_at,
        }
    )
    OrderedFakeConsumer.queued_messages = [make_record(payload)]
    OrderedFakeConsumer.last_instance = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", OrderedFakeConsumer)

    consumer = OrderConsumer(matching_engine=cast(MatchingEngine, engine))
    await consumer.start()

    assert call_order == ["publish:market-data", "commit"]
    engine.producer.send_and_wait.assert_awaited_once()
    assert engine.producer.send_and_wait.await_args is not None
    sent_topic, sent_bytes = engine.producer.send_and_wait.await_args.args
    assert sent_topic == "market-data"
    sent_key = engine.producer.send_and_wait.await_args.kwargs.get("key")
    assert sent_key == UUID(stock_id).bytes
    partitions = list(range(8))
    assert DefaultPartitioner.__call__(
        sent_key, partitions, partitions
    ) == DefaultPartitioner.__call__(UUID(stock_id).bytes, partitions, partitions)
    event = validate_market_data_event(orjson.loads(sent_bytes))
    assert event["stock_id"] == stock_id
    assert event["ticker"] == "AAPL"
    assert event["trades"] == []
    assert len(event["order_updates"]) == 1
    update = event["order_updates"][0]
    assert update["id"] == order_id
    assert update["user_id"] == user_id
    assert update["type"] == "STOP"
    assert update["status"] == "REJECTED"
    assert update["filled_quantity"] == "0"
    assert update["time_in_force"] == "GTC"
    assert update["rejection_reason"] == "STOP orders are not supported."


@pytest.mark.asyncio
async def test_replay_rejection_does_not_emit_rejected_market_data_event():
    """Skip publishing REJECTED market-data events during startup replay."""
    engine = AsyncMock()
    engine.order_books = {}
    engine.producer = AsyncMock()
    engine.process_order.side_effect = OrderRejectionError(
        "STOP orders are not supported."
    )
    consumer = OrderConsumer(matching_engine=cast(MatchingEngine, engine))

    await consumer._process_message(make_record(valid_order_payload()), publish=False)

    engine.producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_unpersistable_rejected_order_skips_publish_and_commits_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Do not crash or publish when rejected fields exceed NUMERIC(20, 8)."""
    caplog.set_level("WARNING")
    engine = AsyncMock()
    engine.order_books = {}
    engine.producer = AsyncMock()
    engine.process_order.side_effect = OrderRejectionError(
        "quantity exponent out of range for NUMERIC(20, 8)."
    )
    payload = orjson.dumps(
        {
            "schema_version": 2,
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "1E+30",
            "time_in_force": "GTC",
            "gateway_received_at": datetime.now(UTC).isoformat(),
        }
    )
    FakeKafkaConsumer.queued_messages = [make_record(payload)]
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", FakeKafkaConsumer)

    consumer = OrderConsumer(matching_engine=cast(MatchingEngine, engine))
    await consumer.start()

    engine.producer.send_and_wait.assert_not_awaited()
    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commit_count == 1
    assert "Skipping REJECTED order persistence" in caplog.text


@pytest.mark.asyncio
async def test_rejection_publish_failure_leaves_kafka_offset_uncommitted(
    monkeypatch: pytest.MonkeyPatch,
):
    """Propagate producer failure on REJECTED emit so offset stays uncommitted."""
    engine = AsyncMock()
    engine.order_books = {}
    engine.process_order.side_effect = OrderRejectionError(
        "STOP orders are not supported."
    )
    engine.producer = AsyncMock()
    engine.producer.send_and_wait.side_effect = RuntimeError("kafka down")

    FakeKafkaConsumer.queued_messages = [make_record(valid_order_payload())]
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", FakeKafkaConsumer)

    consumer = OrderConsumer(matching_engine=cast(MatchingEngine, engine))
    with pytest.raises(RuntimeError, match="kafka down"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commit_count == 0


@pytest.mark.asyncio
async def test_main_closes_redis_clients_when_producer_start_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    """Close Redis clients if Kafka producer startup fails in main."""
    fake_redis = AsyncMock()
    fake_producer = AsyncMock()
    fake_producer.start.side_effect = RuntimeError("kafka broker unavailable")
    cache_close = AsyncMock()

    monkeypatch.setattr(
        order_consumer_module.Redis,
        "from_url",
        lambda url, **kwargs: fake_redis,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaProducer",
        lambda **kwargs: fake_producer,
    )
    monkeypatch.setattr(order_consumer_module.order_book_cache, "close", cache_close)

    with pytest.raises(RuntimeError, match="kafka broker unavailable"):
        await order_consumer_module.main()

    fake_producer.stop.assert_not_awaited()
    fake_redis.aclose.assert_awaited_once()
    cache_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_main_closes_all_resources_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stop consumer, producer, multicast, and Redis clients on shutdown."""
    fake_redis = AsyncMock()
    fake_producer = AsyncMock()
    fake_multicast = AsyncMock()
    fake_consumer = AsyncMock()
    fake_consumer.start.side_effect = KeyboardInterrupt()
    cache_close = AsyncMock()

    monkeypatch.setattr(
        order_consumer_module.Redis,
        "from_url",
        lambda url, **kwargs: fake_redis,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaProducer",
        lambda **kwargs: fake_producer,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "MulticastPublisher",
        lambda **kwargs: fake_multicast,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "OrderConsumer",
        lambda **kwargs: fake_consumer,
    )
    monkeypatch.setattr(order_consumer_module.order_book_cache, "close", cache_close)

    await order_consumer_module.main()

    fake_consumer.stop.assert_awaited_once()
    fake_producer.stop.assert_awaited_once()
    fake_multicast.close.assert_awaited_once()
    fake_redis.aclose.assert_awaited_once()
    cache_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_main_isolates_cleanup_failures_and_preserves_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """Close every resource and preserve the original error when teardowns fail."""
    fake_redis = AsyncMock()
    fake_redis.aclose.side_effect = RuntimeError("redis close failed")
    fake_producer = AsyncMock()
    fake_producer.stop.side_effect = RuntimeError("producer stop failed")
    fake_multicast = AsyncMock()
    fake_consumer = AsyncMock()
    fake_consumer.start.side_effect = RuntimeError("consumer crashed")
    fake_consumer.stop.side_effect = RuntimeError("consumer stop failed")
    cache_close = AsyncMock(side_effect=RuntimeError("cache close failed"))

    monkeypatch.setattr(
        order_consumer_module.Redis,
        "from_url",
        lambda url, **kwargs: fake_redis,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaProducer",
        lambda **kwargs: fake_producer,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "MulticastPublisher",
        lambda **kwargs: fake_multicast,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "OrderConsumer",
        lambda **kwargs: fake_consumer,
    )
    monkeypatch.setattr(order_consumer_module.order_book_cache, "close", cache_close)

    with pytest.raises(RuntimeError, match="consumer crashed"):
        await order_consumer_module.main()

    fake_consumer.stop.assert_awaited_once()
    fake_producer.stop.assert_awaited_once()
    fake_multicast.close.assert_awaited_once()
    fake_redis.aclose.assert_awaited_once()
    cache_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_main_starts_multicast_heartbeats_only_via_on_ready_hook(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defer multicast heartbeat startup until OrderConsumer invokes on_ready."""
    fake_redis = AsyncMock()
    fake_producer = AsyncMock()
    fake_multicast = AsyncMock()
    captured_kwargs: dict[str, Any] = {}

    class CapturingConsumer:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)

        async def start(self) -> None:
            # Heartbeats must not have started before replay completes.
            fake_multicast.start_heartbeat_task.assert_not_awaited()
            on_ready = captured_kwargs["on_ready"]
            await on_ready()

        async def stop(self) -> None:
            pass

    cache_close = AsyncMock()
    monkeypatch.setattr(
        order_consumer_module.Redis,
        "from_url",
        lambda url, **kwargs: fake_redis,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaProducer",
        lambda **kwargs: fake_producer,
    )
    monkeypatch.setattr(
        order_consumer_module,
        "MulticastPublisher",
        lambda **kwargs: fake_multicast,
    )
    monkeypatch.setattr(order_consumer_module, "OrderConsumer", CapturingConsumer)
    monkeypatch.setattr(order_consumer_module.order_book_cache, "close", cache_close)

    await order_consumer_module.main()

    fake_multicast.start_heartbeat_task.assert_awaited_once_with(interval_seconds=1.0)
    fake_multicast.close.assert_awaited_once()
