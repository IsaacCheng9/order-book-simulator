import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaConnectionError
from fastapi import HTTPException

from order_book_simulator.common.models import (
    OrderRecord,
    OrderSide,
    OrderStatus,
    OrderType,
)
from order_book_simulator.gateway import producer as producer_module
from order_book_simulator.gateway.producer import OrderProducer
from order_book_simulator.market_data.db_consumer import MarketDataDBConsumer
from order_book_simulator.matching.matching_engine import MatchingEngine
from order_book_simulator.matching.order_consumer import OrderConsumer


@pytest.mark.asyncio
async def test_send_order_hides_kafka_internals_in_http_500():
    """Return a generic 500 detail when Kafka publish fails on order submit."""
    producer = OrderProducer()
    mock_kafka = AsyncMock()
    mock_kafka.send_and_wait.side_effect = KafkaConnectionError(
        "broker-internal-host:9092 refused"
    )
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    order_record: OrderRecord = {
        "id": uuid4(),
        "stock_id": uuid4(),
        "ticker": "AAPL",
        "user_id": uuid4(),
        "type": OrderType.LIMIT,
        "side": OrderSide.BUY,
        "price": Decimal("100.00"),
        "quantity": Decimal(10),
        "time_in_force": "GTC",
        "client_order_id": None,
        "status": OrderStatus.PENDING,
        "filled_quantity": Decimal(0),
        "total_fee": Decimal(0),
        "gateway_received_at": datetime.now(UTC).isoformat(),
    }

    with pytest.raises(HTTPException) as exc_info:
        await producer.send_order(order_record)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to submit order"
    assert "broker-internal-host" not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_cancel_order_hides_kafka_internals_in_http_500():
    """Return a generic 500 detail when Kafka publish fails on cancel."""
    producer = OrderProducer()
    mock_kafka = AsyncMock()
    mock_kafka.send_and_wait.side_effect = KafkaConnectionError(
        "broker-internal-host:9092 refused"
    )
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    with pytest.raises(HTTPException) as exc_info:
        await producer.cancel_order(uuid4(), uuid4(), "AAPL")

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to submit order cancellation"
    assert "broker-internal-host" not in str(exc_info.value.detail)


def test_kafka_clients_respect_bootstrap_servers_env_var(
    monkeypatch: pytest.MonkeyPatch,
):
    """Use KAFKA_BOOTSTRAP_SERVERS when bootstrap_servers is not passed."""
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka-broker:19092")

    producer = OrderProducer()
    order_consumer = OrderConsumer(matching_engine=cast(MatchingEngine, object()))
    db_consumer = MarketDataDBConsumer()

    assert producer.bootstrap_servers == "kafka-broker:19092"
    assert order_consumer.bootstrap_servers == "kafka-broker:19092"
    assert db_consumer.bootstrap_servers == "kafka-broker:19092"

    # Explicit constructor arguments take precedence over the environment.
    explicit_producer = OrderProducer(bootstrap_servers="explicit:9092")
    assert explicit_producer.bootstrap_servers == "explicit:9092"


@pytest.mark.asyncio
async def test_check_health_probes_broker_metadata_without_sending_to_orders():
    """Verify check_health fetches metadata without publishing to orders."""
    producer = OrderProducer()
    mock_kafka = MagicMock()
    mock_kafka.send_and_wait = AsyncMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(return_value=object())
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    assert await producer.check_health() is True
    mock_kafka.client.fetch_all_metadata.assert_awaited_once_with()
    mock_kafka.send_and_wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        KafkaConnectionError("broker unreachable"),
        OSError("network down"),
        TimeoutError("timed out"),
    ],
)
async def test_check_health_returns_false_on_broker_errors(error: Exception):
    """Return False when broker metadata probe fails or times out."""
    producer = OrderProducer()
    mock_kafka = MagicMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(side_effect=error)
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    assert await producer.check_health() is False


