import asyncio
import inspect
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import orjson
import pytest
from aiokafka import AIOKafkaConsumer, ConsumerRecord, TopicPartition
from aiokafka.consumer.group_coordinator import GroupCoordinator
from aiokafka.consumer.subscription_state import SubscriptionState
from aiokafka.errors import (
    BrokerResponseError,
    GroupAuthorizationFailedError,
    GroupCoordinatorNotAvailableError,
    GroupLoadInProgressError,
    IllegalGenerationError,
    InvalidCommitOffsetSizeError,
    KafkaConnectionError,
    KafkaError,
    NotCoordinatorForGroupError,
    OffsetMetadataTooLargeError,
    RebalanceInProgressError,
    RequestTimedOutError,
    TopicAuthorizationFailedError,
    UnknownError,
    UnknownMemberIdError,
)
from aiokafka.protocol.commit import OffsetCommitRequest, OffsetCommitResponse_v2
from aiokafka.protocol.group import HeartbeatRequest, HeartbeatResponse_v0

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching import matching_engine as matching_engine_module
from order_book_simulator.matching import order_consumer as order_consumer_module
from order_book_simulator.matching.matching_engine import (
    FencedWriteError,
    MatchingEngine,
)
from order_book_simulator.matching.order_consumer import (
    MAX_COMMIT_ATTEMPTS,
    OrderConsumer,
)
from order_book_simulator.multicast.multicast_publisher import MulticastPublisher


class InMemoryKafkaCluster:
    """In-memory single-partition Kafka log with durable committed offsets."""

    def __init__(self, topic: str = "orders") -> None:
        self.tp = TopicPartition(topic, 0)
        self.records: list[ConsumerRecord] = []
        self.committed_offset: int | None = None
        self.generation: int = 0

    def append(self, payload: dict[str, Any]) -> ConsumerRecord:
        """Append a JSON record to the partition log and return it."""
        offset = len(self.records)
        record = ConsumerRecord(
            topic=self.tp.topic,
            partition=self.tp.partition,
            offset=offset,
            timestamp=offset * 1000,
            timestamp_type=0,
            key=None,
            value=orjson.dumps(payload),
            checksum=None,
            serialized_key_size=-1,
            serialized_value_size=-1,
            headers=(),
        )
        self.records.append(record)
        return record


class ReplayableKafkaConsumer:
    """Fake AIOKafkaConsumer supporting seek, committed, and replay reads."""

    cluster: ClassVar[InMemoryKafkaCluster | None] = None
    stop_at_offset: ClassVar[int | None] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        assert self.__class__.cluster is not None
        self._cluster = self.__class__.cluster
        self._stop_at_offset = self.__class__.stop_at_offset
        self._cursor = 0
        self._coordinator: Any = SimpleNamespace(generation=-1)
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        """Start consuming from the committed offset or beginning."""
        self.started = True
        self._cluster.generation += 1
        if self._coordinator is not None:
            self._coordinator.generation = self._cluster.generation
        self._cursor = self._cluster.committed_offset or 0

    async def stop(self) -> None:
        """Mark the consumer as stopped."""
        self.stopped = True

    def assignment(self) -> set[TopicPartition]:
        """Return the assigned partition set."""
        return {self._cluster.tp}

    async def committed(self, tp: TopicPartition) -> int | None:
        """Return the last committed offset for the partition."""
        assert tp == self._cluster.tp
        return self._cluster.committed_offset

    async def beginning_offsets(
        self, partitions: list[TopicPartition]
    ) -> dict[TopicPartition, int]:
        """Return the earliest retained offset for each partition."""
        return dict.fromkeys(partitions, 0)

    def seek(self, tp: TopicPartition, offset: int) -> None:
        """Move the fetch cursor to an explicit offset."""
        assert tp == self._cluster.tp
        self._cursor = offset

    async def position(self, tp: TopicPartition) -> int:
        """Return the current fetch cursor position."""
        assert tp == self._cluster.tp
        return self._cursor

    async def getmany(
        self,
        *partitions: TopicPartition,
        timeout_ms: int = 0,
        max_records: int | None = None,
    ) -> dict[TopicPartition, list[ConsumerRecord]]:
        """Fetch a bounded batch from the current cursor."""
        del timeout_ms
        tp = partitions[0] if partitions else self._cluster.tp
        limit = max_records or 2
        end = min(len(self._cluster.records), self._cursor + limit)
        batch = self._cluster.records[self._cursor : end]
        self._cursor = end
        return {tp: batch}

    async def commit(
        self,
        offsets: dict[TopicPartition, int] | None = None,
    ) -> None:
        """Commit explicit partition offsets or the current cursor offset."""
        if offsets is not None:
            if self._cluster.tp in offsets:
                self._cluster.committed_offset = offsets[self._cluster.tp]
            return
        self._cluster.committed_offset = self._cursor

    def __aiter__(self) -> ReplayableKafkaConsumer:
        return self

    async def __anext__(self) -> ConsumerRecord:
        upper_bound = (
            len(self._cluster.records)
            if self._stop_at_offset is None
            else min(self._stop_at_offset, len(self._cluster.records))
        )
        if self._cursor >= upper_bound:
            raise StopAsyncIteration
        record = self._cluster.records[self._cursor]
        self._cursor += 1
        return record


def _build_order_log(
    aapl_id: UUID,
    msft_id: UUID,
) -> list[dict[str, Any]]:
    """Build a deterministic multi-stock log exercising matching and cancels."""
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    sell_1_id = str(uuid4())
    sell_2_id = str(uuid4())
    sell_3_id = str(uuid4())
    msft_bid_id = str(uuid4())
    cross_buy_id = str(uuid4())

    return [
        # Offset 0: MSFT resting bid (stays resting across restart).
        {
            "type": "order",
            "id": msft_bid_id,
            "stock_id": str(msft_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "15",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        },
        # Offset 1: AAPL FIFO sell #1 at 100.
        {
            "type": "order",
            "id": sell_1_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
        },
        # Offset 2: AAPL FIFO sell #2 at 100 (second in queue).
        {
            "type": "order",
            "id": sell_2_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=3)).isoformat(),
        },
        # Offset 3: AAPL resting sell #3 at 101 (cancelled at offset 5).
        {
            "type": "order",
            "id": sell_3_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "101.00",
            "quantity": "5",
            "gateway_received_at": (base + timedelta(seconds=4)).isoformat(),
        },
        # Offset 4: AAPL crossing buy that fills sell #1 and partially fills
        # sell #2 (crash target for downstream failure tests).
        {
            "type": "order",
            "id": cross_buy_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "14",
            "gateway_received_at": (base + timedelta(seconds=5)).isoformat(),
        },
        # Offset 5: Cancel resting sell #3.
        {
            "type": "cancel",
            "order_id": sell_3_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "cancelled_at": (base + timedelta(seconds=6)).isoformat(),
        },
        # Offset 6: Final AAPL bid resting below the remaining ask.
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "99.50",
            "quantity": "8",
            "gateway_received_at": (base + timedelta(seconds=7)).isoformat(),
        },
    ]


async def _capture_state(
    engine: MatchingEngine,
    stock_ids: list[UUID],
) -> dict[str, Any]:
    """Capture in-memory book state, Redis caches, and analytics streams."""
    state: dict[str, Any] = {}
    for stock_id in stock_ids:
        book = engine.order_books[stock_id]
        resting_bids = {
            str(price): [(order.id, order.quantity) for order in level.orders.values()]
            for price, level in book.bid_levels.items()
        }
        resting_asks = {
            str(price): [(order.id, order.quantity) for order in level.orders.values()]
            for price, level in book.ask_levels.items()
        }
        stream_entries = await order_book_cache.redis.xrange(
            f"market_data:{stock_id}", min="-", max="+"
        )
        state[str(stock_id)] = {
            "resting_bids": resting_bids,
            "resting_asks": resting_asks,
            "current_seq": book.delta_buffer.current_sequence,
            "snapshot": await order_book_cache.get_order_book(stock_id),
            "redis_seq": await order_book_cache.get_current_delta_sequence_number(
                stock_id
            ),
            "deltas": await order_book_cache.get_deltas_since(stock_id, 0),
            "trades": await order_book_cache.get_trades(stock_id, limit=100),
            "analytics_seqs": [entry[1]["sequence_number"] for entry in stream_entries],
        }
    return state


async def _wipe_redis_keys(stock_ids: list[UUID]) -> None:
    """Clear all Redis keys for the given stocks."""
    keys: list[str] = []
    for stock_id in stock_ids:
        keys.extend(
            [
                f"order_book:{stock_id}",
                f"deltas:{stock_id}",
                f"delta_seq:{stock_id}",
                f"trades:{stock_id}",
                f"market_data:{stock_id}",
                f"market_data_trades:{stock_id}",
                f"matcher:fence:{stock_id}",
            ]
        )
    await order_book_cache.redis.delete(*keys)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash_point",
    [
        "after_store_order_book_and_deltas",
        "after_kafka_publish",
        "before_commit",
    ],
)
async def test_crash_and_restart_matches_uninterrupted_run(
    crash_point: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Recover identically after a crash at every downstream write boundary."""
    aapl_id = uuid4()
    msft_id = uuid4()
    stock_ids = [aapl_id, msft_id]
    payloads = _build_order_log(aapl_id, msft_id)

    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        ReplayableKafkaConsumer,
    )

    # 1. Baseline uninterrupted run.
    baseline_cluster = InMemoryKafkaCluster()
    for payload in payloads:
        baseline_cluster.append(payload)
    ReplayableKafkaConsumer.cluster = baseline_cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    baseline_producer = AsyncMock()
    baseline_analytics = MarketDataAnalytics(order_book_cache.redis)
    baseline_engine = MatchingEngine(baseline_producer, baseline_analytics)
    baseline_consumer = OrderConsumer(matching_engine=baseline_engine)
    await baseline_consumer.start()
    expected_state = await _capture_state(baseline_engine, stock_ids)

    # Sanity check: offset 4 produced two fills (10 against sell #1, 4 against
    # sell #2) and left 6 remaining on sell #2.
    assert len(expected_state[str(aapl_id)]["trades"]) == 2
    assert expected_state[str(aapl_id)]["resting_asks"] == {
        "100.00": [(UUID(payloads[2]["id"]), Decimal(6))]
    }

    # 2. Reset Redis and run with an injected crash while processing offset 4.
    await _wipe_redis_keys(stock_ids)
    crash_cluster = InMemoryKafkaCluster()
    for payload in payloads:
        crash_cluster.append(payload)
    ReplayableKafkaConsumer.cluster = crash_cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    crash_producer = AsyncMock()
    crash_analytics = MarketDataAnalytics(order_book_cache.redis)
    crash_engine = MatchingEngine(crash_producer, crash_analytics)
    crash_consumer = OrderConsumer(matching_engine=crash_engine)

    # Inject the failure on the crossing buy order (5th order overall, offset 4).
    aapl_calls = {"store_order_book_and_deltas": 0}
    original_store_book_and_deltas = order_book_cache.store_order_book_and_deltas
    original_record_analytics = crash_analytics.record_state_from_order_book

    async def failing_store_book_and_deltas(
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        **kwargs: Any,
    ) -> bool:
        applied = await original_store_book_and_deltas(
            stock_id, snapshot, deltas, **kwargs
        )
        if stock_id == aapl_id:
            aapl_calls["store_order_book_and_deltas"] += 1
            if (
                crash_point == "after_store_order_book_and_deltas"
                and aapl_calls["store_order_book_and_deltas"] == 4
            ):
                raise RuntimeError("injected crash after store_order_book_and_deltas")
        return applied

    if crash_point == "after_store_order_book_and_deltas":
        monkeypatch.setattr(
            order_book_cache,
            "store_order_book_and_deltas",
            failing_store_book_and_deltas,
        )
    elif crash_point == "after_kafka_publish":
        publish_count = {"n": 0}

        async def failing_send_and_wait(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            publish_count["n"] += 1
            if publish_count["n"] == 5:
                raise RuntimeError("injected crash after kafka publish")

        crash_producer.send_and_wait.side_effect = failing_send_and_wait
    elif crash_point == "before_commit":
        analytics_count = {"n": 0}

        async def failing_analytics(*args: Any, **kwargs: Any) -> None:
            await original_record_analytics(*args, **kwargs)
            analytics_count["n"] += 1
            if analytics_count["n"] == 5:
                raise RuntimeError("injected crash before commit")

        monkeypatch.setattr(
            crash_analytics, "record_state_from_order_book", failing_analytics
        )

    with pytest.raises(RuntimeError, match="injected crash"):
        await crash_consumer.start()

    # Offsets 0..3 were committed; offset 4 stayed uncommitted.
    assert crash_cluster.committed_offset == 4

    # 3. Restore normal cache methods and restart with a brand-new engine.
    monkeypatch.setattr(
        order_book_cache,
        "store_order_book_and_deltas",
        original_store_book_and_deltas,
    )

    recovered_producer = AsyncMock()
    recovered_analytics = MarketDataAnalytics(order_book_cache.redis)
    recovered_engine = MatchingEngine(recovered_producer, recovered_analytics)
    recovered_consumer = OrderConsumer(matching_engine=recovered_engine)
    await recovered_consumer.start()

    assert crash_cluster.committed_offset == len(payloads)
    # Only the 3 uncommitted messages (offsets 4, 5, 6) should have emitted
    # Kafka market-data messages after recovery.
    assert recovered_producer.send_and_wait.call_count == 3

    recovered_state = await _capture_state(recovered_engine, stock_ids)
    assert recovered_state == expected_state


@pytest.mark.asyncio
async def test_empty_redis_restart_rebuilds_cache_for_quiet_stocks(
    monkeypatch: pytest.MonkeyPatch,
):
    """Restore Redis snapshot and delta history even when Redis restarts empty."""
    aapl_id = uuid4()
    msft_id = uuid4()
    stock_ids = [aapl_id, msft_id]
    payloads = _build_order_log(aapl_id, msft_id)

    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        ReplayableKafkaConsumer,
    )

    cluster = InMemoryKafkaCluster()
    for payload in payloads:
        cluster.append(payload)
    ReplayableKafkaConsumer.cluster = cluster

    # Run through offset 3 (MSFT bid + 3 AAPL sells), then stop cleanly.
    ReplayableKafkaConsumer.stop_at_offset = 4
    first_engine = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    await OrderConsumer(matching_engine=first_engine).start()
    assert cluster.committed_offset == 4

    # Wipe Redis completely (simulates Redis restart with no persisted volume).
    await _wipe_redis_keys(stock_ids)
    assert await order_book_cache.get_order_book(msft_id) is None
    assert await order_book_cache.get_current_delta_sequence_number(msft_id) == 0

    # Restart with a fresh engine and finish consuming offsets 4..6 (AAPL only).
    ReplayableKafkaConsumer.stop_at_offset = None
    recovered_engine = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    await OrderConsumer(matching_engine=recovered_engine).start()

    # MSFT had zero live orders after restart, yet its Redis snapshot, deltas,
    # and sequence watermark were restored during startup replay.
    msft_snapshot = await order_book_cache.get_order_book(msft_id)
    assert msft_snapshot is not None
    assert msft_snapshot["bids"] == [
        {"price": "200.00", "quantity": "15", "order_count": 1}
    ]
    assert await order_book_cache.get_current_delta_sequence_number(msft_id) == 1
    msft_deltas = await order_book_cache.get_deltas_since(msft_id, 0)
    assert msft_deltas is not None
    assert len(msft_deltas) == 1

    # AAPL also has contiguous delta sequence numbers from 1 through the end.
    aapl_deltas = await order_book_cache.get_deltas_since(aapl_id, 0)
    assert aapl_deltas is not None
    assert [d["sequence_number"] for d in aapl_deltas] == list(
        range(1, len(aapl_deltas) + 1)
    )


@pytest.mark.asyncio
async def test_replay_handles_rejected_and_duplicate_orders_idempotently(
    monkeypatch: pytest.MonkeyPatch,
):
    """Ignore duplicate order IDs and skip domain-rejected orders during replay."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    first_order_id = str(uuid4())

    cluster = InMemoryKafkaCluster()
    # Offset 0: valid resting order.
    cluster.append(
        {
            "type": "order",
            "id": first_order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    # Offset 1: domain-invalid STOP order (committed via OrderRejectionError).
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "STOP",
            "price": "100.00",
            "quantity": "5",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    # Offset 2: duplicate of offset 0.
    cluster.append(
        {
            "type": "order",
            "id": first_order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
        }
    )
    # Offset 3: live duplicate after restart.
    cluster.append(
        {
            "type": "order",
            "id": first_order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=3)).isoformat(),
        }
    )

    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        ReplayableKafkaConsumer,
    )
    ReplayableKafkaConsumer.cluster = cluster
    cluster.committed_offset = 3
    ReplayableKafkaConsumer.stop_at_offset = None

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    assert cluster.committed_offset == 4
    # Offset 3 was a duplicate order ID, so zero live publishes were emitted.
    producer.send_and_wait.assert_not_awaited()
    book = engine.order_books[stock_id]
    assert book.delta_buffer.current_sequence == 1
    assert list(book.order_id_to_order.keys()) == [UUID(first_order_id)]
    assert book.order_id_to_order[UUID(first_order_id)].quantity == Decimal(10)


