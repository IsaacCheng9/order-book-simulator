import asyncio
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import orjson
import pytest
from aiokafka import AIOKafkaConsumer, ConsumerRecord, TopicPartition
from sqlalchemy import Enum as SqlEnum
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from order_book_simulator.database.db_models import Base, Order
from order_book_simulator.market_data import db_consumer as db_consumer_module
from order_book_simulator.market_data.db_consumer import MarketDataDBConsumer
from order_book_simulator.market_data.persistence import (
    _UPSERT_ORDER_SQL,
    coalesce_order_updates,
    persist_orders,
)


class StopPolling(Exception):
    """Stop a fake Kafka consumer loop in tests."""


class FakeKafkaConsumer:
    """Provide a controllable Kafka consumer for DB consumer tests."""

    poll_results: ClassVar[list[Any]] = []
    start_errors: ClassVar[list[Exception]] = []
    last_instance: ClassVar[FakeKafkaConsumer | None] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.commits: list[dict[TopicPartition, int]] = []
        self.getmany_calls: list[dict[str, Any]] = []
        self.start_attempts = 0
        self.started = False
        self.stopped = False
        FakeKafkaConsumer.last_instance = self

    async def start(self) -> None:
        """Record that the fake consumer was started or raise a scripted error."""
        self.start_attempts += 1
        if self.__class__.start_errors:
            raise self.__class__.start_errors.pop(0)
        self.started = True

    async def stop(self) -> None:
        """Record that the fake consumer was stopped."""
        self.stopped = True

    async def commit(self, offsets: dict[TopicPartition, int] | None = None) -> None:
        """Record committed offsets."""
        if offsets is None:
            offsets = {}
        self.commits.append(offsets)

    async def getmany(
        self, **kwargs: Any
    ) -> dict[TopicPartition, list[ConsumerRecord]]:
        """Return configured poll results."""
        self.getmany_calls.append(kwargs)
        if not self.__class__.poll_results:
            raise StopPolling

        result = self.__class__.poll_results.pop(0)
        if result == "sleep_empty":
            await asyncio.sleep(0.02)
            return {}
        if isinstance(result, BaseException):
            raise result
        return result


def create_market_data(stock_id: str | None = None) -> dict[str, Any]:
    """Create test market data with one canonical order update."""
    resolved_stock_id = stock_id or str(uuid4())
    now = "2026-07-26T12:00:00+00:00"
    return {
        "schema_version": 1,
        "stock_id": resolved_stock_id,
        "ticker": "TEST",
        "timestamp": now,
        "trades": [],
        "order_updates": [
            {
                "id": str(uuid4()),
                "user_id": str(uuid4()),
                "stock_id": resolved_stock_id,
                "type": "LIMIT",
                "side": "BUY",
                "status": "PENDING",
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": "0",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": None,
                "created_at": now,
                "updated_at": now,
            }
        ],
    }


def make_record(
    value: bytes | None,
    offset: int = 42,
    partition: int = 0,
) -> ConsumerRecord:
    """Build a minimal ConsumerRecord for tests."""
    return ConsumerRecord(
        topic="market-data",
        partition=partition,
        offset=offset,
        timestamp=0,
        timestamp_type=0,
        key=None,
        value=value,
        checksum=None,
        serialized_key_size=-1,
        serialized_value_size=-1,
        headers=(),
    )


def use_fake_kafka(
    monkeypatch: pytest.MonkeyPatch,
    poll_results: list[Any],
    start_errors: list[Exception] | None = None,
) -> None:
    """Patch the DB consumer to use a fake Kafka consumer."""
    FakeKafkaConsumer.poll_results = poll_results
    FakeKafkaConsumer.start_errors = list(start_errors or [])
    FakeKafkaConsumer.last_instance = None
    monkeypatch.setattr(db_consumer_module, "AIOKafkaConsumer", FakeKafkaConsumer)


@pytest.fixture
def consumer() -> MarketDataDBConsumer:
    """Create a consumer with small batch size for testing."""
    return MarketDataDBConsumer(
        batch_size=3,
        batch_timeout_ms=100,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )


@pytest.fixture
def mock_db(monkeypatch):
    """Patch database dependencies for flush_batch tests."""
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.begin = MagicMock(return_value=AsyncMock())
    mock_session.begin.return_value.__aenter__ = AsyncMock()
    mock_session.begin.return_value.__aexit__ = AsyncMock(return_value=None)

    mock_factory = MagicMock(return_value=mock_session)

    async def _fake_persist_orders(orders: list[dict[str, Any]], session: Any):
        del session
        return {UUID(str(order["id"])) for order in orders}

    mock_persist_orders = AsyncMock(side_effect=_fake_persist_orders)
    mock_persist_trades_batch = AsyncMock()

    monkeypatch.setattr(db_consumer_module, "AsyncSessionLocal", mock_factory)
    monkeypatch.setattr(db_consumer_module, "persist_orders", mock_persist_orders)
    monkeypatch.setattr(
        db_consumer_module, "persist_trades_batch", mock_persist_trades_batch
    )

    return SimpleNamespace(
        factory=mock_factory,
        session=mock_session,
        persist_orders=mock_persist_orders,
        persist_trades_batch=mock_persist_trades_batch,
    )


@pytest.mark.asyncio
async def test_flush_batch_empty_does_nothing(consumer, mock_db):
    """Flushing an empty batch should not interact with the database."""
    await consumer._flush_batch()
    mock_db.factory.assert_not_called()


@pytest.mark.asyncio
async def test_flush_batch_persists_market_data(consumer, mock_db):
    """Flushing should persist each item in the batch."""
    stock_id = str(uuid4())
    consumer.batch = [
        create_market_data(stock_id),
        create_market_data(stock_id),
    ]

    await consumer._flush_batch()

    mock_db.persist_orders.assert_awaited_once()
    assert len(mock_db.persist_orders.await_args.args[0]) == 2
    # No trades in test data, so persist_trades_batch should not be called.
    mock_db.persist_trades_batch.assert_not_called()