@pytest.mark.asyncio
async def test_check_health_uses_cache_within_ttl_and_bypasses_when_live(
    monkeypatch: pytest.MonkeyPatch,
):
    """Avoid redundant metadata probes within TTL while live checks bypass it."""
    current_time = 100.0
    monkeypatch.setattr(producer_module.time, "monotonic", lambda: current_time)

    producer = OrderProducer(health_cache_ttl=5.0)
    mock_kafka = MagicMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(return_value=object())
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    # First cached check probes Kafka and populates cache.
    assert await producer.check_health(use_cache=True) is True
    assert mock_kafka.client.fetch_all_metadata.await_count == 1

    # Second cached check within TTL reuses cached result.
    current_time = 103.0
    assert await producer.check_health(use_cache=True) is True
    assert mock_kafka.client.fetch_all_metadata.await_count == 1

    # Live check bypasses cache even within TTL.
    assert await producer.check_health(use_cache=False) is True
    assert mock_kafka.client.fetch_all_metadata.await_count == 2

    # Expired TTL triggers a fresh metadata probe.
    current_time = 109.0
    assert await producer.check_health(use_cache=True) is True
    assert mock_kafka.client.fetch_all_metadata.await_count == 3


@pytest.mark.asyncio
async def test_check_health_coalesces_concurrent_cached_probes():
    """Coalesce concurrent cached health checks into a single metadata probe."""
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def slow_fetch_metadata() -> object:
        probe_started.set()
        await release_probe.wait()
        return object()

    producer = OrderProducer(health_cache_ttl=5.0)
    assert producer.health_check_timeout < 2.0

    mock_kafka = MagicMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(side_effect=slow_fetch_metadata)
    producer.producer = cast(AIOKafkaProducer, mock_kafka)

    tasks = [
        asyncio.create_task(producer.check_health(use_cache=True)) for _ in range(20)
    ]
    await asyncio.wait_for(probe_started.wait(), timeout=1.0)
    release_probe.set()
    results = await asyncio.gather(*tasks)

    assert results == [True] * 20
    assert mock_kafka.client.fetch_all_metadata.await_count == 1


@pytest.mark.asyncio
async def test_check_health_cache_invalidated_on_stop_and_start(
    monkeypatch: pytest.MonkeyPatch,
):
    """Invalidate cached health across stop() and start() within TTL."""
    monkeypatch.setattr(producer_module.time, "monotonic", lambda: 100.0)

    def _make_kafka_mock(*, healthy: bool = True) -> MagicMock:
        mock_kafka = MagicMock()
        mock_kafka.start = AsyncMock()
        mock_kafka.stop = AsyncMock()
        mock_kafka.client = MagicMock()
        if healthy:
            mock_kafka.client.fetch_all_metadata = AsyncMock(return_value=object())
        else:
            mock_kafka.client.fetch_all_metadata = AsyncMock(
                side_effect=KafkaConnectionError("broker unreachable")
            )
        return mock_kafka

    kafka_instances = [
        _make_kafka_mock(healthy=True),
        _make_kafka_mock(healthy=True),
        _make_kafka_mock(healthy=False),
    ]
    created_iter = iter(kafka_instances)
    monkeypatch.setattr(
        producer_module,
        "AIOKafkaProducer",
        lambda **kwargs: next(created_iter),
    )

    order_producer = OrderProducer(health_cache_ttl=5.0)
    await order_producer.start()
    assert await order_producer.check_health(use_cache=True) is True
    assert kafka_instances[0].client.fetch_all_metadata.await_count == 1

    # Stopping clears the cache and makes check_health return False.
    await order_producer.stop()
    assert order_producer._last_health_result is None
    assert order_producer._last_health_checked_at is None
    assert await order_producer.check_health(use_cache=True) is False

    # Restarting within TTL must probe the replacement producer rather than
    # reusing any stale cached result.
    await order_producer.start()
    assert await order_producer.check_health(use_cache=True) is True
    assert kafka_instances[1].client.fetch_all_metadata.await_count == 1

    # Direct restart without stop() must also invalidate the cached True result.
    await order_producer.start()
    assert await order_producer.check_health(use_cache=True) is False
    assert kafka_instances[2].client.fetch_all_metadata.await_count == 1