@pytest.mark.asyncio
async def test_replay_stall_raises_instead_of_skipping_committed_offsets(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail fast when replay stalls instead of syncing an incomplete book."""
    stock_id = uuid4()
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = 2

    class StalledConsumer(ReplayableKafkaConsumer):
        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del timeout_ms, max_records
            tp = partitions[0] if partitions else self._cluster.tp
            return {tp: []}

    StalledConsumer.cluster = cluster
    StalledConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", StalledConsumer)

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="Startup replay stalled"):
        await OrderConsumer(matching_engine=engine).start()

    assert await order_book_cache.get_order_book(stock_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("beginning_offset", [2, 5, 8])
async def test_truncated_orders_log_fails_fast_on_startup_replay(
    beginning_offset: int,
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise on partial, complete, or past-committed log truncation."""
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = 5

    class TruncatedConsumer(ReplayableKafkaConsumer):
        async def beginning_offsets(self, partitions):
            return dict.fromkeys(partitions, beginning_offset)

    TruncatedConsumer.cluster = cluster
    TruncatedConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", TruncatedConsumer)

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="truncated orders topic"):
        await OrderConsumer(matching_engine=engine).start()


@pytest.mark.asyncio
async def test_delayed_assignment_poll_rewinds_prefetched_records(
    monkeypatch: pytest.MonkeyPatch,
):
    """Rewind records fetched while waiting for initial partition assignment."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    class DelayedAssignmentConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._assigned = False

        def assignment(self) -> set[TopicPartition]:
            return {self._cluster.tp} if self._assigned else set()

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            self._assigned = True
            return await super().getmany(
                *partitions, timeout_ms=timeout_ms, max_records=max_records
            )

    DelayedAssignmentConsumer.cluster = cluster
    DelayedAssignmentConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", DelayedAssignmentConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    assert cluster.committed_offset == 1
    assert stock_id in engine.order_books
    assert engine.order_books[stock_id].delta_buffer.current_sequence == 1


@pytest.mark.asyncio
async def test_offset_zero_crash_with_dirty_redis_recovers_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
):
    """Recover cleanly when crashing before committing the very first offset."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    # Clean cold start commits baseline offset 0, then first order writes
    # snapshot & delta seq 1 to Redis before crashing on Kafka publish.
    failing_producer = AsyncMock()
    failing_producer.send_and_wait.side_effect = RuntimeError("broker timeout")
    first_engine = MatchingEngine(
        failing_producer, MarketDataAnalytics(order_book_cache.redis)
    )
    with pytest.raises(RuntimeError, match="broker timeout"):
        await OrderConsumer(matching_engine=first_engine).start()
    assert cluster.committed_offset == 0
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 1

    # Restart resumes live from committed offset 0 without duplicating deltas.
    recovered_producer = AsyncMock()
    recovered_engine = MatchingEngine(
        recovered_producer, MarketDataAnalytics(order_book_cache.redis)
    )
    await OrderConsumer(matching_engine=recovered_engine).start()

    assert cluster.committed_offset == 1
    recovered_producer.send_and_wait.assert_awaited_once()
    deltas = await order_book_cache.get_deltas_since(stock_id, 0)
    assert deltas is not None
    assert [d["sequence_number"] for d in deltas] == [1]


@pytest.mark.asyncio
async def test_missing_committed_offset_with_existing_redis_seq_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed if committed offsets are missing while Redis holds delta_seq."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    # First run processes and commits offset 0, leaving delta_seq in Redis.
    first_engine = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    await OrderConsumer(matching_engine=first_engine).start()
    assert cluster.committed_offset == 1
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 1

    # Simulate Kafka expiring the consumer group's committed offsets.
    cluster.committed_offset = None

    # Restart refuses to replay offset 0 as live traffic against newer Redis state.
    recovered_producer = AsyncMock()
    recovered_engine = MatchingEngine(
        recovered_producer, MarketDataAnalytics(order_book_cache.redis)
    )
    with pytest.raises(RuntimeError, match="no committed Kafka offsets"):
        await OrderConsumer(matching_engine=recovered_engine).start()

    assert cluster.committed_offset is None
    recovered_producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_assignment_on_startup_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise RuntimeError if no partitions are assigned after startup polls."""
    cluster = InMemoryKafkaCluster()

    class EmptyAssignmentConsumer(ReplayableKafkaConsumer):
        def assignment(self) -> set[TopicPartition]:
            return set()

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            return {}

    EmptyAssignmentConsumer.cluster = cluster
    EmptyAssignmentConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", EmptyAssignmentConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(
        RuntimeError,
        match=(
            "OrderConsumer started with no assigned partitions; "
            "refusing to process without replay"
        ),
    ):
        await OrderConsumer(matching_engine=engine).start()


@pytest.mark.asyncio
async def test_mid_run_rebalance_replays_committed_offsets_before_live_messages(
    monkeypatch: pytest.MonkeyPatch,
):
    """Rebuild cleared order books via replay after a mid-run Kafka rebalance."""
    stock_id = uuid4()
    sell_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": sell_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.append(
        {
            "type": "cancel",
            "order_id": sell_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )

    class RebalancingKafkaConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None
            self._triggered_rebalance = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned({self._cluster.tp})

        async def __anext__(self) -> ConsumerRecord:
            # Simulate a rebalance after offset 0 has been committed and before
            # offset 1 (the cancel of sell_id) is processed live.
            if (
                not self._triggered_rebalance
                and self._cluster.committed_offset == 1
                and self.listener is not None
            ):
                self._triggered_rebalance = True
                await self.listener.on_partitions_revoked({self._cluster.tp})
                self.listener.on_partitions_assigned({self._cluster.tp})
            return await super().__anext__()

    RebalancingKafkaConsumer.cluster = cluster
    RebalancingKafkaConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", RebalancingKafkaConsumer
    )

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    # Both offset 0 (initial live) and offset 1 (post-rebalance live cancel)
    # committed and published once each without dropping or duplicating.
    assert cluster.committed_offset == 2
    assert producer.send_and_wait.call_count == 2
    book = engine.order_books[stock_id]
    assert sell_id not in {str(oid) for oid in book.order_id_to_order}
    assert book.ask_levels == {}
    assert book.delta_buffer.current_sequence == 2


@pytest.mark.asyncio
async def test_malformed_cancel_timestamp_skipped_and_missing_uses_record_ts(
    monkeypatch: pytest.MonkeyPatch,
):
    """Skip malformed cancelled_at and fall back to Kafka timestamp when omitted."""
    stock_id = uuid4()
    order_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    # Malformed cancelled_at should be skipped cleanly (committed, not crash).
    cluster.append(
        {
            "type": "cancel",
            "order_id": order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "cancelled_at": "not-an-iso-timestamp",
        }
    )
    # Valid cancel omitting cancelled_at derives timestamp from record.timestamp.
    cancel_record = cluster.append(
        {
            "type": "cancel",
            "order_id": order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
        }
    )

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    assert cluster.committed_offset == 3
    deltas = await order_book_cache.get_deltas_since(stock_id, 0)
    assert deltas is not None
    assert len(deltas) == 2
    assert deltas[-1]["delta_type"] == "LEVEL_REMOVE"
    assert deltas[-1]["timestamp"] == cancel_record.timestamp / 1000


@pytest.mark.asyncio
async def test_startup_replay_seeds_multicast_sequences_before_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Seed multicast sequences during replay before on_ready starts heartbeats."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 1

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    call_order: list[str] = []
    mock_multicast = MagicMock(spec=MulticastPublisher)
    mock_multicast.seed_sequence.side_effect = lambda sym, seq: call_order.append(
        f"seed:{sym}:{seq}"
    )

    async def on_ready() -> None:
        call_order.append("on_ready")

    engine = MatchingEngine(
        AsyncMock(),
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, mock_multicast),
    )
    await OrderConsumer(matching_engine=engine, on_ready=on_ready).start()

    assert call_order == ["seed:AAPL:1", "on_ready"]


@pytest.mark.asyncio
async def test_mid_replay_rebalance_restarts_replay_before_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Restart replay cleanly after a mid-replay rebalance before calling on_ready."""
    stock_id = uuid4()
    sell_1_id = str(uuid4())
    sell_2_id = str(uuid4())
    sell_3_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    for idx, (order_id, price) in enumerate(
        [(sell_1_id, "100.00"), (sell_2_id, "101.00"), (sell_3_id, "102.00")]
    ):
        cluster.append(
            {
                "type": "order",
                "id": order_id,
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "SELL",
                "order_type": "LIMIT",
                "price": price,
                "quantity": "10",
                "gateway_received_at": (base + timedelta(seconds=idx)).isoformat(),
            }
        )
    # Offset 3: live cancel targeting the third committed sell.
    cluster.append(
        {
            "type": "cancel",
            "order_id": sell_3_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "cancelled_at": (base + timedelta(seconds=3)).isoformat(),
        }
    )
    cluster.committed_offset = 3

    class MidReplayRebalancingConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None
            self._replay_fetches = 0
            self._rebalanced = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned({self._cluster.tp})

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            self._replay_fetches += 1
            if (
                not self._rebalanced
                and self._replay_fetches == 2
                and self.listener is not None
            ):
                self._rebalanced = True
                await self.listener.on_partitions_revoked({self._cluster.tp})
                self.listener.on_partitions_assigned({self._cluster.tp})
                # Mirror aiokafka resetting the fetch cursor to committed_offset.
                self._cursor = self._cluster.committed_offset or 0
                tp = partitions[0] if partitions else self._cluster.tp
                return {tp: []}
            return await super().getmany(
                *partitions, timeout_ms=timeout_ms, max_records=max_records
            )

    MidReplayRebalancingConsumer.cluster = cluster
    MidReplayRebalancingConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", MidReplayRebalancingConsumer
    )

    mock_multicast = MagicMock(spec=MulticastPublisher)
    producer = AsyncMock()
    engine = MatchingEngine(
        producer,
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, mock_multicast),
    )

    ready_observations: list[dict[str, Any]] = []
    consumer: OrderConsumer | None = None

    async def on_ready() -> None:
        assert consumer is not None
        book = engine.order_books.get(stock_id)
        ready_observations.append(
            {
                "in_memory_seq": book.delta_buffer.current_sequence if book else 0,
                "in_memory_orders": len(book.order_id_to_order) if book else 0,
                "redis_seq": await order_book_cache.get_current_delta_sequence_number(
                    stock_id
                ),
                "seed_calls": list(mock_multicast.seed_sequence.call_args_list),
                "generations_equal": (
                    consumer._replayed_generation == consumer._rebalance_generation
                ),
            }
        )

    consumer = OrderConsumer(matching_engine=engine, on_ready=on_ready)
    await consumer.start()

    assert len(ready_observations) == 1
    assert ready_observations[0]["in_memory_seq"] == 3
    assert ready_observations[0]["in_memory_orders"] == 3
    assert ready_observations[0]["redis_seq"] == 3
    assert len(ready_observations[0]["seed_calls"]) == 1
    assert ready_observations[0]["seed_calls"][0].args == ("AAPL", 3)
    assert ready_observations[0]["generations_equal"] is True

    # Live offset 3 cancelled sell_3 against the rebuilt book.
    assert cluster.committed_offset == 4
    producer.send_and_wait.assert_awaited_once()
    final_book = engine.order_books[stock_id]
    assert final_book.delta_buffer.current_sequence == 4
    assert UUID(sell_3_id) not in final_book.order_id_to_order
    assert len(final_book.order_id_to_order) == 2


@pytest.mark.asyncio
async def test_unstable_mid_replay_rebalances_fail_closed_before_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed without invoking on_ready if rebalances never stabilise."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    for idx in range(3):
        cluster.append(
            {
                "type": "order",
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "SELL",
                "order_type": "LIMIT",
                "price": f"{100 + idx}.00",
                "quantity": "10",
                "gateway_received_at": (base + timedelta(seconds=idx)).isoformat(),
            }
        )
    cluster.committed_offset = 3

    class AlwaysRebalancingConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned({self._cluster.tp})

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del timeout_ms, max_records
            if self.listener is not None:
                await self.listener.on_partitions_revoked({self._cluster.tp})
                self.listener.on_partitions_assigned({self._cluster.tp})
            self._cursor = self._cluster.committed_offset or 0
            tp = partitions[0] if partitions else self._cluster.tp
            return {tp: []}

    AlwaysRebalancingConsumer.cluster = cluster
    AlwaysRebalancingConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", AlwaysRebalancingConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await OrderConsumer(matching_engine=engine, on_ready=on_ready).start()

    on_ready.assert_not_awaited()
    assert engine.order_books == {}


@pytest.mark.asyncio
async def test_delayed_assignment_with_listener_replays_once_without_redundant_pass(
    monkeypatch: pytest.MonkeyPatch,
):
    """Avoid a redundant second replay when assignment completes inside getmany."""
    stock_id = uuid4()
    sell_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": sell_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.append(
        {
            "type": "cancel",
            "order_id": sell_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    cluster.committed_offset = 1

    class DelayedListenerConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None
            self._assigned = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        def assignment(self) -> set[TopicPartition]:
            return {self._cluster.tp} if self._assigned else set()

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            if not self._assigned:
                self._assigned = True
                if self.listener is not None:
                    self.listener.on_partitions_assigned({self._cluster.tp})
            return await super().getmany(
                *partitions, timeout_ms=timeout_ms, max_records=max_records
            )

    DelayedListenerConsumer.cluster = cluster
    DelayedListenerConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", DelayedListenerConsumer
    )

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    sync_calls = 0
    original_sync = engine.sync_state_to_cache

    async def spy_sync(*args: Any, **kwargs: Any) -> bool:
        nonlocal sync_calls
        sync_calls += 1
        return await original_sync(*args, **kwargs)

    monkeypatch.setattr(engine, "sync_state_to_cache", spy_sync)

    consumer = OrderConsumer(matching_engine=engine)
    replay_calls = 0
    original_replay = consumer._replay_committed_orders

    async def spy_replay() -> None:
        nonlocal replay_calls
        replay_calls += 1
        await original_replay()

    monkeypatch.setattr(consumer, "_replay_committed_orders", spy_replay)

    await consumer.start()

    assert replay_calls == 1
    assert sync_calls == 1
    assert cluster.committed_offset == 2
    producer.send_and_wait.assert_awaited_once()
    book = engine.order_books[stock_id]
    assert book.delta_buffer.current_sequence == 2
    assert book.ask_levels == {}