@pytest.mark.asyncio
async def test_flush_batch_persists_trades_when_present(consumer, mock_db):
    """Flushing should persist trades when they exist."""
    stock_id = str(uuid4())
    data = create_market_data(stock_id)
    data["trades"] = [
        {
            "price": "100.50",
            "quantity": "5",
            "buyer_order_id": str(uuid4()),
            "seller_order_id": str(uuid4()),
            "timestamp": "2025-01-01T00:00:00+00:00",
        }
    ]
    consumer.batch = [data]

    await consumer._flush_batch()

    mock_db.persist_orders.assert_awaited_once()
    mock_db.persist_trades_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_flush_batch_clears_batch(consumer, mock_db):
    """Flushing should clear the batch."""
    consumer.batch = [create_market_data(), create_market_data()]
    topic_partition = TopicPartition("market-data", 0)
    consumer.pending_offsets = {topic_partition: 43}

    await consumer._flush_batch()

    assert len(consumer.batch) == 0
    assert consumer.pending_offsets == {}


@pytest.mark.asyncio
async def test_flush_batch_updates_last_flush_time(consumer, mock_db):
    """Flushing should update last_flush timestamp."""
    consumer.batch = [create_market_data()]
    consumer.last_flush = 0  # Set to epoch.

    before = time.time()
    await consumer._flush_batch()
    after = time.time()

    assert consumer.last_flush >= before
    assert consumer.last_flush <= after


@pytest.mark.asyncio
async def test_flush_batch_raises_and_retains_batch_on_db_error(consumer, mock_db):
    """Flushing should keep uncommitted batches when persistence fails."""
    fake_consumer = SimpleNamespace(commit=AsyncMock())
    consumer.consumer = cast(AIOKafkaConsumer, fake_consumer)
    consumer.batch = [create_market_data()]
    topic_partition = TopicPartition("market-data", 0)
    consumer.pending_offsets = {topic_partition: 43}
    mock_db.persist_orders.side_effect = Exception("DB error")

    with pytest.raises(Exception, match="DB error"):
        await consumer._flush_batch()

    assert len(consumer.batch) == 1
    assert consumer.pending_offsets == {topic_partition: 43}
    fake_consumer.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_flush_batch_retries_before_success(mock_db):
    """Flushing should retry transient database errors before giving up."""
    consumer = MarketDataDBConsumer(
        batch_size=3,
        batch_timeout_ms=100,
        max_flush_retries=2,
        retry_backoff_ms=0,
    )
    consumer.batch = [create_market_data()]
    mock_db.persist_orders.side_effect = [Exception("transient"), set()]

    await consumer._flush_batch()

    assert mock_db.persist_orders.call_count == 2
    assert len(consumer.batch) == 0


@pytest.mark.asyncio
async def test_flush_batch_commits_offsets_after_success(consumer, mock_db):
    """Flushing should commit Kafka offsets after successful persistence."""
    fake_consumer = SimpleNamespace(commit=AsyncMock())
    consumer.consumer = cast(AIOKafkaConsumer, fake_consumer)
    consumer.batch = [create_market_data()]
    topic_partition = TopicPartition("market-data", 0)
    consumer.pending_offsets = {topic_partition: 43}

    await consumer._flush_batch()

    fake_consumer.commit.assert_awaited_once_with({topic_partition: 43})


@pytest.mark.asyncio
async def test_flush_batch_does_not_commit_offsets_on_db_error(consumer, mock_db):
    """Flushing should not commit Kafka offsets when persistence fails."""
    fake_consumer = SimpleNamespace(commit=AsyncMock())
    consumer.consumer = cast(AIOKafkaConsumer, fake_consumer)
    consumer.batch = [create_market_data()]
    consumer.pending_offsets = {TopicPartition("market-data", 0): 43}
    mock_db.persist_orders.side_effect = Exception("DB error")

    with pytest.raises(Exception, match="DB error"):
        await consumer._flush_batch()

    fake_consumer.commit.assert_not_awaited()


def test_batch_size_threshold(consumer):
    """Consumer should identify when batch size threshold is reached."""
    consumer.batch = [create_market_data() for _ in range(2)]
    consumer.last_flush = time.time()

    assert not consumer._should_flush()

    consumer.batch.append(create_market_data())
    assert consumer._should_flush()


def test_batch_timeout_threshold(consumer):
    """Consumer should identify when batch timeout is reached."""
    consumer.batch = [create_market_data()]
    consumer.last_flush = time.time()

    assert not consumer._should_flush()

    consumer.last_flush = time.time() - consumer.batch_timeout - 0.01
    assert consumer._should_flush()


def test_add_to_batch_tracks_highest_offsets(consumer):
    """Consumer should track the highest pending offset for each partition."""
    consumer._add_to_batch(create_market_data(), make_record(b"{}", offset=3))
    consumer._add_to_batch(create_market_data(), make_record(b"{}", offset=7))

    assert consumer.pending_offsets == {TopicPartition("market-data", 0): 8}


@pytest.mark.asyncio
async def test_start_disables_auto_commit(
    consumer,
    monkeypatch: pytest.MonkeyPatch,
):
    """Consumer should disable Kafka auto-commit."""
    use_fake_kafka(monkeypatch, [StopPolling()])

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.kwargs["enable_auto_commit"] is False
    assert fake_consumer.kwargs["auto_offset_reset"] == "earliest"
    assert fake_consumer.stopped is True