@pytest.mark.asyncio
async def test_check_health_returns_false_when_stopped_while_waiting_on_lock():
    """Return False if producer becomes None while waiting on the health lock."""
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def slow_fetch_metadata() -> object:
        probe_started.set()
        await release_probe.wait()
        return object()

    order_producer = OrderProducer(health_cache_ttl=5.0)
    mock_kafka = MagicMock()
    mock_kafka.stop = AsyncMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(side_effect=slow_fetch_metadata)
    order_producer.producer = cast(AIOKafkaProducer, mock_kafka)

    first_check = asyncio.create_task(order_producer.check_health(use_cache=True))
    await asyncio.wait_for(probe_started.wait(), timeout=1.0)

    # Queue a second cached caller behind _health_check_lock while producer is
    # still present, then stop the producer before the lock is released.
    waiting_check = asyncio.create_task(order_producer.check_health(use_cache=True))
    await asyncio.sleep(0)
    await order_producer.stop()
    release_probe.set()

    first_result, waiting_result = await asyncio.gather(first_check, waiting_check)

    assert first_result is True
    assert waiting_result is False
    assert order_producer._last_health_result is None
    assert order_producer._last_health_checked_at is None
    assert mock_kafka.client.fetch_all_metadata.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_use_cache", [False, True])
async def test_stale_inflight_probe_does_not_repopulate_replacement_cache(
    monkeypatch: pytest.MonkeyPatch,
    initial_use_cache: bool,
):
    """Ignore an old producer's probe result after stop() and start()."""
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def slow_fetch_metadata() -> object:
        probe_started.set()
        await release_probe.wait()
        return object()

    initial_kafka = MagicMock()
    initial_kafka.start = AsyncMock()
    initial_kafka.stop = AsyncMock()
    initial_kafka.client = MagicMock()
    initial_kafka.client.fetch_all_metadata = AsyncMock(side_effect=slow_fetch_metadata)

    replacement_kafka = MagicMock()
    replacement_kafka.start = AsyncMock()
    replacement_kafka.stop = AsyncMock()
    replacement_kafka.client = MagicMock()
    replacement_kafka.client.fetch_all_metadata = AsyncMock(
        side_effect=KafkaConnectionError("replacement broker unreachable")
    )

    created_iter = iter([initial_kafka, replacement_kafka])
    monkeypatch.setattr(
        producer_module,
        "AIOKafkaProducer",
        lambda **kwargs: next(created_iter),
    )

    order_producer = OrderProducer(health_cache_ttl=5.0)
    await order_producer.start()

    stale_probe = asyncio.create_task(
        order_producer.check_health(use_cache=initial_use_cache)
    )
    await asyncio.wait_for(probe_started.wait(), timeout=1.0)

    await order_producer.stop()
    await order_producer.start()

    release_probe.set()
    assert await stale_probe is True
    assert order_producer._last_health_result is None
    assert order_producer._last_health_checked_at is None

    # A cached check must probe the unreachable replacement producer rather
    # than returning the stale True result from the replaced producer.
    assert await order_producer.check_health(use_cache=True) is False
    assert replacement_kafka.client.fetch_all_metadata.await_count == 1


@pytest.mark.asyncio
async def test_inflight_probe_completing_during_stop_does_not_repopulate_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    """Detach producer before awaiting stop() so probes cannot repopulate cache."""
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    async def slow_fetch_metadata() -> object:
        probe_started.set()
        await release_probe.wait()
        return object()

    async def slow_stop() -> None:
        stop_started.set()
        await release_stop.wait()

    kafka = MagicMock()
    kafka.start = AsyncMock()
    kafka.stop = AsyncMock(side_effect=slow_stop)
    kafka.client = MagicMock()
    kafka.client.fetch_all_metadata = AsyncMock(side_effect=slow_fetch_metadata)
    monkeypatch.setattr(producer_module, "AIOKafkaProducer", lambda **kwargs: kafka)

    order_producer = OrderProducer(health_cache_ttl=5.0)
    await order_producer.start()

    probe_task = asyncio.create_task(order_producer.check_health(use_cache=False))
    await asyncio.wait_for(probe_started.wait(), timeout=1.0)

    stop_task = asyncio.create_task(order_producer.stop())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    # Probe completes while producer.stop() is still suspended.
    release_probe.set()
    assert await probe_task is True

    release_stop.set()
    await stop_task

    assert order_producer.producer is None
    assert order_producer._last_health_result is None
    assert order_producer._last_health_checked_at is None