@pytest.mark.asyncio
async def test_rebalance_during_cache_sync_retries_without_dict_mutation_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """Retry replay cleanly if a rebalance clears order_books during cache sync."""
    aapl_id = uuid4()
    msft_id = uuid4()
    aapl_sell_id = str(uuid4())
    msft_buy_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": aapl_sell_id,
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.append(
        {
            "type": "order",
            "id": msft_buy_id,
            "stock_id": str(msft_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "15",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    cluster.committed_offset = 2

    class ListenerAwareConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned({self._cluster.tp})

    ListenerAwareConsumer.cluster = cluster
    ListenerAwareConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ListenerAwareConsumer
    )

    mock_multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        AsyncMock(),
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, mock_multicast),
    )

    ready_observations: list[dict[str, Any]] = []
    consumer: OrderConsumer | None = None

    async def on_ready() -> None:
        assert consumer is not None
        ready_observations.append(
            {
                "books": set(engine.order_books.keys()),
                "aapl_seq": engine.order_books[aapl_id].delta_buffer.current_sequence,
                "msft_seq": engine.order_books[msft_id].delta_buffer.current_sequence,
                "aapl_redis_seq": (
                    await order_book_cache.get_current_delta_sequence_number(aapl_id)
                ),
                "msft_redis_seq": (
                    await order_book_cache.get_current_delta_sequence_number(msft_id)
                ),
                "generations_equal": (
                    consumer._replayed_generation == consumer._rebalance_generation
                ),
            }
        )

    consumer = OrderConsumer(matching_engine=engine, on_ready=on_ready)

    original_replace = order_book_cache.replace_order_book_and_deltas
    replace_calls = 0
    rebalanced = False

    async def rebalancing_replace(
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        current_sequence: int,
        **kwargs: Any,
    ) -> bool:
        nonlocal replace_calls, rebalanced
        replace_calls += 1
        applied = await original_replace(
            stock_id, snapshot, deltas, current_sequence, **kwargs
        )
        if not rebalanced:
            rebalanced = True
            assert consumer is not None
            consumer._handle_partitions_revoked({cluster.tp})
            consumer._handle_partitions_assigned({cluster.tp})
        return applied

    monkeypatch.setattr(
        order_book_cache,
        "replace_order_book_and_deltas",
        rebalancing_replace,
    )

    await consumer.start()

    # First pass aborted right after the 1st book (rebalance fired during its
    # write, so book 2 was not written); retry pass synced both books cleanly.
    assert replace_calls == 3
    assert mock_multicast.seed_sequence.call_count == 2
    assert len(ready_observations) == 1
    assert ready_observations[0]["books"] == {aapl_id, msft_id}
    assert ready_observations[0]["aapl_seq"] == 1
    assert ready_observations[0]["msft_seq"] == 1
    assert ready_observations[0]["aapl_redis_seq"] == 1
    assert ready_observations[0]["msft_redis_seq"] == 1
    assert ready_observations[0]["generations_equal"] is True
    assert set(engine.order_books.keys()) == {aapl_id, msft_id}
    assert UUID(aapl_sell_id) in engine.order_books[aapl_id].order_id_to_order
    assert UUID(msft_buy_id) in engine.order_books[msft_id].order_id_to_order


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rebalance_point",
    ["committed", "redis_scan", "baseline_commit"],
)
async def test_rebalance_during_replay_preflight_retries_cleanly(
    rebalance_point: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Retry replay cleanly when a rebalance fires during replay preflight."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    counts = {"committed": 0, "scan": 0, "baseline_commit": 0}

    class PreflightRebalancingConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None
            self._rebalanced = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned({self._cluster.tp})

        async def committed(self, tp: TopicPartition) -> int | None:
            counts["committed"] += 1
            result = await super().committed(tp)
            if (
                rebalance_point == "committed"
                and not self._rebalanced
                and self.listener is not None
            ):
                self._rebalanced = True
                await self.listener.on_partitions_revoked({self._cluster.tp})
                self.listener.on_partitions_assigned({self._cluster.tp})
            return result

        async def commit(
            self,
            offsets: dict[TopicPartition, int] | None = None,
        ) -> None:
            if offsets is not None:
                counts["baseline_commit"] += 1
            await super().commit(offsets)
            if (
                offsets is not None
                and rebalance_point == "baseline_commit"
                and not self._rebalanced
                and self.listener is not None
            ):
                self._rebalanced = True
                await self.listener.on_partitions_revoked({self._cluster.tp})
                self.listener.on_partitions_assigned({self._cluster.tp})

    PreflightRebalancingConsumer.cluster = cluster
    PreflightRebalancingConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", PreflightRebalancingConsumer
    )

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))

    ready_generations_equal: list[bool] = []
    consumer: OrderConsumer | None = None

    async def on_ready() -> None:
        assert consumer is not None
        ready_generations_equal.append(
            consumer._replayed_generation == consumer._rebalance_generation
        )

    consumer = OrderConsumer(matching_engine=engine, on_ready=on_ready)

    rebalanced_scan = False
    original_has_cached = consumer._has_cached_delta_sequences

    async def spy_has_cached_delta_sequences() -> bool:
        nonlocal rebalanced_scan
        counts["scan"] += 1
        result = await original_has_cached()
        if rebalance_point == "redis_scan" and not rebalanced_scan:
            rebalanced_scan = True
            assert consumer is not None
            consumer._handle_partitions_revoked({cluster.tp})
            consumer._handle_partitions_assigned({cluster.tp})
        return result

    monkeypatch.setattr(
        consumer,
        "_has_cached_delta_sequences",
        spy_has_cached_delta_sequences,
    )

    await consumer.start()

    assert counts["committed"] == 2
    assert counts["baseline_commit"] == 1
    assert counts["scan"] == (2 if rebalance_point == "redis_scan" else 1)
    assert ready_generations_equal == [True]
    assert cluster.committed_offset == 1
    producer.send_and_wait.assert_awaited_once()
    assert engine.order_books[stock_id].delta_buffer.current_sequence == 1


@pytest.mark.asyncio
async def test_revocation_during_cache_sync_does_not_overwrite_new_owner_redis_state(
    monkeypatch: pytest.MonkeyPatch,
):
    """Abort cache sync on revocation so a new owner's Redis state is never regressed."""
    aapl_id = uuid4()
    msft_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    tp0 = TopicPartition("orders", 0)
    tp1 = TopicPartition("orders", 1)

    p0_records = [
        ConsumerRecord(
            topic="orders",
            partition=0,
            offset=0,
            timestamp=0,
            timestamp_type=0,
            key=None,
            value=orjson.dumps(
                {
                    "type": "order",
                    "id": str(uuid4()),
                    "stock_id": str(aapl_id),
                    "ticker": "AAPL",
                    "side": "SELL",
                    "order_type": "LIMIT",
                    "price": "100.00",
                    "quantity": "10",
                    "gateway_received_at": base.isoformat(),
                }
            ),
            checksum=None,
            serialized_key_size=-1,
            serialized_value_size=-1,
            headers=(),
        )
    ]
    p1_records = [
        ConsumerRecord(
            topic="orders",
            partition=1,
            offset=0,
            timestamp=1000,
            timestamp_type=0,
            key=None,
            value=orjson.dumps(
                {
                    "type": "order",
                    "id": str(uuid4()),
                    "stock_id": str(msft_id),
                    "ticker": "MSFT",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "price": "200.00",
                    "quantity": "15",
                    "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
                }
            ),
            checksum=None,
            serialized_key_size=-1,
            serialized_value_size=-1,
            headers=(),
        )
    ]
    records_by_tp = {tp0: p0_records, tp1: p1_records}
    committed_by_tp = {tp0: 1, tp1: 1}
    assigned_partitions: set[TopicPartition] = {tp0, tp1}

    class TwoPartitionRebalanceConsumer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            self.listener: Any = None
            self._cursors = {tp0: 1, tp1: 1}

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        async def start(self) -> None:
            if self.listener is not None:
                self.listener.on_partitions_assigned(set(assigned_partitions))

        async def stop(self) -> None:
            pass

        def assignment(self) -> set[TopicPartition]:
            return set(assigned_partitions)

        async def committed(self, tp: TopicPartition) -> int | None:
            return committed_by_tp[tp]

        async def beginning_offsets(
            self, partitions: list[TopicPartition]
        ) -> dict[TopicPartition, int]:
            return dict.fromkeys(partitions, 0)

        def seek(self, tp: TopicPartition, offset: int) -> None:
            self._cursors[tp] = offset

        async def position(self, tp: TopicPartition) -> int:
            return self._cursors[tp]

        async def getmany(
            self,
            *partitions: TopicPartition,
            timeout_ms: int = 0,
            max_records: int | None = None,
        ) -> dict[TopicPartition, list[ConsumerRecord]]:
            del timeout_ms, max_records
            tp = partitions[0]
            cursor = self._cursors[tp]
            batch = records_by_tp[tp][cursor:]
            self._cursors[tp] = len(records_by_tp[tp])
            return {tp: batch}

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            del offsets

        def __aiter__(self) -> TwoPartitionRebalanceConsumer:
            return self

        async def __anext__(self) -> ConsumerRecord:
            raise StopAsyncIteration

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", TwoPartitionRebalanceConsumer
    )

    mock_multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        AsyncMock(),
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, mock_multicast),
    )
    consumer = OrderConsumer(matching_engine=engine)

    new_owner_msft_snapshot = {
        "bids": [{"price": "205.00", "quantity": "40", "order_count": 2}],
        "asks": [],
    }
    original_replace = order_book_cache.replace_order_book_and_deltas
    consumer1_replaced_stocks: list[UUID] = []
    revoked = False

    async def handoff_replace(
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        current_sequence: int,
        **kwargs: Any,
    ) -> bool:
        nonlocal revoked
        consumer1_replaced_stocks.append(stock_id)
        applied = await original_replace(
            stock_id, snapshot, deltas, current_sequence, **kwargs
        )
        if not revoked:
            revoked = True
            # Revoke both partitions, hand tp1 (MSFT) to consumer 2, and
            # reassign only tp0 (AAPL) back to consumer 1.
            consumer._handle_partitions_revoked({tp0, tp1})
            assigned_partitions.clear()
            assigned_partitions.add(tp0)
            # Consumer 2 advances MSFT in Redis to sequence 5.
            await original_replace(msft_id, new_owner_msft_snapshot, [], 5)
            consumer._handle_partitions_assigned({tp0})
        return applied

    monkeypatch.setattr(
        order_book_cache,
        "replace_order_book_and_deltas",
        handoff_replace,
    )

    await consumer.start()

    # Consumer 1 synced AAPL (aborted) then retried AAPL only; it never wrote MSFT.
    assert consumer1_replaced_stocks == [aapl_id, aapl_id]
    assert await order_book_cache.get_current_delta_sequence_number(msft_id) == 5
    assert await order_book_cache.get_order_book(msft_id) == new_owner_msft_snapshot
    assert [call.args for call in mock_multicast.seed_sequence.call_args_list] == [
        ("AAPL", 1)
    ]
    assert set(engine.order_books.keys()) == {aapl_id}


@pytest.mark.asyncio
async def test_replay_v1_journal_rejects_over_padded_decimal_identically_to_main(
    monkeypatch: pytest.MonkeyPatch,
):
    """Keep rejecting >8-scale trailing-zero decimals on v1 replay and live reads."""
    stock_id = uuid4()
    sell_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    cluster = InMemoryKafkaCluster()
    # Offset 0: valid resting sell at 100.00.
    cluster.append(
        {
            "type": "order",
            "id": sell_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    # Offset 1: committed v1 order with 9 fractional digits (rejected on main).
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.000000000",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    # Offset 2: committed v1 order with massively padded trailing zeros.
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100." + "0" * 66_000,
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
        }
    )
    # Offset 3: live over-padded crossing buy after replay.
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.000000000",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=3)).isoformat(),
        }
    )
    cluster.committed_offset = 3

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    assert cluster.committed_offset == 4
    producer.send_and_wait.assert_not_awaited()
    book = engine.order_books[stock_id]
    assert book.delta_buffer.current_sequence == 1
    assert list(book.order_id_to_order.keys()) == [UUID(sell_id)]
    assert book.order_id_to_order[UUID(sell_id)].quantity == Decimal(10)


@pytest.mark.asyncio
async def test_partial_missing_committed_offset_with_existing_redis_seq_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed when any assigned partition lacks a committed offset and Redis has delta_seq."""
    stock_id = uuid4()
    tp0 = TopicPartition("orders", 0)
    tp1 = TopicPartition("orders", 1)

    # Seed an existing delta_seq:* watermark in Redis.
    await order_book_cache.replace_order_book_and_deltas(
        stock_id, {"bids": [], "asks": []}, [], 1
    )

    commit_calls: list[Any] = []

    class PartialMissingCommittedConsumer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def assignment(self) -> set[TopicPartition]:
            return {tp0, tp1}

        async def committed(self, tp: TopicPartition) -> int | None:
            return {tp0: 0, tp1: None}[tp]

        async def beginning_offsets(
            self, partitions: list[TopicPartition]
        ) -> dict[TopicPartition, int]:
            return dict.fromkeys(partitions, 0)

        def seek(self, tp: TopicPartition, offset: int) -> None:
            del tp, offset

        async def getmany(
            self, *partitions: TopicPartition, timeout_ms: int = 0
        ) -> dict[TopicPartition, list[ConsumerRecord]]:
            del partitions, timeout_ms
            return {}

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commit_calls.append(offsets)

        def __aiter__(self) -> PartialMissingCommittedConsumer:
            return self

        async def __anext__(self) -> ConsumerRecord:
            raise StopAsyncIteration

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", PartialMissingCommittedConsumer
    )

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="no committed Kafka offsets"):
        await OrderConsumer(matching_engine=engine).start()

    assert commit_calls == []
    producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("committed_offset", [None, 0])
async def test_truncated_orders_log_fails_before_cold_start_baseline_commit(
    committed_offset: int | None,
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail fast on beginning_offset > 0 before committing any cold-start baseline."""
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = committed_offset
    commit_calls: list[Any] = []

    class TruncatedColdStartConsumer(ReplayableKafkaConsumer):
        async def beginning_offsets(
            self, partitions: list[TopicPartition]
        ) -> dict[TopicPartition, int]:
            return dict.fromkeys(partitions, 5)

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commit_calls.append(offsets)
            await super().commit(offsets)

    TruncatedColdStartConsumer.cluster = cluster
    TruncatedColdStartConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", TruncatedColdStartConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="truncated orders topic"):
        await OrderConsumer(matching_engine=engine).start()

    assert commit_calls == []
    assert cluster.committed_offset == committed_offset


@pytest.mark.asyncio
async def test_empty_redis_restart_restores_recent_trades_and_analytics_depth(
    monkeypatch: pytest.MonkeyPatch,
):
    """Restore bounded recent trades and analytics depth after an empty-Redis restart."""
    aapl_id = uuid4()
    msft_id = uuid4()
    stock_ids = [aapl_id, msft_id]
    payloads = _build_order_log(aapl_id, msft_id)

    monkeypatch.setattr(
        order_consumer_module,
        "AIOKafkaConsumer",
        ReplayableKafkaConsumer,
    )

    cluster = InMemoryKafkaCluster()
    for payload in payloads:
        cluster.append(payload)
    ReplayableKafkaConsumer.cluster = cluster

    # Run all 7 messages (including AAPL fills at offset 4) and commit them.
    ReplayableKafkaConsumer.stop_at_offset = None
    first_analytics = MarketDataAnalytics(order_book_cache.redis)
    first_engine = MatchingEngine(AsyncMock(), first_analytics)
    await OrderConsumer(matching_engine=first_engine).start()
    assert cluster.committed_offset == len(payloads)

    expected_aapl_trades = await order_book_cache.get_trades(aapl_id, limit=100)
    expected_aapl_depth = await first_analytics.get_market_depth(aapl_id)
    expected_msft_depth = await first_analytics.get_market_depth(msft_id)
    assert len(expected_aapl_trades) == 2

    # Wipe Redis completely (simulating Redis restart with no persistence).
    await _wipe_redis_keys(stock_ids)
    assert await order_book_cache.get_trades(aapl_id, limit=100) == []
    assert await first_analytics.get_market_depth(aapl_id) == {}
    assert await first_analytics.get_market_depth(msft_id) == {}

    # Restart with a fresh engine and zero new live orders; replay restores all.
    recovered_analytics = MarketDataAnalytics(order_book_cache.redis)
    recovered_engine = MatchingEngine(AsyncMock(), recovered_analytics)
    await OrderConsumer(matching_engine=recovered_engine).start()

    restored_aapl_trades = await order_book_cache.get_trades(aapl_id, limit=100)
    assert restored_aapl_trades == expected_aapl_trades
    assert await recovered_analytics.get_market_depth(aapl_id) == expected_aapl_depth
    assert await recovered_analytics.get_market_depth(msft_id) == expected_msft_depth


@pytest.mark.asyncio
async def test_sync_state_to_cache_revocation_fences_analytics_and_multicast(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stop immediately on revocation before analytics write or multicast seed."""
    stock_a = uuid4()
    stock_b = uuid4()
    analytics = MarketDataAnalytics(order_book_cache.redis)
    mock_multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        AsyncMock(),
        analytics,
        multicast_publisher=cast(MulticastPublisher, mock_multicast),
    )

    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    for stock_id, ticker in ((stock_a, "AAPL"), (stock_b, "MSFT")):
        await engine.process_order(
            {
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": ticker,
                "side": "BUY",
                "order_type": "LIMIT",
                "price": "100.00",
                "quantity": "10",
                "gateway_received_at": base.isoformat(),
            },
            publish=False,
        )

    still_owned = True
    analytics_stocks: list[UUID] = []
    original_record = analytics.record_state_from_order_book

    async def revoking_record(*args: Any, **kwargs: Any) -> None:
        nonlocal still_owned
        analytics_stocks.append(kwargs["stock_id"])
        await original_record(*args, **kwargs)
        # Revoke right after analytics finishes for stock_a, before seed_sequence.
        still_owned = False

    monkeypatch.setattr(analytics, "record_state_from_order_book", revoking_record)

    await engine.sync_state_to_cache(should_continue=lambda: still_owned)

    assert analytics_stocks == [stock_a]
    mock_multicast.seed_sequence.assert_not_called()
    assert await order_book_cache.get_order_book(stock_b) is None


@pytest.mark.asyncio
async def test_revocation_with_stale_subscription_assignment_waits_before_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Block on_ready until on_partitions_assigned finishes after revocation."""
    cluster = InMemoryKafkaCluster()
    # Committed offset 0 exercises the empty-replay fast path where an
    # unguarded retry would prematurely call on_ready while revoked.
    cluster.committed_offset = 0
    events: list[str] = []

    class SubscriptionRebalanceConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._subscription = SubscriptionState()
            self._revoked_once = False
            self._rebalance_polls = 0

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del pattern
            self._subscription.subscribe(topics=set(topics), listener=listener)

        def assignment(self) -> set[TopicPartition]:
            return set(self._subscription.assigned_partitions())

        async def start(self) -> None:
            await super().start()
            self._subscription.assign_from_subscribed({self._cluster.tp})
            if self._subscription.listener is not None:
                self._subscription.listener.on_partitions_assigned({self._cluster.tp})

        async def committed(self, tp: TopicPartition) -> int | None:
            offset = await super().committed(tp)
            if not self._revoked_once:
                self._revoked_once = True
                # Real aiokafka marks reassignment_in_progress=True while
                # keeping assigned_partitions() populated with old partitions.
                self._subscription.begin_reassignment()
                assert self._subscription.reassignment_in_progress is True
                assert self.assignment() == {self._cluster.tp}
                events.append("revoked")
                if self._subscription.listener is not None:
                    res = self._subscription.listener.on_partitions_revoked(
                        {self._cluster.tp}
                    )
                    if inspect.isawaitable(res):
                        await res
            return offset

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            if self._subscription.reassignment_in_progress:
                self._rebalance_polls += 1
                events.append(f"rebalance_poll_{self._rebalance_polls}")
                if self._rebalance_polls < 2:
                    return {}
                self._subscription.assign_from_subscribed({self._cluster.tp})
                events.append("assigned")
                if self._subscription.listener is not None:
                    self._subscription.listener.on_partitions_assigned(
                        {self._cluster.tp}
                    )
                return {}
            return {}

    SubscriptionRebalanceConsumer.cluster = cluster
    SubscriptionRebalanceConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", SubscriptionRebalanceConsumer
    )

    async def on_ready() -> None:
        events.append("on_ready")

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine, on_ready=on_ready)
    await consumer.start()

    assert events == [
        "revoked",
        "rebalance_poll_1",
        "rebalance_poll_2",
        "assigned",
        "on_ready",
    ]


