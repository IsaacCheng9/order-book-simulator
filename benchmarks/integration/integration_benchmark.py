"""
Integration benchmark using real async Redis and Kafka.

This benchmark measures end-to-end performance with actual I/O operations,
providing realistic production performance metrics. Unlike the unit benchmark
which uses mocks, this shows the true impact of async Redis and other
optimisations.

Each stock's orders are processed strictly sequentially (matching the
single-writer-per-stock invariant of OrderConsumer) to avoid concurrent
same-stock races; multi-stock runs isolate independent stocks across workers.

Requires Docker Compose services to be running - run the following commands:

docker compose up -d redis kafka
sleep 5
uv run python benchmarks/integration/integration_benchmark.py
docker compose down -v
"""

import asyncio
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from aiokafka import AIOKafkaProducer
from redis.asyncio import Redis

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.models import OrderSide, OrderType
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching.matching_engine import MatchingEngine

DEFAULT_KAFKA_BOOTSTRAP_SERVERS = "localhost:29092"
DEFAULT_REDIS_URL = "redis://localhost:6379/1"


def get_kafka_bootstrap_servers() -> str:
    """Resolve Kafka bootstrap servers from the environment."""
    return os.getenv("KAFKA_BOOTSTRAP_SERVERS", DEFAULT_KAFKA_BOOTSTRAP_SERVERS)


def get_redis_url() -> str:
    """Resolve the Redis URL from the environment."""
    return os.getenv("REDIS_URL", DEFAULT_REDIS_URL)


def create_order(
    stock_id: UUID,
    price: Decimal,
    side: OrderSide = OrderSide.BUY,
    ticker: str = "TEST",
) -> dict[str, Any]:
    """Create a test order with the specified price, side, and stock.

    Args:
        stock_id: The stock ID for the order.
        price: The price of the order.
        side: The side of the order.
        ticker: The stock ticker symbol.

    Returns:
        A dictionary representing the test order.
    """
    return {
        "id": str(uuid4()),
        "stock_id": str(stock_id),
        "ticker": ticker,
        "price": price,
        "quantity": Decimal(100),
        "side": side,
        "order_type": OrderType.LIMIT,
        "created_at": datetime.now(UTC),
    }


async def create_engine() -> tuple[MatchingEngine, AIOKafkaProducer, Redis]:
    """Create a MatchingEngine wired to real async Redis and Kafka clients.

    Aligns Kafka producer durability and framing settings with OrderProducer
    (no gzip compression, ``acks='all'``, idempotent delivery) and honours
    ``REDIS_URL`` and ``KAFKA_BOOTSTRAP_SERVERS``.

    Returns:
        A tuple of the matching engine and its external clients.
    """
    redis_client = Redis.from_url(get_redis_url())
    order_book_cache.redis = redis_client

    producer = AIOKafkaProducer(
        bootstrap_servers=get_kafka_bootstrap_servers(),
        linger_ms=0,
        max_batch_size=8192,
        compression_type=None,
        acks="all",
        enable_idempotence=True,
    )
    try:
        await producer.start()
        analytics = MarketDataAnalytics(redis_client)
        engine = MatchingEngine(producer, analytics)
        return engine, producer, redis_client
    except Exception:
        await close_clients(producer, redis_client)
        raise


async def close_clients(producer: AIOKafkaProducer, redis_client: Redis) -> None:
    """Close the benchmark's external clients."""
    try:
        await producer.stop()
    finally:
        await redis_client.aclose()


async def _run_stock_stream(
    engine: MatchingEngine, orders: list[dict[str, Any]]
) -> None:
    """Process one stock's order stream strictly sequentially."""
    for order in orders:
        await engine.process_order(order)


async def _run_isolated_stock_streams(
    engine: MatchingEngine,
    streams: list[list[dict[str, Any]]],
) -> None:
    """Run independent per-stock streams sequentially per stock."""
    if len(streams) == 1:
        await _run_stock_stream(engine, streams[0])
        return
    await asyncio.gather(*(_run_stock_stream(engine, orders) for orders in streams))


