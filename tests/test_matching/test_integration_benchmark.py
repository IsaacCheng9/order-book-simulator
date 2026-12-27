import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from benchmarks.integration import integration_benchmark as bench_module
from order_book_simulator.common.cache import order_book_cache


@pytest.mark.asyncio
async def test_integration_benchmark_respects_env_and_producer_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Honour REDIS_URL, KAFKA_BOOTSTRAP_SERVERS, and repo Kafka settings."""
    captured_redis_urls: list[str] = []
    captured_producer_kwargs: list[dict[str, Any]] = []

    fake_redis = AsyncMock()
    fake_redis.aclose = AsyncMock()

    def fake_from_url(url: str, **kwargs: Any) -> Any:
        del kwargs
        captured_redis_urls.append(url)
        return fake_redis

    class FakeProducer:
        def __init__(self, **kwargs: Any) -> None:
            captured_producer_kwargs.append(kwargs)
            self.start = AsyncMock()
            self.stop = AsyncMock()
            self.send_and_wait = AsyncMock()

    monkeypatch.setenv("REDIS_URL", "redis://bench-redis:6379/7")
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "bench-kafka:9092")
    monkeypatch.setattr(bench_module.Redis, "from_url", fake_from_url)
    monkeypatch.setattr(bench_module, "AIOKafkaProducer", FakeProducer)

    engine, producer, redis_client = await bench_module.create_engine()
    try:
        assert redis_client is fake_redis
        assert order_book_cache.redis is fake_redis
        assert captured_redis_urls == ["redis://bench-redis:6379/7"]
        assert captured_producer_kwargs == [
            {
                "bootstrap_servers": "bench-kafka:9092",
                "linger_ms": 0,
                "max_batch_size": 8192,
                "compression_type": None,
                "acks": "all",
                "enable_idempotence": True,
            }
        ]
        assert engine.producer is producer
    finally:
        await bench_module.close_clients(producer, redis_client)


@pytest.mark.asyncio
@pytest.mark.parametrize("num_stocks", [1, 3])
async def test_integration_benchmark_never_races_same_stock_concurrently(
    num_stocks: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guarantee strict single-writer sequential order execution per stock."""
    in_flight_per_stock: dict[str, int] = {}
    processed_count = 0

    class TrackingEngine:
        async def process_order(self, order: dict[str, Any]) -> None:
            nonlocal processed_count
            stock_id = order["stock_id"]
            assert in_flight_per_stock.get(stock_id, 0) == 0, (
                f"Concurrent process_order detected on stock {stock_id}"
            )
            in_flight_per_stock[stock_id] = 1
            await asyncio.sleep(0)
            in_flight_per_stock[stock_id] = 0
            processed_count += 1

    fake_producer = AsyncMock()
    fake_redis = AsyncMock()

    async def fake_create_engine() -> tuple[Any, Any, Any]:
        return TrackingEngine(), fake_producer, fake_redis

    monkeypatch.setattr(bench_module, "create_engine", fake_create_engine)

    await bench_module.benchmark_insertion(num_orders=12, num_stocks=num_stocks)
    assert processed_count == 12
    await bench_module.benchmark_matching(num_orders=12, num_stocks=num_stocks)
    assert processed_count == 24
    await bench_module.benchmark_deep_book(
        num_levels=3, orders_per_level=2, num_stocks=num_stocks
    )
    assert processed_count == 24 + 6 * num_stocks