@pytest.mark.asyncio
async def test_unfinished_reassignment_fails_closed_without_calling_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed and never call on_ready if reassignment never completes."""
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = 0

    class StuckReassignmentConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._subscription = SubscriptionState()
            self._revoked_once = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del pattern
            self._subscription.subscribe(topics=set(topics), listener=listener)

        def assignment(self) -> set[TopicPartition]:
            return set(self._subscription.assigned_partitions())

        async def start(self) -> None:
            await super().start()
            self._subscription.assign_from_subscribed({self._cluster.tp})
            if self._subscription.listener is not None:
                self._subscription.listener.on_partitions_assigned({self._cluster.tp})

        async def committed(self, tp: TopicPartition) -> int | None:
            offset = await super().committed(tp)
            if not self._revoked_once:
                self._revoked_once = True
                self._subscription.begin_reassignment()
                if self._subscription.listener is not None:
                    res = self._subscription.listener.on_partitions_revoked(
                        {self._cluster.tp}
                    )
                    if inspect.isawaitable(res):
                        await res
            return offset

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            return {}

    StuckReassignmentConsumer.cluster = cluster
    StuckReassignmentConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", StuckReassignmentConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await OrderConsumer(matching_engine=engine, on_ready=on_ready).start()

    on_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_consumer_delayed_cache_sync_is_fenced_out_by_new_owner(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fence out an in-flight replace_order_book_and_deltas after handoff."""
    msft_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    bid_1_id = str(uuid4())
    bid_2_id = str(uuid4())
    bid_3_id = str(uuid4())
    bid_4_id = str(uuid4())

    cluster = InMemoryKafkaCluster()
    # Offset 0 (committed): MSFT bid #1 -> seq 1.
    for idx, (oid, price, qty) in enumerate(
        [
            (bid_1_id, "200.00", "15"),
            (bid_2_id, "201.00", "20"),
            (bid_3_id, "202.00", "25"),
            (bid_4_id, "203.00", "30"),
        ]
    ):
        cluster.append(
            {
                "type": "order",
                "id": oid,
                "stock_id": str(msft_id),
                "ticker": "MSFT",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": price,
                "quantity": qty,
                "gateway_received_at": (base + timedelta(seconds=idx)).isoformat(),
            }
        )
    # Offset 4 (live): cancel bid #4 -> advances MSFT to seq 5.
    cluster.append(
        {
            "type": "cancel",
            "order_id": bid_4_id,
            "stock_id": str(msft_id),
            "ticker": "MSFT",
            "cancelled_at": (base + timedelta(seconds=4)).isoformat(),
        }
    )
    cluster.committed_offset = 1

    active_owner: dict[str, int] = {"consumer_id": 1}
    consumer_counter = {"next": 0}

    class OwnershipAwareConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            consumer_counter["next"] += 1
            self.consumer_id = consumer_counter["next"]
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        def assignment(self) -> set[TopicPartition]:
            if active_owner["consumer_id"] == self.consumer_id:
                return {self._cluster.tp}
            return set()

        async def start(self) -> None:
            await super().start()
            if self.listener is not None and self.assignment():
                self.listener.on_partitions_assigned(self.assignment())

    OwnershipAwareConsumer.cluster = cluster
    OwnershipAwareConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", OwnershipAwareConsumer
    )

    analytics1 = MarketDataAnalytics(order_book_cache.redis)
    analytics1_spy = AsyncMock(wraps=analytics1.record_state_from_order_book)
    monkeypatch.setattr(analytics1, "record_state_from_order_book", analytics1_spy)
    multicast1 = MagicMock(spec=MulticastPublisher)
    engine1 = MatchingEngine(
        AsyncMock(),
        analytics1,
        multicast_publisher=cast(MulticastPublisher, multicast1),
    )
    consumer1 = OrderConsumer(matching_engine=engine1)

    analytics2 = MarketDataAnalytics(order_book_cache.redis)
    multicast2 = MagicMock(spec=MulticastPublisher)
    engine2 = MatchingEngine(
        AsyncMock(),
        analytics2,
        multicast_publisher=cast(MulticastPublisher, multicast2),
    )
    consumer2 = OrderConsumer(matching_engine=engine2)

    consumer1_suspended = asyncio.Event()
    resume_consumer1_write = asyncio.Event()
    original_replace = order_book_cache.replace_order_book_and_deltas
    suspended_once = False

    async def suspending_replace(
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        current_sequence: int,
        **kwargs: Any,
    ) -> bool:
        nonlocal suspended_once
        if (
            not suspended_once
            and stock_id == msft_id
            and kwargs.get("fence_token") == 1
        ):
            suspended_once = True
            consumer1_suspended.set()
            await resume_consumer1_write.wait()
        return await original_replace(
            stock_id, snapshot, deltas, current_sequence, **kwargs
        )

    monkeypatch.setattr(
        order_book_cache,
        "replace_order_book_and_deltas",
        suspending_replace,
    )

    # Start Consumer 1 and pause it mid-flight inside replace_order_book_and_deltas.
    task1 = asyncio.create_task(consumer1.start())
    await asyncio.wait_for(consumer1_suspended.wait(), timeout=2.0)

    # Transfer partition ownership to Consumer 2; Consumer 2 replays offset 0
    # (acquiring fence_token=2) and processes live orders + cancel up to seq 5.
    active_owner["consumer_id"] = 2
    await consumer2.start()

    owner2_snapshot = await order_book_cache.get_order_book(msft_id)
    assert owner2_snapshot is not None
    assert await order_book_cache.get_current_delta_sequence_number(msft_id) == 5
    owner2_stream = await order_book_cache.redis.xrange(
        f"market_data:{msft_id}", min="-", max="+"
    )
    assert [entry[1]["sequence_number"] for entry in owner2_stream][-1] == "5"

    # Now resume Consumer 1's stale in-flight write (fence_token=1).
    resume_consumer1_write.set()
    with pytest.raises(FencedWriteError, match="fenced out"):
        await task1

    # Redis must still hold Consumer 2's seq 5 snapshot and contiguous deltas.
    assert await order_book_cache.get_current_delta_sequence_number(msft_id) == 5
    assert await order_book_cache.get_order_book(msft_id) == owner2_snapshot
    stored_deltas = await order_book_cache.get_deltas_since(msft_id, 0)
    assert stored_deltas is not None
    assert [d["sequence_number"] for d in stored_deltas] == [1, 2, 3, 4, 5]

    # Consumer 1 must NOT have seeded multicast or written analytics for MSFT.
    multicast1.seed_sequence.assert_not_called()
    analytics1_spy.assert_not_awaited()
    final_stream = await order_book_cache.redis.xrange(
        f"market_data:{msft_id}", min="-", max="+"
    )
    assert final_stream == owner2_stream