async def benchmark_insertion(num_orders: int = 1_000, num_stocks: int = 1) -> float:
    """Benchmark non-crossing limit order insertion with per-stock isolation.

    Args:
        num_orders: Total number of orders to insert across all stocks.
        num_stocks: Number of isolated stocks to partition orders across.

    Returns:
        The number of orders processed per second.
    """
    if num_stocks < 1:
        raise ValueError("num_stocks must be at least 1")

    engine, producer, redis_client = await create_engine()
    stocks = [(uuid4(), f"TEST{idx}") for idx in range(num_stocks)]
    streams: list[list[dict[str, Any]]] = [[] for _ in range(num_stocks)]
    for i in range(num_orders):
        bucket = i % num_stocks
        stock_id, ticker = stocks[bucket]
        streams[bucket].append(
            create_order(stock_id, Decimal(100 + i % 100), OrderSide.BUY, ticker=ticker)
        )

    try:
        start = time.perf_counter()
        await _run_isolated_stock_streams(engine, streams)
        elapsed = time.perf_counter() - start
    finally:
        await close_clients(producer, redis_client)

    orders_per_second = num_orders / elapsed
    print(
        f"Inserted {num_orders:,} orders across {num_stocks} stock(s) in "
        f"{elapsed:.3f} seconds ({orders_per_second:,.2f} orders/second)"
    )
    return orders_per_second


async def benchmark_matching(num_orders: int = 1_000, num_stocks: int = 1) -> float:
    """Benchmark alternating buy/sell matching with per-stock isolation.

    Args:
        num_orders: Total number of orders to process across all stocks.
        num_stocks: Number of isolated stocks to partition orders across.

    Returns:
        The number of orders processed per second.
    """
    if num_stocks < 1:
        raise ValueError("num_stocks must be at least 1")

    engine, producer, redis_client = await create_engine()
    price = Decimal(100)
    stocks = [(uuid4(), f"TEST{idx}") for idx in range(num_stocks)]
    streams: list[list[dict[str, Any]]] = [[] for _ in range(num_stocks)]
    for i in range(num_orders):
        bucket = i % num_stocks
        stock_id, ticker = stocks[bucket]
        per_stock_idx = len(streams[bucket])
        side = OrderSide.BUY if per_stock_idx % 2 == 0 else OrderSide.SELL
        streams[bucket].append(create_order(stock_id, price, side, ticker=ticker))

    try:
        start = time.perf_counter()
        await _run_isolated_stock_streams(engine, streams)
        elapsed = time.perf_counter() - start
    finally:
        await close_clients(producer, redis_client)

    orders_per_second = num_orders / elapsed
    print(
        f"Matched {num_orders:,} orders across {num_stocks} stock(s) in "
        f"{elapsed:.3f} seconds ({orders_per_second:,.2f} orders/second)"
    )
    return orders_per_second


async def benchmark_deep_book(
    num_levels: int = 100,
    orders_per_level: int = 10,
    num_stocks: int = 1,
) -> float:
    """Benchmark deep-book order insertion with per-stock sequential isolation.

    Args:
        num_levels: Number of price levels per stock.
        orders_per_level: Number of orders per price level.
        num_stocks: Number of isolated stocks to run in parallel.

    Returns:
        The number of orders processed per second.
    """
    if num_stocks < 1:
        raise ValueError("num_stocks must be at least 1")

    engine, producer, redis_client = await create_engine()
    orders_per_stock = num_levels * orders_per_level
    total_orders = orders_per_stock * num_stocks
    streams: list[list[dict[str, Any]]] = []
    for stock_idx in range(num_stocks):
        stock_id = uuid4()
        ticker = f"DEEP{stock_idx}"
        streams.append(
            [
                create_order(
                    stock_id,
                    Decimal(100 + i // orders_per_level),
                    OrderSide.BUY,
                    ticker=ticker,
                )
                for i in range(orders_per_stock)
            ]
        )

    try:
        start = time.perf_counter()
        await _run_isolated_stock_streams(engine, streams)
        elapsed = time.perf_counter() - start
    finally:
        await close_clients(producer, redis_client)

    orders_per_second = total_orders / elapsed
    print(
        f"Inserted {total_orders:,} orders ({num_levels:,} levels x "
        f"{orders_per_level:,} orders/level across {num_stocks} stock(s)) "
        f"in {elapsed:.3f} seconds ({orders_per_second:,.2f} orders/second)"
    )
    return orders_per_second


async def main() -> None:
    """Runs all integration benchmarks."""
    print("=" * 80)
    print("Integration Benchmark (Real Async Redis + Kafka)")
    print("=" * 80)
    print()
    print(f"Redis URL: {get_redis_url()}")
    print(f"Kafka bootstrap servers: {get_kafka_bootstrap_servers()}")
    print("Mode: sequential per stock (single-writer invariant, no same-stock races)")
    print()

    await benchmark_insertion(1_000, num_stocks=1)
    await benchmark_matching(1_000, num_stocks=1)
    await benchmark_deep_book(100, 10, num_stocks=1)


if __name__ == "__main__":
    asyncio.run(main())