@pytest.mark.asyncio
async def test_start_flushes_partial_batch_after_timeout(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Consumer should flush partial batches even when the topic goes quiet."""
    consumer = MarketDataDBConsumer(
        batch_size=3,
        batch_timeout_ms=10,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )
    topic_partition = TopicPartition("market-data", 0)
    payload = orjson.dumps(create_market_data())
    use_fake_kafka(
        monkeypatch,
        [
            {topic_partition: [make_record(payload, offset=0)]},
            "sleep_empty",
            StopPolling(),
        ],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert mock_db.persist_orders.call_count == 1
    assert fake_consumer.commits == [{topic_partition: 1}]
    assert consumer.batch == []


@pytest.mark.asyncio
async def test_start_commits_empty_messages_without_persisting(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Consumer should commit empty Kafka records without adding them to a batch."""
    consumer = MarketDataDBConsumer(max_flush_retries=1, retry_backoff_ms=0)
    topic_partition = TopicPartition("market-data", 0)
    use_fake_kafka(
        monkeypatch,
        [
            {topic_partition: [make_record(None, offset=5)]},
            StopPolling(),
        ],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commits == [{topic_partition: 6}]
    mock_db.persist_orders.assert_not_called()


@pytest.mark.asyncio
async def test_start_commits_malformed_messages_without_persisting(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Consumer should skip and commit malformed Kafka records."""
    caplog.set_level("ERROR")
    consumer = MarketDataDBConsumer(max_flush_retries=1, retry_backoff_ms=0)
    topic_partition = TopicPartition("market-data", 0)
    use_fake_kafka(
        monkeypatch,
        [
            {topic_partition: [make_record(b"not json", offset=8)]},
            StopPolling(),
        ],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commits == [{topic_partition: 9}]
    assert "Skipping malformed market data Kafka message" in caplog.text
    mock_db.persist_orders.assert_not_called()


@pytest.mark.parametrize(
    "skipped_value",
    [None, b"not json"],
    ids=["empty", "malformed"],
)
@pytest.mark.asyncio
async def test_start_defers_skipped_offset_until_buffered_record_is_persisted(
    skipped_value: bytes | None,
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Commit a skipped record only after earlier buffered data is durable."""
    consumer = MarketDataDBConsumer(
        batch_size=50,
        batch_timeout_ms=60_000,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )
    topic_partition = TopicPartition("market-data", 0)
    valid_payload = orjson.dumps(create_market_data())
    use_fake_kafka(
        monkeypatch,
        [
            {
                topic_partition: [
                    make_record(valid_payload, offset=5),
                    make_record(skipped_value, offset=6),
                ]
            },
            StopPolling(),
        ],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    mock_db.persist_orders.assert_awaited_once()
    assert fake_consumer.commits == [{topic_partition: 7}]


@pytest.mark.asyncio
async def test_start_retains_skipped_offset_when_earlier_persistence_fails(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Leave skipped and buffered records uncommitted after a database failure."""
    consumer = MarketDataDBConsumer(
        batch_size=50,
        batch_timeout_ms=60_000,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )
    topic_partition = TopicPartition("market-data", 0)
    valid_payload = orjson.dumps(create_market_data())
    mock_db.persist_orders.side_effect = RuntimeError("database unavailable")
    use_fake_kafka(
        monkeypatch,
        [
            {
                topic_partition: [
                    make_record(valid_payload, offset=5),
                    make_record(b"not json", offset=6),
                ]
            },
            StopPolling(),
        ],
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commits == []
    assert fake_consumer.stopped is True
    assert consumer.pending_offsets == {topic_partition: 7}


@pytest.mark.asyncio
async def test_start_retries_kafka_connection_before_consuming(
    monkeypatch: pytest.MonkeyPatch,
):
    """Retry transient Kafka startup errors before giving up."""
    consumer = MarketDataDBConsumer(max_retries=3, retry_delay=0)
    use_fake_kafka(
        monkeypatch,
        [StopPolling()],
        start_errors=[RuntimeError("broker warming up")],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.start_attempts == 2
    assert fake_consumer.started is True
    assert fake_consumer.stopped is True


@pytest.mark.asyncio
async def test_start_stops_consumer_when_connection_retries_exhausted(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stop the Kafka client if all startup connection retries fail."""
    consumer = MarketDataDBConsumer(max_retries=2, retry_delay=0)
    use_fake_kafka(
        monkeypatch,
        [],
        start_errors=[RuntimeError("down 1"), RuntimeError("down 2")],
    )

    with pytest.raises(RuntimeError, match="down 2"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.start_attempts == 2
    assert fake_consumer.stopped is True
    assert consumer.consumer is None


@pytest.mark.asyncio
async def test_start_does_not_double_flush_on_mid_loop_failure(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Avoid retrying a failed flush in finally and still stop the consumer."""
    consumer = MarketDataDBConsumer(
        batch_size=1,
        batch_timeout_ms=60_000,
        max_flush_retries=2,
        retry_backoff_ms=0,
    )
    topic_partition = TopicPartition("market-data", 0)
    valid_payload = orjson.dumps(create_market_data())
    mock_db.persist_orders.side_effect = RuntimeError("overflow")
    use_fake_kafka(
        monkeypatch,
        [{topic_partition: [make_record(valid_payload, offset=10)]}],
    )

    with pytest.raises(RuntimeError, match="overflow"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    # Only the mid-loop flush ran (2 attempts), not a second flush in finally.
    assert mock_db.persist_orders.await_count == 2
    assert fake_consumer.commits == []
    assert fake_consumer.stopped is True
    assert consumer.consumer is None


@pytest.mark.asyncio
async def test_flush_batch_persists_order_updates_and_passes_known_ids(
    consumer, mock_db
):
    """Upsert order_updates first and pass their IDs to persist_trades."""
    stock_id = str(uuid4())
    buyer_id = str(uuid4())
    seller_id = str(uuid4())
    now = "2026-07-26T12:00:00+00:00"
    data = create_market_data(stock_id)
    data["order_updates"] = [
        {
            "id": buyer_id,
            "user_id": str(uuid4()),
            "stock_id": stock_id,
            "type": "LIMIT",
            "side": "BUY",
            "status": "FILLED",
            "price": "100.50",
            "quantity": "5",
            "filled_quantity": "5",
            "total_fee": "0",
            "time_in_force": "GTC",
            "client_order_id": "cid-buy",
            "created_at": now,
            "updated_at": now,
        },
        {
            "id": seller_id,
            "user_id": str(uuid4()),
            "stock_id": stock_id,
            "type": "LIMIT",
            "side": "SELL",
            "status": "FILLED",
            "price": "100.50",
            "quantity": "5",
            "filled_quantity": "5",
            "total_fee": "0",
            "time_in_force": "GTC",
            "client_order_id": "cid-sell",
            "created_at": now,
            "updated_at": now,
        },
    ]
    data["trades"] = [
        {
            "id": str(uuid4()),
            "price": "100.50",
            "quantity": "5",
            "buyer_order_id": buyer_id,
            "seller_order_id": seller_id,
            "timestamp": now,
        }
    ]
    consumer.batch = [data]

    await consumer._flush_batch()

    mock_db.persist_orders.assert_awaited_once()
    assert len(mock_db.persist_orders.await_args.args[0]) == 2
    mock_db.persist_trades_batch.assert_awaited_once()
    passed_known = mock_db.persist_trades_batch.await_args.kwargs["known_order_ids"]
    assert {str(oid) for oid in passed_known} == {buyer_id, seller_id}


@pytest.mark.asyncio
async def test_flush_batch_shares_known_order_ids_across_chunked_events(
    consumer, mock_db
):
    """Carry persisted order IDs across chunked order_updates and trade messages."""
    stock_id = str(uuid4())
    buyer_id = str(uuid4())
    seller_id = str(uuid4())
    now = "2026-07-26T12:00:00+00:00"
    orders_chunk = {
        "schema_version": 1,
        "stock_id": stock_id,
        "ticker": "TEST",
        "timestamp": now,
        "order_updates": [
            {
                "id": buyer_id,
                "user_id": str(uuid4()),
                "stock_id": stock_id,
                "type": "LIMIT",
                "side": "BUY",
                "status": "FILLED",
                "price": "100.50",
                "quantity": "5",
                "filled_quantity": "5",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": None,
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": seller_id,
                "user_id": str(uuid4()),
                "stock_id": stock_id,
                "type": "LIMIT",
                "side": "SELL",
                "status": "FILLED",
                "price": "100.50",
                "quantity": "5",
                "filled_quantity": "5",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": None,
                "created_at": now,
                "updated_at": now,
            },
        ],
        "trades": [],
    }
    trades_chunk = {
        "schema_version": 1,
        "stock_id": stock_id,
        "ticker": "TEST",
        "timestamp": now,
        "order_updates": [],
        "trades": [
            {
                "id": str(uuid4()),
                "price": "100.50",
                "quantity": "5",
                "buyer_order_id": buyer_id,
                "seller_order_id": seller_id,
                "timestamp": now,
            }
        ],
    }
    consumer.batch = [orders_chunk, trades_chunk]

    await consumer._flush_batch()

    mock_db.persist_orders.assert_awaited_once()
    assert len(mock_db.persist_orders.await_args.args[0]) == 2
    mock_db.persist_trades_batch.assert_awaited_once()
    passed_known = mock_db.persist_trades_batch.await_args.kwargs["known_order_ids"]
    assert {str(oid) for oid in passed_known} == {buyer_id, seller_id}


@pytest.mark.parametrize(
    "bad_payload",
    [
        {
            "schema_version": 2,
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "bids": [],
            "asks": [],
        },
        {"stock_id": "not-a-uuid", "ticker": "AAPL", "bids": [], "asks": []},
        {
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "bids": [{"price": "1E+30", "quantity": "1"}],
            "asks": [],
        },
        {
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "bids": [],
            "asks": [],
            "order_updates": [
                {
                    "id": str(uuid4()),
                    "user_id": str(uuid4()),
                    "stock_id": str(uuid4()),
                    "type": "LIMIT",
                    "side": "BUY",
                    "status": "FILLED",
                    "price": "100",
                    "quantity": "10",
                    "filled_quantity": "5",
                    "created_at": "2026-07-26T12:00:00+00:00",
                    "updated_at": "2026-07-26T12:00:00+00:00",
                }
            ],
        },
    ],
)
@pytest.mark.asyncio
async def test_semantic_invalid_market_data_skipped_without_blocking_neighbours(
    bad_payload: dict[str, Any],
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject semantically invalid events before batching while preserving valid ones."""
    consumer = MarketDataDBConsumer(
        batch_size=50,
        batch_timeout_ms=60_000,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )
    tp = TopicPartition("market-data", 0)
    valid_before = orjson.dumps(create_market_data())
    invalid_middle = orjson.dumps(bad_payload)
    valid_after = orjson.dumps(create_market_data())

    use_fake_kafka(
        monkeypatch,
        [
            {
                tp: [
                    make_record(valid_before, offset=10),
                    make_record(invalid_middle, offset=11),
                    make_record(valid_after, offset=12),
                ]
            },
            StopPolling(),
        ],
    )

    with pytest.raises(StopPolling):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    mock_db.persist_orders.assert_awaited_once()
    assert len(mock_db.persist_orders.await_args.args[0]) == 2
    assert fake_consumer.commits == [{tp: 13}]


@pytest.mark.asyncio
async def test_semantic_invalid_after_buffered_valid_stays_uncommitted_on_db_error(
    mock_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Never commit a semantically invalid offset ahead of a failed earlier batch."""
    consumer = MarketDataDBConsumer(
        batch_size=50,
        batch_timeout_ms=60_000,
        max_flush_retries=1,
        retry_backoff_ms=0,
    )
    tp = TopicPartition("market-data", 0)
    valid_payload = orjson.dumps(create_market_data())
    bad_payload = orjson.dumps(
        {
            "schema_version": 99,
            "stock_id": str(uuid4()),
            "ticker": "AAPL",
            "bids": [],
            "asks": [],
        }
    )
    mock_db.persist_orders.side_effect = RuntimeError("transient db disconnect")

    use_fake_kafka(
        monkeypatch,
        [
            {
                tp: [
                    make_record(valid_payload, offset=20),
                    make_record(bad_payload, offset=21),
                ]
            },
            StopPolling(),
        ],
    )

    with pytest.raises(RuntimeError, match="transient db disconnect"):
        await consumer.start()

    fake_consumer = FakeKafkaConsumer.last_instance
    assert fake_consumer is not None
    assert fake_consumer.commits == []
    assert fake_consumer.stopped is True


def test_coalesce_order_updates_preserves_monotonic_transitions():
    """Coalesce repeated order_ids monotonically without regressing terminal state."""
    stock_id = str(uuid4())
    user_id = str(uuid4())
    order_a = str(uuid4())
    order_b = str(uuid4())
    t0 = "2026-07-26T12:00:00+00:00"
    t1 = "2026-07-26T12:00:01+00:00"
    t2 = "2026-07-26T12:00:02+00:00"

    base_a = {
        "id": order_a,
        "user_id": user_id,
        "stock_id": stock_id,
        "type": "LIMIT",
        "side": "SELL",
        "price": "100.00",
        "quantity": "10",
        "total_fee": "0",
        "time_in_force": "GTC",
        "client_order_id": "cid-a",
        "created_at": t0,
    }
    base_b = {
        **base_a,
        "id": order_b,
        "client_order_id": "cid-b",
    }

    coalesced = coalesce_order_updates(
        [
            {**base_a, "status": "PENDING", "filled_quantity": "0", "updated_at": t0},
            {
                **base_a,
                "status": "PARTIALLY_FILLED",
                "filled_quantity": "4",
                "updated_at": t1,
            },
            {**base_a, "status": "FILLED", "filled_quantity": "10", "updated_at": t2},
            # Redelivered stale PENDING must not regress FILLED or filled_quantity.
            {**base_a, "status": "PENDING", "filled_quantity": "0", "updated_at": t0},
            # CANCELLED followed by FILLED must keep FILLED.
            {**base_b, "status": "CANCELLED", "filled_quantity": "2", "updated_at": t1},
            {**base_b, "status": "FILLED", "filled_quantity": "10", "updated_at": t2},
            {**base_b, "status": "CANCELLED", "filled_quantity": "2", "updated_at": t1},
        ]
    )

    assert len(coalesced) == 2
    by_id = {row["order_id"]: row for row in coalesced}
    row_a = by_id[UUID(order_a)]
    assert row_a["status"] == "FILLED"
    assert row_a["filled_quantity"] == Decimal(10)
    assert row_a["updated_at"] == datetime.fromisoformat(t2)

    row_b = by_id[UUID(order_b)]
    assert row_b["status"] == "FILLED"
    assert row_b["filled_quantity"] == Decimal(10)
    assert row_b["updated_at"] == datetime.fromisoformat(t2)


@pytest.mark.asyncio
async def test_persist_batch_executemany_coalescing_fk_order_and_idempotency_sqlite(
    monkeypatch: pytest.MonkeyPatch,
):
    """Execute batched executemany order upserts strictly before trade inserts."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @sa_event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: Any, connection_record: Any) -> None:
        del connection_record
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    monkeypatch.setattr(db_consumer_module, "AsyncSessionLocal", session_factory)

    stock_id = uuid4()
    user_id = uuid4()
    sell_id = uuid4()
    buy_1_id = uuid4()
    buy_2_id = uuid4()
    trade_1_id = uuid4()
    trade_2_id = uuid4()
    t0 = "2026-07-26T12:00:00+00:00"
    t1 = "2026-07-26T12:00:01+00:00"
    t2 = "2026-07-26T12:00:02+00:00"

    now_dt = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    async with session_factory() as session, session.begin():
        await session.execute(
            text("""
                INSERT INTO stock (
                    id, ticker, company_name, min_order_size,
                    max_order_size, price_precision, created_at, updated_at
                ) VALUES (
                    :id, :ticker, :company_name, :min_order_size,
                    :max_order_size, :price_precision, :created_at, :updated_at
                )
            """),
            {
                "id": stock_id.hex,
                "ticker": "AAPL",
                "company_name": "Apple Inc.",
                "min_order_size": 1,
                "max_order_size": 1000,
                "price_precision": 2,
                "created_at": now_dt,
                "updated_at": now_dt,
            },
        )

    # Batch mixes multiple updates to sell_id across events plus a chunked
    # trade-only event whose orders appeared in an earlier event.
    ev_rest = {
        "schema_version": 1,
        "stock_id": str(stock_id),
        "ticker": "AAPL",
        "timestamp": t0,
        "order_updates": [
            {
                "id": str(sell_id),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "LIMIT",
                "side": "SELL",
                "status": "PENDING",
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": "0",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "s-1",
                "created_at": t0,
                "updated_at": t0,
            }
        ],
        "trades": [],
    }
    ev_partial = {
        "schema_version": 1,
        "stock_id": str(stock_id),
        "ticker": "AAPL",
        "timestamp": t1,
        "order_updates": [
            {
                "id": str(sell_id),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "LIMIT",
                "side": "SELL",
                "status": "PARTIALLY_FILLED",
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": "4",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "s-1",
                "created_at": t0,
                "updated_at": t1,
            },
            {
                "id": str(buy_1_id),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "LIMIT",
                "side": "BUY",
                "status": "FILLED",
                "price": "100.00",
                "quantity": "4",
                "filled_quantity": "4",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "b-1",
                "created_at": t1,
                "updated_at": t1,
            },
        ],
        "trades": [
            {
                "id": str(trade_1_id),
                "price": "100.00",
                "quantity": "4",
                "buyer_order_id": str(buy_1_id),
                "seller_order_id": str(sell_id),
                "timestamp": t1,
            }
        ],
    }
    ev_fill_orders_chunk = {
        "schema_version": 1,
        "stock_id": str(stock_id),
        "ticker": "AAPL",
        "timestamp": t2,
        "order_updates": [
            {
                "id": str(sell_id),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "LIMIT",
                "side": "SELL",
                "status": "FILLED",
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": "10",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "s-1",
                "created_at": t0,
                "updated_at": t2,
            },
            {
                "id": str(buy_2_id),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "MARKET",
                "side": "BUY",
                "status": "FILLED",
                "price": None,
                "quantity": "6",
                "filled_quantity": "6",
                "total_fee": "0",
                "time_in_force": None,
                "client_order_id": None,
                "created_at": t2,
                "updated_at": t2,
            },
        ],
        "trades": [],
    }
    ev_fill_trades_chunk = {
        "schema_version": 1,
        "stock_id": str(stock_id),
        "ticker": "AAPL",
        "timestamp": t2,
        "order_updates": [],
        "trades": [
            {
                "id": str(trade_2_id),
                "price": "100.00",
                "quantity": "6",
                "buyer_order_id": str(buy_2_id),
                "seller_order_id": str(sell_id),
                "timestamp": t2,
            }
        ],
    }

    executed_sql: list[tuple[str, bool]] = []

    @sa_event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context
        executed_sql.append((statement.strip(), executemany))

    consumer = MarketDataDBConsumer()
    batch = [ev_rest, ev_partial, ev_fill_orders_chunk, ev_fill_trades_chunk]
    await consumer._persist_batch(batch)

    # Exactly two batched statements: orders executemany strictly before trades.
    assert len(executed_sql) == 2
    assert "INSERT INTO order_" in executed_sql[0][0]
    assert executed_sql[0][1] is True
    assert "INSERT INTO trade" in executed_sql[1][0]
    assert executed_sql[1][1] is True

    # Redelivering earlier + full batch must remain idempotent and monotonic.
    await consumer._persist_batch([ev_rest, ev_partial])

    async with session_factory() as session:
        order_rows = (
            (
                await session.execute(
                    text("SELECT id, status, filled_quantity FROM order_")
                )
            )
            .mappings()
            .all()
        )
        trade_rows = (
            (await session.execute(text("SELECT id, quantity FROM trade")))
            .mappings()
            .all()
        )

    orders_by_id = {UUID(row["id"]): row for row in order_rows}
    assert set(orders_by_id) == {sell_id, buy_1_id, buy_2_id}
    assert orders_by_id[sell_id]["status"] == "FILLED"
    assert Decimal(str(orders_by_id[sell_id]["filled_quantity"])) == Decimal(10)
    assert len(trade_rows) == 2
    assert {UUID(row["id"]) for row in trade_rows} == {trade_1_id, trade_2_id}
    await engine.dispose()


@pytest.mark.asyncio
async def test_persist_batch_legacy_trade_only_stubs_and_intra_batch_trade_dedup_sqlite(
    monkeypatch: pytest.MonkeyPatch,
):
    """Insert deduplicated fallback stubs before trades via executemany."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @sa_event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: Any, connection_record: Any) -> None:
        del connection_record
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(db_consumer_module, "AsyncSessionLocal", session_factory)

        stock_id = uuid4()
        shared_seller_id = uuid4()
        buyer_1_id = uuid4()
        buyer_2_id = uuid4()
        trade_1_id = uuid4()
        trade_2_id = uuid4()
        t0 = "2026-07-26T12:00:00+00:00"
        t1 = "2026-07-26T12:00:01+00:00"
        now_dt = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

        async with session_factory() as session, session.begin():
            await session.execute(
                text("""
                    INSERT INTO stock (
                        id, ticker, company_name, min_order_size,
                        max_order_size, price_precision, created_at, updated_at
                    ) VALUES (
                        :id, :ticker, :company_name, :min_order_size,
                        :max_order_size, :price_precision, :created_at, :updated_at
                    )
                """),
                {
                    "id": stock_id.hex,
                    "ticker": "AAPL",
                    "company_name": "Apple Inc.",
                    "min_order_size": 1,
                    "max_order_size": 1000,
                    "price_precision": 2,
                    "created_at": now_dt,
                    "updated_at": now_dt,
                },
            )

        # Legacy trade-only events (no order_updates): two trades share
        # shared_seller_id, and trade_1_id is duplicated within the same batch.
        legacy_event_1 = {
            "schema_version": 1,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "timestamp": t0,
            "order_updates": [],
            "trades": [
                {
                    "id": str(trade_1_id),
                    "price": "100.00",
                    "quantity": "4",
                    "buyer_order_id": str(buyer_1_id),
                    "seller_order_id": str(shared_seller_id),
                    "timestamp": t0,
                },
                {
                    "id": str(trade_2_id),
                    "price": "100.50",
                    "quantity": "6",
                    "buyer_order_id": str(buyer_2_id),
                    "seller_order_id": str(shared_seller_id),
                    "timestamp": t1,
                },
            ],
        }
        legacy_event_2 = {
            "schema_version": 1,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "timestamp": t1,
            "order_updates": [],
            "trades": [
                {
                    "id": str(trade_1_id),
                    "price": "100.00",
                    "quantity": "4",
                    "buyer_order_id": str(buyer_1_id),
                    "seller_order_id": str(shared_seller_id),
                    "timestamp": t0,
                },
            ],
        }

        executed_sql: list[tuple[str, int, bool]] = []

        @sa_event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _record_sql(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            del conn, cursor, context
            param_count = len(parameters) if executemany else 1
            executed_sql.append((statement.strip(), param_count, executemany))

        consumer = MarketDataDBConsumer()
        batch = [legacy_event_1, legacy_event_2]
        await consumer._persist_batch(batch)

        # Fallback order stubs must execute via executemany strictly before
        # trades, deduplicating both order_ids and trade_ids within the batch.
        assert len(executed_sql) == 2
        stub_stmt, stub_param_count, stub_executemany = executed_sql[0]
        trade_stmt, trade_param_count, trade_executemany = executed_sql[1]
        assert "INSERT INTO order_" in stub_stmt
        assert "ON CONFLICT (id) DO NOTHING" in stub_stmt
        assert stub_executemany is True
        assert stub_param_count == 3
        assert "INSERT INTO trade" in trade_stmt
        assert "ON CONFLICT (id) DO NOTHING" in trade_stmt
        assert trade_executemany is True
        assert trade_param_count == 2

        # Redelivering the same legacy batch must remain idempotent.
        await consumer._persist_batch(batch)

        async with session_factory() as session:
            order_rows = (
                (
                    await session.execute(
                        text("SELECT id, side, status, filled_quantity FROM order_")
                    )
                )
                .mappings()
                .all()
            )
            trade_rows = (
                (await session.execute(text("SELECT id, quantity FROM trade")))
                .mappings()
                .all()
            )

        orders_by_id = {UUID(row["id"]): row for row in order_rows}
        assert set(orders_by_id) == {buyer_1_id, buyer_2_id, shared_seller_id}
        assert orders_by_id[buyer_1_id]["side"] == "BUY"
        assert orders_by_id[buyer_2_id]["side"] == "BUY"
        assert orders_by_id[shared_seller_id]["side"] == "SELL"
        for row in orders_by_id.values():
            assert row["status"] == "PENDING"
            assert Decimal(str(row["filled_quantity"])) == Decimal(0)

        trades_by_id = {UUID(row["id"]): row for row in trade_rows}
        assert set(trades_by_id) == {trade_1_id, trade_2_id}
        assert Decimal(str(trades_by_id[trade_1_id]["quantity"])) == Decimal(4)
        assert Decimal(str(trades_by_id[trade_2_id]["quantity"])) == Decimal(6)
    finally:
        await engine.dispose()


def test_schema_sql_includes_trades_stock_time_index():
    """Ensure schema.sql defines the composite (stock_id, trade_time DESC) index."""
    schema_path = (
        Path(__file__).parents[2]
        / "src"
        / "order_book_simulator"
        / "database"
        / "schema.sql"
    )
    ddl = schema_path.read_text(encoding="utf-8")
    assert (
        "CREATE INDEX IF NOT EXISTS idx_trades_stock_time "
        "ON trade(stock_id, trade_time DESC);"
    ) in ddl


def test_orm_sql_enum_names_and_rejection_reason_match_schema_sql():
    """Verify ORM SqlEnum names and rejection_reason column match schema.sql."""
    schema_path = (
        Path(__file__).parents[2]
        / "src"
        / "order_book_simulator"
        / "database"
        / "schema.sql"
    )
    ddl = schema_path.read_text(encoding="utf-8")
    assert "'REJECTED'" in ddl
    assert "rejection_reason TEXT" in ddl

    type_enum = Order.__table__.c.type.type
    side_enum = Order.__table__.c.side.type
    status_enum = Order.__table__.c.status.type
    assert isinstance(type_enum, SqlEnum)
    assert isinstance(side_enum, SqlEnum)
    assert isinstance(status_enum, SqlEnum)
    assert type_enum.name == "order_type"
    assert side_enum.name == "order_side"
    assert status_enum.name == "order_status"
    assert "REJECTED" in status_enum.enums
    assert "rejection_reason" in Order.__table__.c
    assert Order.__table__.c.rejection_reason.nullable is True

    # Verify PostgreSQL and postgresql+asyncpg dialects compile the upsert SQL
    # cleanly with rejection_reason and PENDING ranked ahead of REJECTED.
    for dialect in (postgresql.dialect(), pg_asyncpg.dialect()):
        compiled = _UPSERT_ORDER_SQL.compile(dialect=dialect)
        sql_str = str(compiled)
        assert "rejection_reason" in sql_str
        assert "REJECTED" in sql_str
        assert "'PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED'" in sql_str
        status_case = sql_str[sql_str.index("status = CASE") :]
        assert status_case.index("WHEN order_.status = 'PENDING'") < status_case.index(
            "WHEN order_.status = 'REJECTED'"
        )
        assert compiled.params is not None
        assert "rejection_reason" in compiled.params


def test_coalesce_order_updates_rejected_monotonic_precedence():
    """Rank REJECTED strictly below PENDING and all other accepted statuses."""
    stock_id = str(uuid4())
    user_id = str(uuid4())
    alt_user_id = str(uuid4())
    pending_id = str(uuid4())
    upgraded_id = str(uuid4())
    filled_id = str(uuid4())
    partial_id = str(uuid4())
    cancelled_id = str(uuid4())
    rejected_only_id = str(uuid4())
    t0 = "2026-07-26T12:00:00+00:00"
    t1 = "2026-07-26T12:00:01+00:00"
    t2 = "2026-07-26T12:00:02+00:00"

    def _base(oid: str) -> dict[str, Any]:
        return {
            "id": oid,
            "user_id": user_id,
            "stock_id": stock_id,
            "type": "LIMIT",
            "side": "BUY",
            "price": "100.00",
            "quantity": "10",
            "total_fee": "0",
            "time_in_force": "GTC",
            "client_order_id": "accepted-cid",
            "created_at": t0,
        }

    def _conflicting_rejected(oid: str, updated_at: str) -> dict[str, Any]:
        return {
            "id": oid,
            "user_id": alt_user_id,
            "stock_id": stock_id,
            "type": "STOP",
            "side": "SELL",
            "price": "999.99",
            "quantity": "99",
            "filled_quantity": "0",
            "total_fee": "0",
            "status": "REJECTED",
            "time_in_force": "IOC",
            "client_order_id": "rejected-cid",
            "rejection_reason": "duplicate bad msg",
            "created_at": t1,
            "updated_at": updated_at,
        }

    coalesced = coalesce_order_updates(
        [
            # PENDING followed by conflicting duplicate-ID REJECTED must keep
            # PENDING status, rejection_reason=None, and all original metadata.
            {
                **_base(pending_id),
                "status": "PENDING",
                "filled_quantity": "0",
                "updated_at": t0,
            },
            _conflicting_rejected(pending_id, updated_at=t2),
            # REJECTED (even with later updated_at) followed by PENDING must
            # upgrade cleanly to PENDING with accepted metadata (no hybrid row).
            _conflicting_rejected(upgraded_id, updated_at=t2),
            {
                **_base(upgraded_id),
                "status": "PENDING",
                "filled_quantity": "0",
                "updated_at": t0,
            },
            # FILLED, PARTIALLY_FILLED, and CANCELLED stay protected.
            {
                **_base(filled_id),
                "status": "FILLED",
                "filled_quantity": "10",
                "updated_at": t0,
            },
            _conflicting_rejected(filled_id, updated_at=t1),
            {
                **_base(partial_id),
                "status": "PARTIALLY_FILLED",
                "filled_quantity": "4",
                "updated_at": t0,
            },
            _conflicting_rejected(partial_id, updated_at=t1),
            {
                **_base(cancelled_id),
                "status": "CANCELLED",
                "filled_quantity": "2",
                "updated_at": t0,
            },
            _conflicting_rejected(cancelled_id, updated_at=t1),
            # Standalone REJECTED preserves its status and reason.
            {
                **_base(rejected_only_id),
                "type": "STOP",
                "status": "REJECTED",
                "filled_quantity": "0",
                "rejection_reason": "STOP orders are not supported.",
                "updated_at": t0,
            },
        ]
    )

    by_id = {row["order_id"]: row for row in coalesced}

    for protected_id in (pending_id, upgraded_id):
        row = by_id[UUID(protected_id)]
        assert row["status"] == "PENDING"
        assert row["rejection_reason"] is None
        assert row["user_id"] == UUID(user_id)
        assert row["type"] == "LIMIT"
        assert row["side"] == "BUY"
        assert row["price"] == Decimal("100.00")
        assert row["quantity"] == Decimal(10)
        assert row["time_in_force"] == "GTC"
        assert row["client_order_id"] == "accepted-cid"
        assert row["created_at"] == datetime.fromisoformat(t0)
        assert row["updated_at"] == datetime.fromisoformat(t0)

    assert by_id[UUID(filled_id)]["status"] == "FILLED"
    assert by_id[UUID(filled_id)]["rejection_reason"] is None
    assert by_id[UUID(filled_id)]["user_id"] == UUID(user_id)
    assert by_id[UUID(partial_id)]["status"] == "PARTIALLY_FILLED"
    assert by_id[UUID(partial_id)]["rejection_reason"] is None
    assert by_id[UUID(partial_id)]["user_id"] == UUID(user_id)
    assert by_id[UUID(cancelled_id)]["status"] == "CANCELLED"
    assert by_id[UUID(cancelled_id)]["rejection_reason"] is None
    assert by_id[UUID(cancelled_id)]["user_id"] == UUID(user_id)
    assert by_id[UUID(rejected_only_id)]["status"] == "REJECTED"
    assert (
        by_id[UUID(rejected_only_id)]["rejection_reason"]
        == "STOP orders are not supported."
    )


@pytest.mark.asyncio
async def test_persist_rejected_orders_monotonically_in_sqlite():
    """Protect PENDING+ from duplicate REJECTED and upgrade REJECTED cleanly."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @sa_event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: Any, connection_record: Any) -> None:
        del connection_record
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )

        stock_id = uuid4()
        user_id = uuid4()
        alt_user_id = uuid4()
        pending_id = uuid4()
        upgraded_id = uuid4()
        rejected_only_id = uuid4()
        filled_id = uuid4()
        partial_id = uuid4()
        cancelled_id = uuid4()
        t0 = "2026-07-26T12:00:00+00:00"
        t1 = "2026-07-26T12:00:01+00:00"
        t2 = "2026-07-26T12:00:02+00:00"
        now_dt = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

        async with session_factory() as session, session.begin():
            await session.execute(
                text("""
                    INSERT INTO stock (
                        id, ticker, company_name, min_order_size,
                        max_order_size, price_precision, created_at, updated_at
                    ) VALUES (
                        :id, :ticker, :company_name, :min_order_size,
                        :max_order_size, :price_precision, :created_at, :updated_at
                    )
                """),
                {
                    "id": stock_id.hex,
                    "ticker": "AAPL",
                    "company_name": "Apple Inc.",
                    "min_order_size": 1,
                    "max_order_size": 1000,
                    "price_precision": 2,
                    "created_at": now_dt,
                    "updated_at": now_dt,
                },
            )

        def _accepted_update(
            oid: UUID,
            status: str,
            filled: str,
            updated_at: str = t0,
        ) -> dict[str, Any]:
            return {
                "id": str(oid),
                "user_id": str(user_id),
                "stock_id": str(stock_id),
                "type": "LIMIT",
                "side": "BUY",
                "status": status,
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": filled,
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "accepted-cid",
                "rejection_reason": None,
                "created_at": t0,
                "updated_at": updated_at,
            }

        def _rejected_update(
            oid: UUID,
            reason: str,
            updated_at: str = t2,
            total_fee: str = "0",
            filled_quantity: str = "0",
        ) -> dict[str, Any]:
            return {
                "id": str(oid),
                "user_id": str(alt_user_id),
                "stock_id": str(stock_id),
                "type": "STOP",
                "side": "SELL",
                "status": "REJECTED",
                "price": "999.99",
                "quantity": "99",
                "filled_quantity": filled_quantity,
                "total_fee": total_fee,
                "time_in_force": "IOC",
                "client_order_id": "rejected-cid",
                "rejection_reason": reason,
                "created_at": t1,
                "updated_at": updated_at,
            }

        # Batch 1: persist PENDING, FILLED, PARTIALLY_FILLED, CANCELLED, plus
        # an out-of-order REJECTED (with later updated_at) and a standalone REJECTED.
        async with session_factory() as session, session.begin():
            await persist_orders(
                [
                    _accepted_update(pending_id, "PENDING", "0", t0),
                    _accepted_update(filled_id, "FILLED", "10", t0),
                    _accepted_update(partial_id, "PARTIALLY_FILLED", "4", t0),
                    _accepted_update(cancelled_id, "CANCELLED", "2", t0),
                    _rejected_update(
                        upgraded_id,
                        "out-of-order duplicate",
                        t2,
                        total_fee="5.00",
                        filled_quantity="15",
                    ),
                    _rejected_update(
                        rejected_only_id, "STOP orders are not supported.", t0
                    ),
                ],
                session,
            )

        # Batch 2: duplicate-ID REJECTED (including spoofed positive total_fee
        # and filled_quantity) arrives for PENDING/FILLED/PARTIAL/CANCELLED,
        # while the accepted PENDING arrives for upgraded_id with earlier
        # updated_at.
        async with session_factory() as session, session.begin():
            await persist_orders(
                [
                    _rejected_update(
                        pending_id,
                        "duplicate bad msg",
                        t2,
                        total_fee="5.00",
                        filled_quantity="15",
                    ),
                    _rejected_update(
                        filled_id,
                        "duplicate bad msg",
                        t2,
                        total_fee="5.00",
                        filled_quantity="15",
                    ),
                    _rejected_update(
                        partial_id,
                        "duplicate bad msg",
                        t2,
                        total_fee="5.00",
                        filled_quantity="15",
                    ),
                    _rejected_update(
                        cancelled_id,
                        "duplicate bad msg",
                        t2,
                        total_fee="5.00",
                        filled_quantity="15",
                    ),
                    _accepted_update(upgraded_id, "PENDING", "0", t0),
                ],
                session,
            )

        async with session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, user_id, type, side, price, quantity, "
                            "filled_quantity, total_fee, status, time_in_force, "
                            "client_order_id, rejection_reason, created_at, "
                            "updated_at FROM order_"
                        )
                    )
                )
                .mappings()
                .all()
            )

        by_id = {UUID(row["id"]): row for row in rows}
        expected_created = datetime.fromisoformat(t0).replace(tzinfo=None)

        # Both pending_id (PENDING -> REJECTED) and upgraded_id (REJECTED -> PENDING)
        # must hold exact accepted metadata with no hybrid fields or reason.
        for oid in (pending_id, upgraded_id):
            row = by_id[oid]
            assert row["status"] == "PENDING"
            assert row["rejection_reason"] is None
            assert UUID(row["user_id"]) == user_id
            assert row["type"] == "LIMIT"
            assert row["side"] == "BUY"
            assert Decimal(str(row["price"])) == Decimal("100.00")
            assert Decimal(str(row["quantity"])) == Decimal(10)
            assert Decimal(str(row["filled_quantity"])) == Decimal(0)
            assert Decimal(str(row["total_fee"])) == Decimal(0)
            assert row["time_in_force"] == "GTC"
            assert row["client_order_id"] == "accepted-cid"
            assert datetime.fromisoformat(str(row["created_at"])) == expected_created
            assert datetime.fromisoformat(str(row["updated_at"])) == expected_created

        for oid, expected_status, expected_filled in (
            (filled_id, "FILLED", Decimal(10)),
            (partial_id, "PARTIALLY_FILLED", Decimal(4)),
            (cancelled_id, "CANCELLED", Decimal(2)),
        ):
            row = by_id[oid]
            assert row["status"] == expected_status
            assert Decimal(str(row["filled_quantity"])) == expected_filled
            assert Decimal(str(row["total_fee"])) == Decimal(0)
            assert row["rejection_reason"] is None
            assert UUID(row["user_id"]) == user_id
            assert row["type"] == "LIMIT"
            assert row["side"] == "BUY"
            assert Decimal(str(row["price"])) == Decimal("100.00")
            assert Decimal(str(row["quantity"])) == Decimal(10)
            assert row["time_in_force"] == "GTC"
            assert row["client_order_id"] == "accepted-cid"
            assert datetime.fromisoformat(str(row["created_at"])) == expected_created
            assert datetime.fromisoformat(str(row["updated_at"])) == expected_created

        assert by_id[rejected_only_id]["status"] == "REJECTED"
        assert (
            by_id[rejected_only_id]["rejection_reason"]
            == "STOP orders are not supported."
        )
    finally:
        await engine.dispose()