@pytest.mark.asyncio
async def test_on_partitions_revoked_drains_inflight_cache_sync_before_returning(
    monkeypatch: pytest.MonkeyPatch,
):
    """Await in-flight replay cache sync completion inside on_partitions_revoked."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 1

    listener_holder: dict[str, Any] = {}

    class CapturingListenerConsumer(ReplayableKafkaConsumer):
        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        async def start(self) -> None:
            await super().start()
            if "listener" in listener_holder:
                listener_holder["listener"].on_partitions_assigned({self._cluster.tp})

    CapturingListenerConsumer.cluster = cluster
    CapturingListenerConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", CapturingListenerConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        cache_sync_drain_timeout_seconds=2.0,
    )

    in_sync = asyncio.Event()
    release_sync = asyncio.Event()
    original_replace = order_book_cache.replace_order_book_and_deltas
    blocked_once = False

    async def blocking_replace(
        s_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        current_sequence: int,
        **kwargs: Any,
    ) -> bool:
        nonlocal blocked_once
        if not blocked_once:
            blocked_once = True
            in_sync.set()
            await release_sync.wait()
        return await original_replace(
            s_id, snapshot, deltas, current_sequence, **kwargs
        )

    monkeypatch.setattr(
        order_book_cache, "replace_order_book_and_deltas", blocking_replace
    )

    start_task = asyncio.create_task(consumer.start())
    await asyncio.wait_for(in_sync.wait(), timeout=2.0)

    # Trigger revocation from a separate task (mirroring aiokafka coordinator).
    revoke_task = asyncio.create_task(
        listener_holder["listener"].on_partitions_revoked({cluster.tp})
    )
    await asyncio.sleep(0)
    # Revocation immediately marks assignment unready, and waits for sync drain.
    assert consumer._assignment_ready is False
    assert revoke_task.done() is False

    # Releasing the in-flight Redis write lets sync exit and unblocks revocation.
    release_sync.set()
    await asyncio.wait_for(revoke_task, timeout=2.0)

    # Reassign so start_task finishes cleanly on retry.
    listener_holder["listener"].on_partitions_assigned({cluster.tp})
    await asyncio.wait_for(start_task, timeout=2.0)
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 1


@pytest.mark.asyncio
async def test_live_order_with_stale_fence_token_raises_without_mutating_redis(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject a live write when a newer owner already advanced the fence."""
    stock_id = uuid4()
    producer = AsyncMock()
    analytics = MarketDataAnalytics(order_book_cache.redis)
    multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )
    engine.set_ownership_epoch(1)

    incr_spy = AsyncMock(side_effect=AssertionError("process_order must not INCR"))
    monkeypatch.setattr(order_book_cache, "acquire_fence_token", incr_spy)

    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    await engine.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    assert producer.send_and_wait.await_count == 1
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 1
    incr_spy.assert_not_awaited()

    # Simulate a new owner with epoch 2 writing seq 5.
    fence_key = order_book_cache.get_fence_key(stock_id)
    new_owner_snapshot = {
        "bids": [{"price": "205.00", "quantity": "40", "order_count": 2}],
        "asks": [],
    }
    assert (
        await order_book_cache.replace_order_book_and_deltas(
            stock_id,
            new_owner_snapshot,
            [],
            current_sequence=5,
            fence_key=fence_key,
            fence_token=2,
        )
        is True
    )

    # Old engine still holds epoch 1; its next live write must fail closed.
    producer.send_and_wait.reset_mock()
    multicast.send.reset_mock()
    with pytest.raises(FencedWriteError, match="Fenced out"):
        await engine.process_order(
            {
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "MSFT",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": "199.00",
                "quantity": "5",
                "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
            }
        )

    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 5
    assert await order_book_cache.get_order_book(stock_id) == new_owner_snapshot
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 2
    producer.send_and_wait.assert_not_awaited()
    multicast.send.assert_not_called()
    incr_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_delayed_live_order_after_revocation_cannot_leapfrog_successor_fence(
    monkeypatch: pytest.MonkeyPatch,
):
    """Prevent a revoked consumer's delayed live write from leapfrogging gen 2."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    for idx, (price, qty) in enumerate([("100.00", "10"), ("101.00", "20")]):
        cluster.append(
            {
                "type": "order",
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": price,
                "quantity": qty,
                "gateway_received_at": (base + timedelta(seconds=idx)).isoformat(),
            }
        )
    cluster.committed_offset = 0

    listener_by_id: dict[int, Any] = {}
    consumer_seq = {"n": 0}
    active_owner = {"id": 1}

    class TwoGenConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            consumer_seq["n"] += 1
            self.consumer_id = consumer_seq["n"]
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener
            listener_by_id[self.consumer_id] = listener

        def assignment(self) -> set[TopicPartition]:
            if active_owner["id"] == self.consumer_id:
                return {self._cluster.tp}
            return set()

        async def start(self) -> None:
            await super().start()
            if self.listener is not None and self.assignment():
                self.listener.on_partitions_assigned(self.assignment())

    TwoGenConsumer.cluster = cluster
    TwoGenConsumer.stop_at_offset = 1
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", TwoGenConsumer)

    # Coordinator generation must eliminate all Redis INCR calls.
    incr_spy = AsyncMock(
        side_effect=AssertionError("Coordinator generation must not call INCR")
    )
    monkeypatch.setattr(order_book_cache, "acquire_fence_token", incr_spy)

    producer1 = AsyncMock()
    multicast1 = MagicMock(spec=MulticastPublisher)
    engine1 = MatchingEngine(
        producer1,
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, multicast1),
    )
    consumer1 = OrderConsumer(
        matching_engine=engine1,
        cache_sync_drain_timeout_seconds=0.02,
    )

    producer2 = AsyncMock()
    engine2 = MatchingEngine(producer2, MarketDataAnalytics(order_book_cache.redis))
    consumer2 = OrderConsumer(matching_engine=engine2)

    c1_in_store = asyncio.Event()
    release_c1 = asyncio.Event()
    original_store = order_book_cache.store_order_book_and_deltas
    paused_once = False

    async def pausing_store(
        s_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Any],
        **kwargs: Any,
    ) -> bool:
        nonlocal paused_once
        if not paused_once and kwargs.get("fence_token") == 1:
            paused_once = True
            c1_in_store.set()
            await release_c1.wait()
        return await original_store(s_id, snapshot, deltas, **kwargs)

    monkeypatch.setattr(order_book_cache, "store_order_book_and_deltas", pausing_store)

    # Consumer 1 starts (gen 1) and suspends mid-store on offset 0.
    task1 = asyncio.create_task(consumer1.start())
    await asyncio.wait_for(c1_in_store.wait(), timeout=2.0)

    # Revoke Consumer 1 (drain times out quickly) and hand off to Consumer 2 (gen 2).
    active_owner["id"] = 2
    await listener_by_id[1].on_partitions_revoked({cluster.tp})
    TwoGenConsumer.stop_at_offset = None
    await consumer2.start()

    fence_key = order_book_cache.get_fence_key(stock_id)
    owner2_snapshot = await order_book_cache.get_order_book(stock_id)
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 2
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 2
    assert producer2.send_and_wait.await_count == 2

    # Resume Consumer 1's delayed write; it must be fenced out without raising fence.
    release_c1.set()
    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await asyncio.wait_for(task1, timeout=2.0)

    assert int(await order_book_cache.redis.get(fence_key) or 0) == 2
    assert await order_book_cache.get_order_book(stock_id) == owner2_snapshot
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 2
    producer1.send_and_wait.assert_not_awaited()
    multicast1.send.assert_not_called()

    # Consumer 2 remains active with epoch 2 and processes another order cleanly.
    await engine2.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "102.00",
            "quantity": "5",
            "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
        }
    )
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 3
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 2
    incr_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_partition_same_generation_consumers_and_fallback_epoch(
    monkeypatch: pytest.MonkeyPatch,
):
    """Allow concurrent consumers in the same generation and single-shot fallback INCR."""
    aapl_id = uuid4()
    msft_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    # Two engines sharing the same Kafka generation (epoch 7) for distinct stocks.
    engine_a = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    engine_b = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    engine_a.set_ownership_epoch(7)
    engine_b.set_ownership_epoch(7)

    await engine_a.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(aapl_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    await engine_b.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(msft_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "15",
            "gateway_received_at": base.isoformat(),
        }
    )
    assert (
        int(
            await order_book_cache.redis.get(order_book_cache.get_fence_key(aapl_id))
            or 0
        )
        == 7
    )
    assert (
        int(
            await order_book_cache.redis.get(order_book_cache.get_fence_key(msft_id))
            or 0
        )
        == 7
    )

    # Fallback mode (no coordinator) acquires group token strictly once per assignment.
    cluster = InMemoryKafkaCluster()
    for idx in range(2):
        cluster.append(
            {
                "type": "order",
                "id": str(uuid4()),
                "stock_id": str(aapl_id),
                "ticker": "AAPL",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": f"{100 + idx}.00",
                "quantity": "5",
                "gateway_received_at": (base + timedelta(seconds=idx + 1)).isoformat(),
            }
        )
    cluster.committed_offset = 0

    class NoCoordinatorConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._coordinator = None

        async def start(self) -> None:
            self.started = True
            self._cursor = self._cluster.committed_offset or 0

    NoCoordinatorConsumer.cluster = cluster
    NoCoordinatorConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", NoCoordinatorConsumer
    )

    # Reset AAPL fence so fallback token 1 succeeds.
    await order_book_cache.redis.delete(order_book_cache.get_fence_key(aapl_id))
    original_acquire = order_book_cache.acquire_fence_token
    acquire_calls: list[str] = []

    async def spy_acquire(fence_key: str) -> int:
        acquire_calls.append(fence_key)
        return await original_acquire(fence_key)

    monkeypatch.setattr(order_book_cache, "acquire_fence_token", spy_acquire)

    fallback_engine = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    await OrderConsumer(
        matching_engine=fallback_engine, group_id="fallback-group"
    ).start()
    assert acquire_calls == ["matcher:fence:group:fallback-group"]


@pytest.mark.asyncio
async def test_fenced_replay_with_unchanged_generation_fails_closed_without_retry(
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise FencedWriteError immediately without retrying when fenced in-place."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 1

    # Seed Redis as if a newer owner (epoch 5) already wrote seq 9.
    fence_key = order_book_cache.get_fence_key(stock_id)
    newer_snapshot = {
        "bids": [{"price": "210.00", "quantity": "50", "order_count": 3}],
        "asks": [],
    }
    assert (
        await order_book_cache.replace_order_book_and_deltas(
            stock_id,
            newer_snapshot,
            [],
            current_sequence=9,
            fence_key=fence_key,
            fence_token=5,
        )
        is True
    )

    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )

    replace_calls = 0
    original_replace = order_book_cache.replace_order_book_and_deltas

    async def spy_replace(*args: Any, **kwargs: Any) -> bool:
        nonlocal replace_calls
        replace_calls += 1
        return await original_replace(*args, **kwargs)

    monkeypatch.setattr(order_book_cache, "replace_order_book_and_deltas", spy_replace)

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine, on_ready=on_ready)

    # Consumer 1 joins at generation 1 (< 5); local generation never changes.
    with pytest.raises(FencedWriteError, match="without local partition revocation"):
        await consumer.start()

    assert replace_calls == 1
    on_ready.assert_not_awaited()
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 5
    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 9
    assert await order_book_cache.get_order_book(stock_id) == newer_snapshot
    assert engine.order_books == {}


@pytest.mark.asyncio
async def test_suspended_analytics_write_across_revocation_preserves_successor_depth(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject a suspended analytics write after revocation and keep successor depth."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    # Offset 0 (committed): qty 10 -> seq 1.
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    # Offset 1 (live): qty 10 -> total bid depth 20 at seq 2.
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    cluster.committed_offset = 1

    listener_by_id: dict[int, Any] = {}
    consumer_seq = {"n": 0}
    active_owner = {"id": 1}

    class HandoffConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            consumer_seq["n"] += 1
            self.consumer_id = consumer_seq["n"]
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener
            listener_by_id[self.consumer_id] = listener

        def assignment(self) -> set[TopicPartition]:
            if active_owner["id"] == self.consumer_id:
                return {self._cluster.tp}
            return set()

        async def start(self) -> None:
            await super().start()
            if self.listener is not None and self.assignment():
                self.listener.on_partitions_assigned(self.assignment())

    HandoffConsumer.cluster = cluster
    HandoffConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", HandoffConsumer)

    analytics1 = MarketDataAnalytics(order_book_cache.redis)
    multicast1 = MagicMock(spec=MulticastPublisher)
    producer1 = AsyncMock()
    engine1 = MatchingEngine(
        producer1,
        analytics1,
        multicast_publisher=cast(MulticastPublisher, multicast1),
    )
    consumer1 = OrderConsumer(
        matching_engine=engine1,
        cache_sync_drain_timeout_seconds=0.02,
    )

    analytics2 = MarketDataAnalytics(order_book_cache.redis)
    engine2 = MatchingEngine(AsyncMock(), analytics2)
    consumer2 = OrderConsumer(matching_engine=engine2)

    analytics_paused = asyncio.Event()
    resume_analytics = asyncio.Event()
    original_xrevrange = order_book_cache.redis.xrevrange
    paused_once = False

    async def pausing_xrevrange(key: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal paused_once
        if not paused_once and key == f"market_data:{stock_id}":
            paused_once = True
            analytics_paused.set()
            await resume_analytics.wait()
        return await original_xrevrange(key, *args, **kwargs)

    monkeypatch.setattr(order_book_cache.redis, "xrevrange", pausing_xrevrange)

    # Consumer 1 starts (gen 1), replays offset 0, and pauses inside analytics.
    task1 = asyncio.create_task(consumer1.start())
    await asyncio.wait_for(analytics_paused.wait(), timeout=2.0)

    # Revoke Consumer 1 (drain times out) and let Consumer 2 (gen 2) write seq 1 & 2.
    active_owner["id"] = 2
    await listener_by_id[1].on_partitions_revoked({cluster.tp})
    await consumer2.start()

    assert (await analytics2.get_market_depth(stock_id))["bid_depth"] == Decimal(20)

    # Resume Consumer 1's suspended analytics write; fence rejects it cleanly.
    resume_analytics.set()
    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await asyncio.wait_for(task1, timeout=2.0)

    depth = await analytics2.get_market_depth(stock_id)
    assert depth["bid_depth"] == Decimal(20)
    entries = await order_book_cache.redis.xrange(
        f"market_data:{stock_id}", min="-", max="+"
    )
    assert [fields["sequence_number"] for _, fields in entries] == ["1", "2"]
    multicast1.seed_sequence.assert_not_called()
    producer1.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("suspend_after", ["store", "analytics"])
async def test_delayed_redis_response_across_revocation_skips_publish_and_commit(
    suspend_after: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Skip Pub/Sub, multicast, Kafka publish, and commit after delayed Redis reply."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 0

    listener_holder: dict[str, Any] = {}
    commit_calls: list[Any] = []
    assigned_flag = {"active": True}

    class RevocableConsumer(ReplayableKafkaConsumer):
        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        def assignment(self) -> set[TopicPartition]:
            return {self._cluster.tp} if assigned_flag["active"] else set()

        async def start(self) -> None:
            await super().start()
            if "listener" in listener_holder:
                listener_holder["listener"].on_partitions_assigned({self._cluster.tp})

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commit_calls.append(offsets)
            await super().commit(offsets)

    RevocableConsumer.cluster = cluster
    RevocableConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", RevocableConsumer)

    producer = AsyncMock()
    multicast = MagicMock(spec=MulticastPublisher)
    analytics = MarketDataAnalytics(order_book_cache.redis)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )
    consumer = OrderConsumer(
        matching_engine=engine,
        cache_sync_drain_timeout_seconds=0.05,
    )

    publish_deltas_spy = AsyncMock(wraps=order_book_cache.publish_deltas)
    monkeypatch.setattr(order_book_cache, "publish_deltas", publish_deltas_spy)

    redis_done = asyncio.Event()
    resume_return = asyncio.Event()

    if suspend_after == "store":
        original_store = order_book_cache.store_order_book_and_deltas

        async def delayed_return_store(*args: Any, **kwargs: Any) -> bool:
            applied = await original_store(*args, **kwargs)
            redis_done.set()
            await resume_return.wait()
            return applied

        monkeypatch.setattr(
            order_book_cache, "store_order_book_and_deltas", delayed_return_store
        )
    else:
        original_record = analytics.record_state_from_order_book

        async def delayed_return_analytics(*args: Any, **kwargs: Any) -> bool:
            applied = await original_record(*args, **kwargs)
            redis_done.set()
            await resume_return.wait()
            return applied

        monkeypatch.setattr(
            analytics, "record_state_from_order_book", delayed_return_analytics
        )

    task = asyncio.create_task(consumer.start())
    await asyncio.wait_for(redis_done.wait(), timeout=2.0)

    # Revoke while the Redis response is in flight back to the matching engine.
    assigned_flag["active"] = False
    revoke_task = asyncio.create_task(
        listener_holder["listener"].on_partitions_revoked({cluster.tp})
    )
    await asyncio.sleep(0)
    assert revoke_task.done() is False

    resume_return.set()
    await asyncio.wait_for(revoke_task, timeout=2.0)

    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await asyncio.wait_for(task, timeout=2.0)

    publish_deltas_spy.assert_not_awaited()
    multicast.send.assert_not_called()
    producer.send_and_wait.assert_not_awaited()
    # Live offset 0 must remain uncommitted.
    assert commit_calls == []
    assert cluster.committed_offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("hang_stage", ["assignment_wait", "replay_poll"])
async def test_blocked_getmany_during_reassignment_times_out_cleanly(
    hang_stage: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Bound getmany waits when aiokafka's wait_for_assignment() never resolves."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 0 if hang_stage == "assignment_wait" else 1

    class HangingGetmanyConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._subscription = SubscriptionState()
            self._triggered = False

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del pattern
            self._subscription.subscribe(topics=set(topics), listener=listener)

        def assignment(self) -> set[TopicPartition]:
            return set(self._subscription.assigned_partitions())

        async def start(self) -> None:
            await super().start()
            self._subscription.assign_from_subscribed({self._cluster.tp})
            if self._subscription.listener is not None:
                self._subscription.listener.on_partitions_assigned({self._cluster.tp})
            if hang_stage == "assignment_wait":
                self._subscription.begin_reassignment()
                if self._subscription.listener is not None:
                    res = self._subscription.listener.on_partitions_revoked(
                        {self._cluster.tp}
                    )
                    if inspect.isawaitable(res):
                        await res

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            if hang_stage == "replay_poll" and not self._triggered:
                self._triggered = True
                self._subscription.begin_reassignment()
            # Mirrors aiokafka Fetcher.fetched_records() blocking before timeout_ms.
            if self._subscription.reassignment_in_progress:
                await self._subscription.wait_for_assignment()
            return {}

    HangingGetmanyConsumer.cluster = cluster
    HangingGetmanyConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", HangingGetmanyConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        on_ready=on_ready,
        assignment_wait_timeout_seconds=0.04,
    )

    started_at = time.monotonic()
    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await asyncio.wait_for(consumer.start(), timeout=1.5)
    elapsed = time.monotonic() - started_at

    assert elapsed < 1.0
    on_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_handles_fenced_write_error_with_and_without_local_rebalance(
    monkeypatch: pytest.MonkeyPatch,
):
    """Replay on FencedWriteError after rebalance; propagate without revocation."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    # Branch (a): FencedWriteError after local rebalance -> reset, replay, skip commit.
    cluster_a = InMemoryKafkaCluster()
    cluster_a.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster_a.committed_offset = 0

    listener_holder: dict[str, Any] = {}
    commits_a: list[Any] = []

    class RebalanceFencedConsumer(ReplayableKafkaConsumer):
        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        async def start(self) -> None:
            await super().start()
            if "listener" in listener_holder:
                listener_holder["listener"].on_partitions_assigned({self._cluster.tp})

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commits_a.append(offsets)
            await super().commit(offsets)

    RebalanceFencedConsumer.cluster = cluster_a
    RebalanceFencedConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", RebalanceFencedConsumer
    )

    engine_a = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer_a = OrderConsumer(matching_engine=engine_a)
    original_process = engine_a.process_order
    fenced_once = False

    async def fence_with_rebalance(*args: Any, **kwargs: Any) -> None:
        nonlocal fenced_once
        if not fenced_once and kwargs.get("publish", True):
            fenced_once = True
            consumer_a._handle_partitions_revoked({cluster_a.tp})
            consumer_a._handle_partitions_assigned({cluster_a.tp})
            assert consumer_a.consumer is not None
            consumer_a.consumer.seek(cluster_a.tp, 0)
            raise FencedWriteError("fenced during rebalance")
        await original_process(*args, **kwargs)

    monkeypatch.setattr(engine_a, "process_order", fence_with_rebalance)
    await consumer_a.start()

    # The interrupted attempt did not commit; the post-replay attempt committed once.
    assert len(commits_a) == 1
    assert cluster_a.committed_offset == 1
    assert stock_id in engine_a.order_books

    # Branch (b): FencedWriteError WITHOUT local revocation -> propagate, no commit.
    cluster_b = InMemoryKafkaCluster()
    cluster_b.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "101.00",
            "quantity": "10",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    cluster_b.committed_offset = 0
    commits_b: list[Any] = []

    class SplitBrainConsumer(ReplayableKafkaConsumer):
        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commits_b.append(offsets)
            await super().commit(offsets)

    SplitBrainConsumer.cluster = cluster_b
    SplitBrainConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", SplitBrainConsumer)

    engine_b = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    monkeypatch.setattr(
        engine_b,
        "process_order",
        AsyncMock(side_effect=FencedWriteError("silent split-brain fence")),
    )
    consumer_b = OrderConsumer(matching_engine=engine_b)

    with pytest.raises(FencedWriteError, match="silent split-brain fence"):
        await consumer_b.start()

    assert commits_b == []
    assert cluster_b.committed_offset == 0


@pytest.mark.asyncio
async def test_cancel_order_with_stale_fence_token_raises_without_mutating_redis(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject a live cancel when a newer owner already advanced the fence."""
    stock_id = uuid4()
    order_id = str(uuid4())
    producer = AsyncMock()
    analytics = MarketDataAnalytics(order_book_cache.redis)
    multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )
    engine.set_ownership_epoch(1)

    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    await engine.process_order(
        {
            "id": order_id,
            "stock_id": str(stock_id),
            "ticker": "MSFT",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "200.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    fence_key = order_book_cache.get_fence_key(stock_id)
    new_owner_snapshot = {
        "bids": [{"price": "205.00", "quantity": "40", "order_count": 2}],
        "asks": [],
    }
    assert (
        await order_book_cache.replace_order_book_and_deltas(
            stock_id,
            new_owner_snapshot,
            [],
            current_sequence=5,
            fence_key=fence_key,
            fence_token=2,
        )
        is True
    )

    publish_deltas_spy = AsyncMock(wraps=order_book_cache.publish_deltas)
    monkeypatch.setattr(order_book_cache, "publish_deltas", publish_deltas_spy)
    producer.send_and_wait.reset_mock()
    multicast.send.reset_mock()

    with pytest.raises(FencedWriteError, match="Fenced out"):
        await engine.cancel_order(
            {
                "type": "cancel",
                "order_id": order_id,
                "stock_id": str(stock_id),
                "ticker": "MSFT",
                "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
            }
        )

    assert await order_book_cache.get_current_delta_sequence_number(stock_id) == 5
    assert await order_book_cache.get_order_book(stock_id) == new_owner_snapshot
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 2
    publish_deltas_spy.assert_not_awaited()
    multicast.send.assert_not_called()
    producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_drain_active_work_same_task_no_deadlock_and_bounded_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Avoid same-task deadlock and return within drain timeout when blocked."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 1

    listener_holder: dict[str, Any] = {}

    class ListenerConsumer(ReplayableKafkaConsumer):
        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        async def start(self) -> None:
            await super().start()
            if "listener" in listener_holder:
                listener_holder["listener"].on_partitions_assigned({self._cluster.tp})

    ListenerConsumer.cluster = cluster
    ListenerConsumer.stop_at_offset = None
    monkeypatch.setattr(order_consumer_module, "AIOKafkaConsumer", ListenerConsumer)

    # 1. Same-task revocation inside replace_order_book_and_deltas does not deadlock.
    engine_same = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    consumer_same = OrderConsumer(
        matching_engine=engine_same,
        cache_sync_drain_timeout_seconds=2.0,
    )
    original_replace = order_book_cache.replace_order_book_and_deltas
    same_task_revoked = False

    async def same_task_revoking_replace(*args: Any, **kwargs: Any) -> bool:
        nonlocal same_task_revoked
        if not same_task_revoked:
            same_task_revoked = True
            await listener_holder["listener"].on_partitions_revoked({cluster.tp})
            listener_holder["listener"].on_partitions_assigned({cluster.tp})
        return await original_replace(*args, **kwargs)

    monkeypatch.setattr(
        order_book_cache, "replace_order_book_and_deltas", same_task_revoking_replace
    )
    await asyncio.wait_for(consumer_same.start(), timeout=2.0)
    assert same_task_revoked is True

    # 2. Separate-task revocation returns within cache_sync_drain_timeout_seconds.
    caplog.set_level("WARNING")
    engine_timeout = MatchingEngine(
        AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
    )
    consumer_timeout = OrderConsumer(
        matching_engine=engine_timeout,
        cache_sync_drain_timeout_seconds=0.05,
    )

    entered_replace = asyncio.Event()
    release_replace = asyncio.Event()
    blocked_once = False

    async def stuck_replace(*args: Any, **kwargs: Any) -> bool:
        nonlocal blocked_once
        if not blocked_once:
            blocked_once = True
            entered_replace.set()
            await release_replace.wait()
        return await original_replace(*args, **kwargs)

    monkeypatch.setattr(
        order_book_cache, "replace_order_book_and_deltas", stuck_replace
    )

    start_task = asyncio.create_task(consumer_timeout.start())
    await asyncio.wait_for(entered_replace.wait(), timeout=2.0)

    t0 = time.monotonic()
    await asyncio.wait_for(
        listener_holder["listener"].on_partitions_revoked({cluster.tp}),
        timeout=0.5,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.4
    assert "Timed out waiting for in-flight matching work to drain" in caplog.text

    release_replace.set()
    listener_holder["listener"].on_partitions_assigned({cluster.tp})
    await asyncio.wait_for(start_task, timeout=2.0)


@pytest.mark.asyncio
async def test_empty_on_partitions_assigned_keeps_assignment_unready_without_on_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    """Keep assignment unready and skip on_ready when assigned an empty set."""
    cluster = InMemoryKafkaCluster()

    class EmptyAssignedListenerConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.listener: Any = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            self.listener = listener

        def assignment(self) -> set[TopicPartition]:
            return set()

        async def start(self) -> None:
            await super().start()
            if self.listener is not None:
                self.listener.on_partitions_assigned(set())

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            return {}

    EmptyAssignedListenerConsumer.cluster = cluster
    EmptyAssignedListenerConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", EmptyAssignedListenerConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        on_ready=on_ready,
        assignment_wait_timeout_seconds=0.05,
    )

    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await consumer.start()

    assert consumer._is_assignment_ready() is False
    on_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalidated_coordinator_generation_fails_closed_without_fallback_incr(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject coordinator generation <= 0 without falling back to Redis INCR."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 0

    loop = asyncio.get_running_loop()
    subscription = SubscriptionState()
    subscription.subscribe(topics={"orders"})
    subscription.assign_from_subscribed({cluster.tp})

    # Construct a real aiokafka GroupCoordinator without spawning background
    # network tasks so reset_generation() and need_rejoin() run real logic.
    coordinator = object.__new__(GroupCoordinator)
    coordinator._subscription = subscription
    coordinator.generation = 1
    coordinator.member_id = "member-1"
    coordinator._rejoin_needed_fut = loop.create_future()

    incr_spy = AsyncMock(
        side_effect=AssertionError("Invalidated coordinator must not call Redis INCR")
    )
    monkeypatch.setattr(order_book_cache, "acquire_fence_token", incr_spy)

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine)
    consumer.consumer = cast(
        Any,
        SimpleNamespace(
            _coordinator=coordinator,
            _subscription=subscription,
        ),
    )
    consumer._assignment_ready = True
    target_gen = consumer._rebalance_generation

    # Healthy generation 1 is ready and acquires epoch 1 directly.
    assert consumer._is_assignment_ready() is True
    assert consumer._is_generation_active(target_gen) is True
    assert await consumer._ensure_assignment_epoch(target_gen) == 1
    incr_spy.assert_not_awaited()

    # Simulate IllegalGenerationError in _do_heartbeat() resetting generation
    # to -1 before _on_join_prepare() / on_partitions_revoked() runs.
    assert subscription.reassignment_in_progress is False
    coordinator.reset_generation()
    assert coordinator.generation == -1
    assert subscription.reassignment_in_progress is False

    assert consumer._is_assignment_ready() is False
    assert consumer._is_generation_active(target_gen) is False
    assert await consumer._ensure_assignment_epoch(target_gen) is None
    incr_spy.assert_not_awaited()

    # Even if _rejoin_needed_fut were not yet marked done, generation == -1
    # alone must still fail closed with zero INCR calls.
    coordinator._rejoin_needed_fut = loop.create_future()
    assert consumer._is_assignment_ready() is False
    assert consumer._is_generation_active(target_gen) is False
    assert await consumer._ensure_assignment_epoch(target_gen) is None
    incr_spy.assert_not_awaited()

    # If coordinator generation drifts to 2 without updating _ownership_epoch,
    # _is_generation_active must reject the stale generation.
    coordinator.generation = 2
    assert consumer._is_assignment_ready() is True
    assert consumer._is_generation_active(target_gen) is False

    # A coordinator reporting rejoin_needed_or_pending() == True also fails closed.
    consumer.consumer = cast(
        Any,
        SimpleNamespace(
            _coordinator=SimpleNamespace(
                generation=1,
                rejoin_needed_or_pending=lambda: True,
            ),
            _subscription=subscription,
        ),
    )
    assert consumer._is_assignment_ready() is False
    assert consumer._is_generation_active(target_gen) is False

    # End-to-end: resetting coordinator.generation = -1 during live processing
    # (before revocation listener runs) suppresses downstream publish & commit.
    commit_calls: list[Any] = []
    e2e_coord = object.__new__(GroupCoordinator)
    e2e_sub = SubscriptionState()

    class ResettingCoordinatorConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._subscription = e2e_sub
            e2e_coord._subscription = e2e_sub
            e2e_coord.generation = -1
            e2e_coord.member_id = "member-1"
            e2e_coord._rejoin_needed_fut = loop.create_future()
            self._coordinator = e2e_coord

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del pattern
            self._subscription.subscribe(topics=set(topics), listener=listener)

        def assignment(self) -> set[TopicPartition]:
            return set(self._subscription.assigned_partitions())

        async def start(self) -> None:
            self.started = True
            self._cluster.generation += 1
            self._coordinator.generation = self._cluster.generation
            self._subscription.assign_from_subscribed({self._cluster.tp})
            if self._subscription.listener is not None:
                self._subscription.listener.on_partitions_assigned({self._cluster.tp})
            self._cursor = self._cluster.committed_offset or 0

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            commit_calls.append(offsets)
            await super().commit(offsets)

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            del partitions, timeout_ms, max_records
            return {}

    ResettingCoordinatorConsumer.cluster = cluster
    ResettingCoordinatorConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ResettingCoordinatorConsumer
    )

    producer = AsyncMock()
    multicast = MagicMock(spec=MulticastPublisher)
    e2e_engine = MatchingEngine(
        producer,
        MarketDataAnalytics(order_book_cache.redis),
        multicast_publisher=cast(MulticastPublisher, multicast),
    )
    e2e_consumer = OrderConsumer(
        matching_engine=e2e_engine,
        assignment_wait_timeout_seconds=0.05,
    )

    original_store = order_book_cache.store_order_book_and_deltas

    async def invalidate_coord_during_store(*args: Any, **kwargs: Any) -> bool:
        applied = await original_store(*args, **kwargs)
        # Simulate IllegalGenerationError before on_partitions_revoked fires.
        e2e_coord.reset_generation()
        return applied

    monkeypatch.setattr(
        order_book_cache,
        "store_order_book_and_deltas",
        invalidate_coord_during_store,
    )

    with pytest.raises(RuntimeError, match="failed to stabilise"):
        await e2e_consumer.start()

    producer.send_and_wait.assert_not_awaited()
    multicast.send.assert_not_called()
    assert commit_calls == []
    assert cluster.committed_offset == 0
    incr_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_inflight_commit_backoff_cancelled_on_revocation_before_gen2(
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancel and drain in-flight commit retry backoff during revocation."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )
    cluster.committed_offset = 0

    loop = asyncio.get_running_loop()
    commit_requests: list[tuple[int, dict[TopicPartition, int]]] = []
    commit_in_backoff = asyncio.Event()
    reassignment_ready = asyncio.Event()
    listener_holder: dict[str, Any] = {}
    failed_gen1_once = False

    class RealBackoffCommitConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._subscription = SubscriptionState()
            coord = object.__new__(GroupCoordinator)
            coord._subscription = self._subscription
            coord.generation = -1
            coord.member_id = "member-1"
            coord._rejoin_needed_fut = loop.create_future()
            coord._commit_lock = asyncio.Lock()
            coord._retry_backoff_ms = 500
            coord.ensure_coordinator_known = AsyncMock(return_value=None)  # pyrefly: ignore[bad-assignment]

            async def _do_commit_offsets(
                assignment: Any,
                offsets: dict[TopicPartition, int],
            ) -> None:
                nonlocal failed_gen1_once
                del assignment
                commit_requests.append((coord.generation, dict(offsets)))
                if coord.generation == 1 and not failed_gen1_once:
                    failed_gen1_once = True
                    commit_in_backoff.set()
                    # Trigger aiokafka's real retry backoff sleep loop.
                    raise RequestTimedOutError()
                if self._cluster.tp in offsets:
                    self._cluster.committed_offset = offsets[self._cluster.tp]

            coord._do_commit_offsets = _do_commit_offsets  # pyrefly: ignore[bad-assignment]
            self._coordinator = coord

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del pattern
            listener_holder["listener"] = listener
            self._subscription.subscribe(topics=set(topics), listener=listener)

        def assignment(self) -> set[TopicPartition]:
            return set(self._subscription.assigned_partitions())

        async def start(self) -> None:
            self.started = True
            self._cluster.generation += 1
            self._coordinator.generation = self._cluster.generation
            self._subscription.assign_from_subscribed({self._cluster.tp})
            if self._subscription.listener is not None:
                self._subscription.listener.on_partitions_assigned({self._cluster.tp})
            self._cursor = self._cluster.committed_offset or 0

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            if self._subscription.reassignment_in_progress:
                await reassignment_ready.wait()
                return {}
            return await super().getmany(
                *partitions, timeout_ms=timeout_ms, max_records=max_records
            )

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            resolved = (
                dict(offsets)
                if offsets is not None
                else {self._cluster.tp: self._cursor}
            )
            sub = self._subscription.subscription
            assignment = sub.assignment if sub is not None else None
            await self._coordinator.commit_offsets(assignment, resolved)

    RealBackoffCommitConsumer.cluster = cluster
    RealBackoffCommitConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", RealBackoffCommitConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        cache_sync_drain_timeout_seconds=2.0,
        assignment_wait_timeout_seconds=1.0,
    )

    start_task = asyncio.create_task(consumer.start())
    await asyncio.wait_for(commit_in_backoff.wait(), timeout=2.0)
    # Give commit_offsets a tick to enter asyncio.sleep(retry_backoff_ms).
    await asyncio.sleep(0.01)

    assert consumer._active_commit_task is not None
    assert not consumer._active_commit_task.done()
    assert not consumer._active_work_idle.is_set()

    # Trigger revocation from a separate task; on_partitions_revoked must
    # cancel the in-flight commit and wait for _active_work_idle before return.
    raw_consumer = cast(Any, consumer.consumer)
    raw_consumer._subscription.begin_reassignment()
    revoke_task = asyncio.create_task(
        listener_holder["listener"].on_partitions_revoked({cluster.tp})
    )
    await asyncio.wait_for(revoke_task, timeout=1.0)

    # Commit task must be completely drained before gen 2 starts.
    assert consumer._active_work_idle.is_set()
    assert consumer._active_commit_task is None
    assert commit_requests == [(1, {cluster.tp: 1})]
    assert cluster.committed_offset == 0

    # Complete reassignment to gen 2 and verify no stale gen-1 commit retries.
    raw_consumer._coordinator.generation = 2
    raw_consumer._coordinator._rejoin_needed_fut = loop.create_future()
    raw_consumer._subscription.assign_from_subscribed({cluster.tp})
    raw_consumer.seek(cluster.tp, 0)
    listener_holder["listener"].on_partitions_assigned({cluster.tp})
    reassignment_ready.set()

    await asyncio.wait_for(start_task, timeout=2.0)

    # Gen 1 issued only its initial failed request; gen 2 issued one fresh
    # commit after replaying and reprocessing offset 0.
    assert commit_requests == [(1, {cluster.tp: 1}), (2, {cluster.tp: 1})]
    assert cluster.committed_offset == 1


@pytest.mark.asyncio
async def test_baseline_commit_cancelled_on_revocation_and_outer_cancel_propagates(
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancel baseline cold-start commit on revocation; propagate outer cancel."""
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = None

    listener_holder: dict[str, Any] = {}
    baseline_entered = asyncio.Event()
    baseline_attempts: list[int] = []

    class BaselineCancelConsumer(ReplayableKafkaConsumer):
        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        async def start(self) -> None:
            await super().start()
            if "listener" in listener_holder:
                listener_holder["listener"].on_partitions_assigned({self._cluster.tp})

        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            assert self._coordinator is not None
            baseline_attempts.append(self._coordinator.generation)
            if len(baseline_attempts) == 1:
                baseline_entered.set()
                await asyncio.sleep(5.0)
            await super().commit(offsets)

    BaselineCancelConsumer.cluster = cluster
    BaselineCancelConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", BaselineCancelConsumer
    )

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        cache_sync_drain_timeout_seconds=2.0,
    )

    start_task = asyncio.create_task(consumer.start())
    await asyncio.wait_for(baseline_entered.wait(), timeout=2.0)

    raw_consumer = cast(Any, consumer.consumer)
    await asyncio.wait_for(
        listener_holder["listener"].on_partitions_revoked({cluster.tp}),
        timeout=1.0,
    )
    assert consumer._active_work_idle.is_set()
    assert cluster.committed_offset is None

    raw_consumer._coordinator.generation = 2
    listener_holder["listener"].on_partitions_assigned({cluster.tp})
    await asyncio.wait_for(start_task, timeout=2.0)

    assert baseline_attempts == [1, 2]
    assert cluster.committed_offset == 0

    # External cancellation of the outer task must propagate CancelledError.
    outer_entered = asyncio.Event()

    class HangingCommitConsumer(ReplayableKafkaConsumer):
        async def commit(
            self, offsets: dict[TopicPartition, int] | None = None
        ) -> None:
            del offsets
            outer_entered.set()
            await asyncio.sleep(5.0)

    cluster2 = InMemoryKafkaCluster()
    cluster2.committed_offset = None
    HangingCommitConsumer.cluster = cluster2
    HangingCommitConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", HangingCommitConsumer
    )

    consumer2 = OrderConsumer(
        matching_engine=MatchingEngine(
            AsyncMock(), MarketDataAnalytics(order_book_cache.redis)
        )
    )
    outer_task = asyncio.create_task(consumer2.start())
    await asyncio.wait_for(outer_entered.wait(), timeout=2.0)
    outer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer_task


@pytest.mark.asyncio
async def test_ownership_loss_between_market_data_chunks_suppresses_remaining_chunks(
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise FencedWriteError before sending chunk 2 when ownership is lost."""
    stock_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    original_builder = matching_engine_module._build_market_data_payloads

    def small_budget_builder(*args: Any, **kwargs: Any) -> list[bytes]:
        kwargs["max_message_bytes"] = 512
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(
        matching_engine_module, "_build_market_data_payloads", small_budget_builder
    )

    owned = True
    producer = AsyncMock()

    async def revoke_after_first_chunk(*args: Any, **kwargs: Any) -> None:
        nonlocal owned
        del args, kwargs
        owned = False

    producer.send_and_wait = AsyncMock(side_effect=revoke_after_first_chunk)
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))

    # Seed 5 resting sell orders so a market buy sweep spans >= 2 chunks.
    for idx in range(5):
        await engine.process_order(
            {
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "SELL",
                "order_type": "LIMIT",
                "price": f"{100 + idx}.00",
                "quantity": "1",
                "gateway_received_at": (base + timedelta(seconds=idx)).isoformat(),
            },
            publish=False,
        )

    with pytest.raises(
        FencedWriteError, match="Partition ownership lost before publishing market data"
    ):
        await engine.process_order(
            {
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "BUY",
                "order_type": "MARKET",
                "price": None,
                "quantity": "5",
                "gateway_received_at": (base + timedelta(seconds=10)).isoformat(),
            },
            should_continue=lambda: owned,
        )

    assert producer.send_and_wait.await_count == 1


@pytest.mark.asyncio
async def test_cancel_order_analytics_rejection_suppresses_downstream_publishes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise FencedWriteError and skip Pub/Sub, multicast, and Kafka on cancel fence."""
    stock_id = uuid4()
    order_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    producer = AsyncMock()
    multicast = MagicMock(spec=MulticastPublisher)
    analytics = MarketDataAnalytics(order_book_cache.redis)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )
    engine.set_ownership_epoch(1)

    await engine.process_order(
        {
            "id": order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        }
    )

    fence_key = order_book_cache.get_fence_key(stock_id)
    original_store = order_book_cache.store_order_book_and_deltas

    async def advance_fence_after_store(*args: Any, **kwargs: Any) -> bool:
        applied = await original_store(*args, **kwargs)
        # Simulate a new owner advancing the fence between cache store and
        # analytics write.
        await order_book_cache.redis.set(fence_key, 2)
        return applied

    monkeypatch.setattr(
        order_book_cache, "store_order_book_and_deltas", advance_fence_after_store
    )
    publish_deltas_spy = AsyncMock(wraps=order_book_cache.publish_deltas)
    monkeypatch.setattr(order_book_cache, "publish_deltas", publish_deltas_spy)
    producer.send_and_wait.reset_mock()
    multicast.send.reset_mock()

    with pytest.raises(FencedWriteError, match="Fenced out recording cancel analytics"):
        await engine.cancel_order(
            {
                "type": "cancel",
                "order_id": order_id,
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
            }
        )

    publish_deltas_spy.assert_not_awaited()
    multicast.send.assert_not_called()
    producer.send_and_wait.assert_not_awaited()
    # Analytics depth must remain at bid_depth=10 (pre-cancel).
    assert (await analytics.get_market_depth(stock_id))["bid_depth"] == Decimal(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["order", "cancel"])
async def test_revocation_during_publish_deltas_suppresses_multicast_and_kafka(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise FencedWriteError and skip multicast/Kafka when revoked in publish_deltas."""
    stock_id = uuid4()
    order_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    producer = AsyncMock()
    multicast = MagicMock(spec=MulticastPublisher)
    analytics = MarketDataAnalytics(order_book_cache.redis)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )

    if operation == "cancel":
        await engine.process_order(
            {
                "id": order_id,
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": "100.00",
                "quantity": "10",
                "gateway_received_at": base.isoformat(),
            },
            publish=False,
        )

    owned = True
    original_publish = order_book_cache.publish_deltas
    publish_calls = 0

    async def revoking_publish_deltas(*args: Any, **kwargs: Any) -> None:
        nonlocal owned, publish_calls
        publish_calls += 1
        await original_publish(*args, **kwargs)
        owned = False

    monkeypatch.setattr(order_book_cache, "publish_deltas", revoking_publish_deltas)

    if operation == "cancel":
        with pytest.raises(
            FencedWriteError, match="Partition ownership lost after publishing cancel"
        ):
            await engine.cancel_order(
                {
                    "type": "cancel",
                    "order_id": order_id,
                    "stock_id": str(stock_id),
                    "ticker": "AAPL",
                    "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
                },
                should_continue=lambda: owned,
            )
    else:
        with pytest.raises(
            FencedWriteError, match="Partition ownership lost after publishing order"
        ):
            await engine.process_order(
                {
                    "id": order_id,
                    "stock_id": str(stock_id),
                    "ticker": "AAPL",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "price": "100.00",
                    "quantity": "10",
                    "gateway_received_at": base.isoformat(),
                },
                should_continue=lambda: owned,
            )

    assert publish_calls == 1
    multicast.send.assert_not_called()
    producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_revocation_during_fallback_acquire_fence_token_retries_cleanly(
    monkeypatch: pytest.MonkeyPatch,
):
    """Discard stale fallback epoch on revocation and retry replay without on_ready."""
    cluster = InMemoryKafkaCluster()
    cluster.committed_offset = 0

    listener_holder: dict[str, Any] = {}
    assigned_flag = {"active": True}
    reassigned_event = asyncio.Event()

    class FallbackNoCoordConsumer(ReplayableKafkaConsumer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._coordinator = None

        def subscribe(
            self, topics: Any = (), pattern: Any = None, listener: Any = None
        ) -> None:
            del topics, pattern
            listener_holder["listener"] = listener

        def assignment(self) -> set[TopicPartition]:
            return {self._cluster.tp} if assigned_flag["active"] else set()

        async def start(self) -> None:
            self.started = True
            self._cursor = self._cluster.committed_offset or 0
            if "listener" in listener_holder and self.assignment():
                listener_holder["listener"].on_partitions_assigned(self.assignment())

        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            if not assigned_flag["active"]:
                await reassigned_event.wait()
                return {}
            return await super().getmany(
                *partitions, timeout_ms=timeout_ms, max_records=max_records
            )

    FallbackNoCoordConsumer.cluster = cluster
    FallbackNoCoordConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", FallbackNoCoordConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        group_id="fallback-revoke-group",
        on_ready=on_ready,
        cache_sync_drain_timeout_seconds=2.0,
    )

    first_acquire_entered = asyncio.Event()
    release_first_acquire = asyncio.Event()
    original_acquire = order_book_cache.acquire_fence_token
    acquire_results: list[int] = []
    observed_epoch_results: list[int | None] = []
    original_ensure = consumer._ensure_assignment_epoch

    async def spy_ensure(target_generation: int) -> int | None:
        result = await original_ensure(target_generation)
        observed_epoch_results.append(result)
        return result

    monkeypatch.setattr(consumer, "_ensure_assignment_epoch", spy_ensure)

    async def pausing_acquire(fence_key: str) -> int:
        token = await original_acquire(fence_key)
        acquire_results.append(token)
        if len(acquire_results) == 1:
            first_acquire_entered.set()
            await release_first_acquire.wait()
        return token

    monkeypatch.setattr(order_book_cache, "acquire_fence_token", pausing_acquire)

    start_task = asyncio.create_task(consumer.start())
    await asyncio.wait_for(first_acquire_entered.wait(), timeout=2.0)

    # Revoke while awaiting acquire_fence_token on the first generation.
    assigned_flag["active"] = False
    revoke_task = asyncio.create_task(
        listener_holder["listener"].on_partitions_revoked({cluster.tp})
    )
    await asyncio.sleep(0)
    assert revoke_task.done() is False

    release_first_acquire.set()
    await asyncio.wait_for(revoke_task, timeout=2.0)

    # Stale token 1 must have been discarded with on_ready not yet called.
    assert observed_epoch_results == [None]
    assert consumer._ownership_epoch is None
    assert engine._ownership_epoch is None
    on_ready.assert_not_awaited()

    # Reassign partition so replay retries cleanly and acquires token 2.
    assigned_flag["active"] = True
    listener_holder["listener"].on_partitions_assigned({cluster.tp})
    reassigned_event.set()
    await asyncio.wait_for(start_task, timeout=2.0)

    assert acquire_results == [1, 2]
    assert observed_epoch_results == [None, 2]
    assert consumer._ownership_epoch == 2
    assert engine._ownership_epoch == 2
    on_ready.assert_awaited_once()


@pytest.mark.asyncio
async def test_bound_commit_blocks_reset_generation_after_timeout_and_heartbeat_illegal_generation():
    """Block OffsetCommit(-1, '') after timeout + IllegalGeneration heartbeat."""
    loop = asyncio.get_running_loop()
    tp = TopicPartition("orders", 0)
    subscription = SubscriptionState()
    subscription.subscribe(topics={"orders"})
    subscription.assign_from_subscribed({tp})
    subscription.seek(tp, 14)

    sent_commits: list[tuple[int, str, list[Any]]] = []
    first_timeout_fired = asyncio.Event()

    class FakeKafkaClient:
        async def coordinator_lookup(self, coord_type: Any, group_id: str) -> int:
            del coord_type, group_id
            return 0

        async def ready(self, node_id: int, group: Any = None) -> bool:
            del node_id, group
            return True

        async def force_metadata_update(self) -> None:
            return None

        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            if isinstance(request, OffsetCommitRequest):
                sent_commits.append(
                    (
                        request._consumer_group_generation_id,
                        request._consumer_id,
                        list(request._topics),
                    )
                )
                first_timeout_fired.set()
                raise RequestTimedOutError()
            if isinstance(request, HeartbeatRequest):
                return HeartbeatResponse_v0(IllegalGenerationError.errno)
            raise AssertionError(f"Unexpected Kafka request: {request!r}")

    coordinator = object.__new__(GroupCoordinator)
    coordinator._client = FakeKafkaClient()
    coordinator._subscription = subscription
    coordinator.group_id = "matching-engine"
    coordinator.generation = 1
    coordinator.member_id = "one"
    coordinator.coordinator_id = 0
    coordinator._rejoin_needed_fut = loop.create_future()
    coordinator._coordinator_dead_fut = loop.create_future()
    coordinator._closing = loop.create_future()
    coordinator._coordinator_lookup_lock = asyncio.Lock()
    coordinator._commit_lock = asyncio.Lock()
    coordinator._retry_backoff_ms = 50

    raw_consumer = object.__new__(AIOKafkaConsumer)
    raw_consumer._group_id = "matching-engine"
    raw_consumer._subscription = subscription
    raw_consumer._coordinator = coordinator

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine)
    consumer.consumer = raw_consumer
    consumer._assignment_ready = True
    target_generation = consumer._rebalance_generation

    commit_task = asyncio.create_task(consumer._commit_in_generation(target_generation))
    await asyncio.wait_for(first_timeout_fired.wait(), timeout=2.0)

    # Simulate background heartbeat receiving IllegalGenerationError during
    # retry backoff, before on_partitions_revoked runs.
    await coordinator.ensure_coordinator_known()
    assert await coordinator._do_heartbeat() is False
    assert coordinator.generation == -1
    assert coordinator.member_id == ""
    assert subscription.reassignment_in_progress is False

    committed = await asyncio.wait_for(commit_task, timeout=2.0)
    assert committed is False
    assert sent_commits == [(1, "one", [("orders", [(0, 14, "")])])]
    assert all(gen != -1 and member_id != "" for gen, member_id, _ in sent_commits)

    # Transient timeout while ownership stays valid retries and succeeds.
    retry_commits: list[tuple[int, str, list[Any]]] = []
    attempts = 0

    class TransientTimeoutClient(FakeKafkaClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            nonlocal attempts
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            retry_commits.append(
                (
                    request._consumer_group_generation_id,
                    request._consumer_id,
                    list(request._topics),
                )
            )
            attempts += 1
            if attempts == 1:
                raise RequestTimedOutError()
            return OffsetCommitResponse_v2([("orders", [(0, 0)])])

    coordinator._client = TransientTimeoutClient()
    coordinator.generation = 2
    coordinator.member_id = "two"
    coordinator.coordinator_id = 0
    coordinator._rejoin_needed_fut = loop.create_future()
    coordinator._coordinator_dead_fut = loop.create_future()
    coordinator._retry_backoff_ms = 5

    assert await consumer._commit_in_generation(target_generation) is True
    assert await consumer._commit_in_generation(target_generation, {tp: 14}) is True
    assert retry_commits == [
        (2, "two", [("orders", [(0, 14, "")])]),
        (2, "two", [("orders", [(0, 14, "")])]),
        (2, "two", [("orders", [(0, 14, "")])]),
    ]

    # Broker IllegalGenerationError in OffsetCommitResponse resets generation
    # and returns False without retrying.
    illegal_commits: list[tuple[int, str]] = []

    class IllegalGenCommitClient(FakeKafkaClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            illegal_commits.append(
                (request._consumer_group_generation_id, request._consumer_id)
            )
            return OffsetCommitResponse_v2(
                [("orders", [(0, IllegalGenerationError.errno)])]
            )

    coordinator._client = IllegalGenCommitClient()
    coordinator.generation = 3
    coordinator.member_id = "three"
    coordinator.coordinator_id = 0
    coordinator._rejoin_needed_fut = loop.create_future()
    coordinator._coordinator_dead_fut = loop.create_future()

    assert await consumer._commit_in_generation(target_generation) is False
    assert illegal_commits == [(3, "three")]
    assert coordinator.generation == -1
    assert coordinator.member_id == ""


@pytest.mark.asyncio
async def test_positive_generation_coordinator_need_rejoin_fails_closed_without_incr(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed via need_rejoin() while coordinator generation stays > 0."""
    loop = asyncio.get_running_loop()
    tp = TopicPartition("orders", 0)
    subscription = SubscriptionState()
    subscription.subscribe(topics={"orders"})
    subscription.assign_from_subscribed({tp})

    coordinator = object.__new__(GroupCoordinator)
    coordinator._subscription = subscription
    coordinator.generation = 1
    coordinator.member_id = "member-1"
    coordinator._rejoin_needed_fut = loop.create_future()

    incr_spy = AsyncMock(
        side_effect=AssertionError("Pending rejoin must not call Redis INCR")
    )
    monkeypatch.setattr(order_book_cache, "acquire_fence_token", incr_spy)

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine)
    consumer.consumer = cast(
        Any,
        SimpleNamespace(
            _coordinator=coordinator,
            _subscription=subscription,
        ),
    )
    consumer._assignment_ready = True
    target_gen = consumer._rebalance_generation

    assert consumer._is_assignment_ready() is True
    assert consumer._is_generation_active(target_gen) is True
    assert await consumer._ensure_assignment_epoch(target_gen) == 1
    incr_spy.assert_not_awaited()

    # Keep generation positive (> 0) and reassignment_in_progress False while
    # marking a group rejoin pending on the real GroupCoordinator.
    coordinator.request_rejoin()
    assert coordinator.generation == 1
    assert subscription.reassignment_in_progress is False
    assert coordinator.need_rejoin(subscription.subscription) is True

    assert consumer._is_assignment_ready() is False
    assert consumer._is_generation_active(target_gen) is False
    assert await consumer._ensure_assignment_epoch(target_gen) is None
    incr_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_ownership_loss_suppresses_rejected_order_market_data_publish(
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise FencedWriteError and skip market-data publish on rejected order."""
    loop = asyncio.get_running_loop()
    stock_id = uuid4()
    tp = TopicPartition("orders", 0)
    subscription = SubscriptionState()
    subscription.subscribe(topics={"orders"})
    subscription.assign_from_subscribed({tp})

    coordinator = object.__new__(GroupCoordinator)
    coordinator._subscription = subscription
    coordinator.generation = 1
    coordinator.member_id = "member-1"
    coordinator._rejoin_needed_fut = loop.create_future()

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine)
    consumer.consumer = cast(
        Any,
        SimpleNamespace(
            _coordinator=coordinator,
            _subscription=subscription,
        ),
    )
    consumer._assignment_ready = True
    target_gen = consumer._rebalance_generation

    original_process_order = engine.process_order

    async def process_order_losing_ownership(
        order_message: dict[str, Any],
        *,
        publish: bool = True,
        should_continue: Any = None,
    ) -> None:
        try:
            await original_process_order(
                order_message,
                publish=publish,
                should_continue=should_continue,
            )
        except Exception:
            coordinator.reset_generation()
            raise

    monkeypatch.setattr(engine, "process_order", process_order_losing_ownership)

    # Unsupported STOP order triggers real OrderRejectionError in OrderBook.
    payload = {
        "type": "order",
        "schema_version": 2,
        "id": str(uuid4()),
        "stock_id": str(stock_id),
        "ticker": "AAPL",
        "side": "BUY",
        "order_type": "STOP",
        "time_in_force": "GTC",
        "price": "100.00",
        "quantity": "10",
        "gateway_received_at": datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat(),
    }
    record = ConsumerRecord(
        topic="orders",
        partition=0,
        offset=0,
        timestamp=0,
        timestamp_type=0,
        key=None,
        value=orjson.dumps(payload),
        checksum=None,
        serialized_key_size=-1,
        serialized_value_size=-1,
        headers=(),
    )

    with pytest.raises(
        FencedWriteError,
        match="Partition ownership lost before publishing rejected order",
    ):
        await consumer._process_message(
            record,
            should_continue=lambda: consumer._is_generation_active(target_gen),
        )

    assert consumer._is_generation_active(target_gen) is False
    producer.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_getmany_timeout_with_valid_ownership_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fail closed when replay getmany times out while ownership stays valid."""
    stock_id = uuid4()
    cluster = InMemoryKafkaCluster()
    cluster.append(
        {
            "type": "order",
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": datetime(
                2026, 7, 26, 12, 0, 0, tzinfo=UTC
            ).isoformat(),
        }
    )
    cluster.committed_offset = 1
    getmany_calls = 0

    class HangingReplayGetmanyConsumer(ReplayableKafkaConsumer):
        async def getmany(self, *partitions, timeout_ms=0, max_records=None):
            nonlocal getmany_calls
            del partitions, timeout_ms, max_records
            getmany_calls += 1
            await asyncio.get_running_loop().create_future()
            return {}

    HangingReplayGetmanyConsumer.cluster = cluster
    HangingReplayGetmanyConsumer.stop_at_offset = None
    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", HangingReplayGetmanyConsumer
    )

    on_ready = AsyncMock()
    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(
        matching_engine=engine,
        on_ready=on_ready,
        assignment_wait_timeout_seconds=0.01,
    )

    with pytest.raises(
        RuntimeError, match="Startup replay stalled before reaching committed offset"
    ):
        await consumer.start()

    assert getmany_calls == 5
    on_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_ownership_at_entry_blocks_sync_cancel_and_process_without_mutations(
    monkeypatch: pytest.MonkeyPatch,
):
    """Abort sync, cancel, and process on entry when ownership is lost."""
    stock_id = uuid4()
    resting_order_id = str(uuid4())
    new_order_id = str(uuid4())
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    producer = AsyncMock()
    analytics = MarketDataAnalytics(order_book_cache.redis)
    multicast = MagicMock(spec=MulticastPublisher)
    engine = MatchingEngine(
        producer,
        analytics,
        multicast_publisher=cast(MulticastPublisher, multicast),
    )

    await engine.process_order(
        {
            "id": resting_order_id,
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "gateway_received_at": base.isoformat(),
        },
        publish=False,
    )

    replace_spy = AsyncMock(wraps=order_book_cache.replace_order_book_and_deltas)
    store_spy = AsyncMock(wraps=order_book_cache.store_order_book_and_deltas)
    publish_deltas_spy = AsyncMock(wraps=order_book_cache.publish_deltas)
    analytics_spy = AsyncMock(wraps=analytics.record_state_from_order_book)
    monkeypatch.setattr(order_book_cache, "replace_order_book_and_deltas", replace_spy)
    monkeypatch.setattr(order_book_cache, "store_order_book_and_deltas", store_spy)
    monkeypatch.setattr(order_book_cache, "publish_deltas", publish_deltas_spy)
    monkeypatch.setattr(analytics, "record_state_from_order_book", analytics_spy)

    lost = lambda: False

    # 1. sync_state_to_cache returns False at entry before any Redis write.
    assert await engine.sync_state_to_cache(should_continue=lost) is False

    # 2. cancel_order raises FencedWriteError on entry without mutating book.
    with pytest.raises(
        FencedWriteError, match="Partition ownership lost before cancelling order"
    ):
        await engine.cancel_order(
            {
                "type": "cancel",
                "order_id": resting_order_id,
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "cancelled_at": (base + timedelta(seconds=1)).isoformat(),
            },
            should_continue=lost,
        )
    assert UUID(resting_order_id) in engine.order_books[stock_id].order_id_to_order

    # 3. process_order raises FencedWriteError on entry without mutating book.
    with pytest.raises(
        FencedWriteError, match="Partition ownership lost before processing order"
    ):
        await engine.process_order(
            {
                "id": new_order_id,
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "side": "BUY",
                "order_type": "LIMIT",
                "price": "101.00",
                "quantity": "5",
                "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
            },
            should_continue=lost,
        )
    assert UUID(new_order_id) not in engine.order_books[stock_id].processed_order_ids

    replace_spy.assert_not_awaited()
    store_spy.assert_not_awaited()
    publish_deltas_spy.assert_not_awaited()
    analytics_spy.assert_not_awaited()
    multicast.seed_sequence.assert_not_called()
    multicast.send.assert_not_called()
    producer.send_and_wait.assert_not_awaited()


def _build_bound_commit_harness(
    client: Any,
    *,
    topic: str = "orders",
    partition: int = 0,
    offset: int = 14,
    group_id: str = "matching-engine",
    generation: int = 1,
    member_id: str = "member-1",
    coordinator_id: int | None = 0,
    retry_backoff_ms: int = 1,
) -> tuple[OrderConsumer, GroupCoordinator, SubscriptionState, TopicPartition]:
    """Wire an OrderConsumer to a real GroupCoordinator and SubscriptionState.

    Args:
        client: Fake Kafka client handling coordinator_lookup, ready, and send.
        topic: Subscribed Kafka topic name.
        partition: Assigned Kafka partition index.
        offset: Consumed offset position to commit.
        group_id: Consumer group ID.
        generation: Active positive coordinator generation.
        member_id: Active non-empty coordinator member ID.
        coordinator_id: Initial coordinator broker node ID, or None if unknown.
        retry_backoff_ms: Retry sleep interval in milliseconds.

    Returns:
        Tuple of (consumer, coordinator, subscription, topic_partition).
    """
    loop = asyncio.get_running_loop()
    tp = TopicPartition(topic, partition)
    subscription = SubscriptionState()
    subscription.subscribe(topics={topic})
    subscription.assign_from_subscribed({tp})
    subscription.seek(tp, offset)

    coordinator = object.__new__(GroupCoordinator)
    coordinator._client = client
    coordinator._subscription = subscription
    coordinator.group_id = group_id
    coordinator.generation = generation
    coordinator.member_id = member_id
    coordinator.coordinator_id = coordinator_id
    coordinator._rejoin_needed_fut = loop.create_future()
    coordinator._coordinator_dead_fut = loop.create_future()
    coordinator._closing = loop.create_future()
    coordinator._coordinator_lookup_lock = asyncio.Lock()
    coordinator._commit_lock = asyncio.Lock()
    coordinator._retry_backoff_ms = retry_backoff_ms

    raw_consumer = object.__new__(AIOKafkaConsumer)
    raw_consumer._group_id = group_id
    raw_consumer._subscription = subscription
    raw_consumer._coordinator = coordinator

    engine = MatchingEngine(AsyncMock(), MarketDataAnalytics(order_book_cache.redis))
    consumer = OrderConsumer(matching_engine=engine, group_id=group_id)
    consumer.consumer = raw_consumer
    consumer._assignment_ready = True
    return consumer, coordinator, subscription, tp


class _BaseBoundCommitClient:
    """Minimal fake Kafka client for bound offset-commit tests."""

    async def coordinator_lookup(self, coord_type: Any, group_id: str) -> int:
        del coord_type, group_id
        return 0

    async def ready(self, node_id: int, group: Any = None) -> bool:
        del node_id, group
        return True

    async def force_metadata_update(self) -> None:
        return None


@pytest.mark.asyncio
async def test_bound_commit_rebalance_in_progress_requests_rejoin_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
):
    """Request coordinator rejoin and return False on RebalanceInProgress."""
    sent_requests: list[tuple[int, str]] = []

    class RebalanceCommitClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (request._consumer_group_generation_id, request._consumer_id)
            )
            return OffsetCommitResponse_v2(
                [("orders", [(0, RebalanceInProgressError.errno)])]
            )

    consumer, coordinator, subscription, _ = _build_bound_commit_harness(
        RebalanceCommitClient(),
        generation=4,
        member_id="member-4",
    )
    rejoin_spy = MagicMock(wraps=coordinator.request_rejoin)
    monkeypatch.setattr(coordinator, "request_rejoin", rejoin_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is False
    assert sent_requests == [(4, "member-4")]
    rejoin_spy.assert_called_once_with()
    assert coordinator._rejoin_needed_fut.done() is True
    assert coordinator.need_rejoin(subscription.subscription) is True
    # RebalanceInProgress requests a rejoin without clearing generation.
    assert coordinator.generation == 4
    assert coordinator.member_id == "member-4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_cls",
    [
        NotCoordinatorForGroupError,
        GroupCoordinatorNotAvailableError,
        RequestTimedOutError,
    ],
)
async def test_bound_commit_coordinator_dead_errors_mark_dead_and_retry_until_recovery(
    error_cls: type[BrokerResponseError],
    monkeypatch: pytest.MonkeyPatch,
):
    """Mark coordinator dead, rediscover it, and succeed on retry."""
    sent_requests: list[tuple[int, int, str]] = []
    lookup_calls = 0

    class RecoveringCoordinatorClient(_BaseBoundCommitClient):
        async def coordinator_lookup(self, coord_type: Any, group_id: str) -> int:
            nonlocal lookup_calls
            del coord_type, group_id
            lookup_calls += 1
            return 1

        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (
                    node_id,
                    request._consumer_group_generation_id,
                    request._consumer_id,
                )
            )
            if len(sent_requests) == 1:
                return OffsetCommitResponse_v2([("orders", [(0, error_cls.errno)])])
            return OffsetCommitResponse_v2([("orders", [(0, 0)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        RecoveringCoordinatorClient(),
        generation=5,
        member_id="member-5",
        coordinator_id=0,
    )
    dead_spy = MagicMock(wraps=coordinator.coordinator_dead)
    monkeypatch.setattr(coordinator, "coordinator_dead", dead_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is True
    dead_spy.assert_called_once_with()
    assert lookup_calls == 1
    assert coordinator.coordinator_id == 1
    assert sent_requests == [
        (0, 5, "member-5"),
        (1, 5, "member-5"),
    ]


@pytest.mark.asyncio
async def test_bound_commit_group_load_in_progress_retries_without_marking_dead(
    monkeypatch: pytest.MonkeyPatch,
):
    """Retry GroupLoadInProgressError without marking the coordinator dead."""
    sent_requests: list[tuple[int, int, str]] = []
    lookup_calls = 0

    class GroupLoadClient(_BaseBoundCommitClient):
        async def coordinator_lookup(self, coord_type: Any, group_id: str) -> int:
            nonlocal lookup_calls
            del coord_type, group_id
            lookup_calls += 1
            return 0

        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (
                    node_id,
                    request._consumer_group_generation_id,
                    request._consumer_id,
                )
            )
            if len(sent_requests) == 1:
                return OffsetCommitResponse_v2(
                    [("orders", [(0, GroupLoadInProgressError.errno)])]
                )
            return OffsetCommitResponse_v2([("orders", [(0, 0)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        GroupLoadClient(),
        generation=6,
        member_id="member-6",
    )
    dead_spy = MagicMock(wraps=coordinator.coordinator_dead)
    monkeypatch.setattr(coordinator, "coordinator_dead", dead_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is True
    dead_spy.assert_not_called()
    assert lookup_calls == 0
    assert sent_requests == [
        (0, 6, "member-6"),
        (0, 6, "member-6"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_cls", "expected_args"),
    [
        (TopicAuthorizationFailedError, ({"orders"},)),
        (GroupAuthorizationFailedError, ("matching-engine",)),
        (OffsetMetadataTooLargeError, ()),
        (InvalidCommitOffsetSizeError, ()),
        (UnknownError, ()),
    ],
)
async def test_bound_commit_non_retriable_broker_errors_propagate_without_retry(
    error_cls: type[BrokerResponseError],
    expected_args: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
):
    """Propagate fatal per-partition commit errors immediately on attempt 1."""
    attempts = 0

    class FatalBrokerErrorClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            nonlocal attempts
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            attempts += 1
            return OffsetCommitResponse_v2([("orders", [(0, error_cls.errno)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        FatalBrokerErrorClient(),
        generation=7,
        member_id="member-7",
    )
    dead_spy = MagicMock(wraps=coordinator.coordinator_dead)
    monkeypatch.setattr(coordinator, "coordinator_dead", dead_spy)
    target_generation = consumer._rebalance_generation

    with pytest.raises(error_cls) as exc_info:
        await consumer._commit_in_generation(target_generation)

    assert exc_info.value.args == expected_args
    assert attempts == 1
    dead_spy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "error_cls"),
    [
        ("transport_timeout", RequestTimedOutError),
        ("transport_connection", KafkaConnectionError),
        ("broker_not_coordinator", NotCoordinatorForGroupError),
        ("broker_coordinator_unavailable", GroupCoordinatorNotAvailableError),
    ],
)
async def test_bound_commit_exhausts_max_attempts_on_persistent_retriable_error(
    mode: str,
    error_cls: type[KafkaError],
    monkeypatch: pytest.MonkeyPatch,
):
    """Raise the last retriable error after exactly MAX_COMMIT_ATTEMPTS."""
    attempts = 0

    class PersistentRetriableErrorClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            nonlocal attempts
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            attempts += 1
            if mode.startswith("transport_"):
                raise error_cls(f"{mode}-attempt-{attempts}")
            assert issubclass(error_cls, BrokerResponseError)
            return OffsetCommitResponse_v2([("orders", [(0, error_cls.errno)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        PersistentRetriableErrorClient(),
        generation=8,
        member_id="member-8",
    )
    dead_spy = MagicMock(wraps=coordinator.coordinator_dead)
    monkeypatch.setattr(coordinator, "coordinator_dead", dead_spy)
    target_generation = consumer._rebalance_generation

    with pytest.raises(error_cls) as exc_info:
        await consumer._commit_in_generation(target_generation)

    assert attempts == MAX_COMMIT_ATTEMPTS
    assert dead_spy.call_count == MAX_COMMIT_ATTEMPTS
    if mode.startswith("transport_"):
        assert exc_info.value.args == (f"{mode}-attempt-{MAX_COMMIT_ATTEMPTS}",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "error_cls"),
    [
        ("retriable_transport", RequestTimedOutError),
        ("non_retriable_broker", TopicAuthorizationFailedError),
    ],
)
async def test_bound_commit_returns_false_when_ownership_lost_before_kafka_error(
    mode: str,
    error_cls: type[KafkaError],
    monkeypatch: pytest.MonkeyPatch,
):
    """Return False without sleeping or raising if ownership drops mid-commit."""
    attempts = 0
    coordinator_holder: dict[str, GroupCoordinator] = {}

    class OwnershipLossBeforeErrorClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            nonlocal attempts
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            attempts += 1
            # Invalidate coordinator identity while the commit is in flight.
            coordinator_holder["coordinator"].reset_generation()
            if mode == "retriable_transport":
                raise error_cls("in-flight timeout after generation loss")
            assert issubclass(error_cls, BrokerResponseError)
            return OffsetCommitResponse_v2([("orders", [(0, error_cls.errno)])])

    sleep_spy = AsyncMock()
    monkeypatch.setattr(order_consumer_module.asyncio, "sleep", sleep_spy)
    consumer, coordinator, _, _ = _build_bound_commit_harness(
        OwnershipLossBeforeErrorClient(),
        generation=9,
        member_id="member-9",
    )
    coordinator_holder["coordinator"] = coordinator
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is False
    assert attempts == 1
    sleep_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_bound_commit_unknown_member_id_resets_generation_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reset coordinator generation and return False on UnknownMemberIdError."""
    sent_requests: list[tuple[int, str]] = []

    class UnknownMemberCommitClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (request._consumer_group_generation_id, request._consumer_id)
            )
            return OffsetCommitResponse_v2(
                [("orders", [(0, UnknownMemberIdError.errno)])]
            )

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        UnknownMemberCommitClient(),
        generation=10,
        member_id="member-10",
    )
    reset_spy = MagicMock(wraps=coordinator.reset_generation)
    monkeypatch.setattr(coordinator, "reset_generation", reset_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is False
    assert sent_requests == [(10, "member-10")]
    reset_spy.assert_called_once_with()
    assert coordinator.generation == -1
    assert coordinator.member_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_cls",
    [
        RebalanceInProgressError,
        IllegalGenerationError,
        UnknownMemberIdError,
    ],
)
async def test_bound_commit_stale_identity_error_does_not_mutate_newer_coordinator(
    error_cls: type[BrokerResponseError],
    monkeypatch: pytest.MonkeyPatch,
):
    """Ignore stale rebalance/generation errors once coordinator advances."""
    coordinator_holder: dict[str, GroupCoordinator] = {}
    attempts = 0

    class AdvancingIdentityClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            nonlocal attempts
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            attempts += 1
            # Advance coordinator to a newer identity before returning the stale error.
            coordinator_holder["coordinator"].generation = 12
            coordinator_holder["coordinator"].member_id = "member-12"
            return OffsetCommitResponse_v2([("orders", [(0, error_cls.errno)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        AdvancingIdentityClient(),
        generation=11,
        member_id="member-11",
    )
    coordinator_holder["coordinator"] = coordinator
    rejoin_spy = MagicMock(wraps=coordinator.request_rejoin)
    reset_spy = MagicMock(wraps=coordinator.reset_generation)
    monkeypatch.setattr(coordinator, "request_rejoin", rejoin_spy)
    monkeypatch.setattr(coordinator, "reset_generation", reset_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is False
    assert attempts == 1
    rejoin_spy.assert_not_called()
    reset_spy.assert_not_called()
    assert coordinator.generation == 12
    assert coordinator.member_id == "member-12"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidation", ["reset_generation", "advance_identity"])
async def test_bound_commit_returns_false_when_ownership_lost_during_coordinator_lookup(
    invalidation: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Return False without sending if ownership drops during lookup."""
    coordinator_holder: dict[str, GroupCoordinator] = {}
    lookup_calls = 0
    sent_requests: list[tuple[int, str]] = []

    class LookupInvalidatingClient(_BaseBoundCommitClient):
        async def coordinator_lookup(self, coord_type: Any, group_id: str) -> int:
            nonlocal lookup_calls
            del coord_type, group_id
            lookup_calls += 1
            # Invalidate ownership while ensure_coordinator_known() is suspended.
            coordinator = coordinator_holder["coordinator"]
            if invalidation == "reset_generation":
                coordinator.reset_generation()
            else:
                coordinator.generation = 14
                coordinator.member_id = "member-14"
            return 0

        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (request._consumer_group_generation_id, request._consumer_id)
            )
            return OffsetCommitResponse_v2([("orders", [(0, 0)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        LookupInvalidatingClient(),
        generation=13,
        member_id="member-13",
        coordinator_id=None,
    )
    coordinator_holder["coordinator"] = coordinator
    acquire_spy = AsyncMock(wraps=coordinator._commit_lock.acquire)
    monkeypatch.setattr(coordinator._commit_lock, "acquire", acquire_spy)
    target_generation = consumer._rebalance_generation

    committed = await consumer._commit_in_generation(target_generation)

    assert committed is False
    assert lookup_calls == 1
    assert coordinator.coordinator_id == 0
    acquire_spy.assert_not_awaited()
    assert sent_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidation", ["reset_generation", "advance_identity"])
async def test_bound_commit_returns_false_when_ownership_lost_while_waiting_on_commit_lock(
    invalidation: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Return False without sending if ownership drops on commit lock."""
    sent_requests: list[tuple[int, str]] = []

    class RecordingCommitClient(_BaseBoundCommitClient):
        async def send(self, node_id: int, request: Any, *, group: Any = None) -> Any:
            del node_id, group
            assert isinstance(request, OffsetCommitRequest)
            sent_requests.append(
                (request._consumer_group_generation_id, request._consumer_id)
            )
            return OffsetCommitResponse_v2([("orders", [(0, 0)])])

    consumer, coordinator, _, _ = _build_bound_commit_harness(
        RecordingCommitClient(),
        generation=15,
        member_id="member-15",
        coordinator_id=0,
    )
    target_generation = consumer._rebalance_generation

    original_acquire = coordinator._commit_lock.acquire
    waiting_on_lock = asyncio.Event()
    acquire_calls = 0

    async def signal_then_acquire() -> bool:
        nonlocal acquire_calls
        acquire_calls += 1
        waiting_on_lock.set()
        return await original_acquire()

    await coordinator._commit_lock.acquire()
    lock_held = True
    commit_task: asyncio.Task[bool] | None = None
    monkeypatch.setattr(coordinator._commit_lock, "acquire", signal_then_acquire)
    try:
        commit_task = asyncio.create_task(
            consumer._commit_in_generation(target_generation)
        )
        await asyncio.wait_for(waiting_on_lock.wait(), timeout=2.0)
        assert not commit_task.done()
        if invalidation == "reset_generation":
            coordinator.reset_generation()
        else:
            coordinator.generation = 16
            coordinator.member_id = "member-16"
        coordinator._commit_lock.release()
        lock_held = False
        committed = await asyncio.wait_for(commit_task, timeout=2.0)
    finally:
        if commit_task is not None and not commit_task.done():
            commit_task.cancel()
            await asyncio.gather(commit_task, return_exceptions=True)
        if lock_held:
            coordinator._commit_lock.release()

    assert committed is False
    assert acquire_calls == 1
    assert sent_requests == []
    assert coordinator._commit_lock.locked() is False
