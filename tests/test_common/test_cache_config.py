from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from order_book_simulator.common.cache import OrderBookCache, order_book_cache


@pytest.mark.asyncio
async def test_get_all_order_books_uses_scan_iter_instead_of_keys(
    monkeypatch: pytest.MonkeyPatch,
):
    """Iterate order book keys with SCAN rather than blocking KEYS."""
    stock_a = uuid4()
    stock_b = uuid4()
    await order_book_cache.set_order_book(stock_a, {"bids": [], "asks": []})
    await order_book_cache.set_order_book(stock_b, {"bids": [], "asks": []})
    await order_book_cache.redis.set(f"delta_seq:{stock_a}", 3)

    async def fail_on_keys(pattern: str) -> list[str]:
        raise AssertionError(f"Unexpected blocking KEYS call: {pattern}")

    monkeypatch.setattr(order_book_cache.redis, "keys", fail_on_keys)

    books = await order_book_cache.get_all_order_books()
    assert set(books.keys()) == {str(stock_a), str(stock_b)}


@pytest.mark.asyncio
async def test_get_all_order_books_uses_mget_instead_of_per_key_get(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fetch order book snapshots with batched MGET rather than per-key GET."""
    stock_a = uuid4()
    stock_b = uuid4()
    await order_book_cache.set_order_book(stock_a, {"bids": [], "asks": []})
    await order_book_cache.set_order_book(stock_b, {"bids": [], "asks": []})

    mget_calls: list[list[str]] = []
    original_mget = order_book_cache.redis.mget

    async def spy_mget(keys: list[str]) -> list[Any]:
        mget_calls.append(list(keys))
        return await original_mget(keys)

    async def fail_on_get(key: str) -> Any:
        raise AssertionError(f"Unexpected per-key GET call: {key}")

    monkeypatch.setattr(order_book_cache.redis, "mget", spy_mget)
    monkeypatch.setattr(order_book_cache.redis, "get", fail_on_get)

    books = await order_book_cache.get_all_order_books()
    assert list(books.keys()) == sorted([str(stock_a), str(stock_b)])
    assert len(mget_calls) == 1
    assert len(mget_calls[0]) == 2


@pytest.mark.asyncio
async def test_get_active_stock_ids_scans_keys_without_fetching_values(
    monkeypatch: pytest.MonkeyPatch,
):
    """List active stock IDs via key scan without calling GET or MGET."""
    stock_a = uuid4()
    stock_b = uuid4()
    await order_book_cache.set_order_book(stock_a, {"bids": [], "asks": []})
    await order_book_cache.set_order_book(stock_b, {"bids": [], "asks": []})
    await order_book_cache.redis.set(f"delta_seq:{stock_a}", 1)

    async def fail_on_read(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected value read: {args} {kwargs}")

    monkeypatch.setattr(order_book_cache.redis, "get", fail_on_read)
    monkeypatch.setattr(order_book_cache.redis, "mget", fail_on_read)

    active_ids = await order_book_cache.get_active_stock_ids()
    assert active_ids == sorted([str(stock_a), str(stock_b)])


def test_order_book_cache_reads_redis_url_from_env(
    monkeypatch: pytest.MonkeyPatch,
):
    """Resolve REDIS_URL lazily when no explicit URL is passed."""
    captured_urls: list[str] = []

    def fake_from_url(url: str, **kwargs: Any) -> Any:
        del kwargs
        captured_urls.append(url)
        return object()

    monkeypatch.setenv("REDIS_URL", "redis://custom-redis:6380/2")
    monkeypatch.setattr(
        "order_book_simulator.common.cache.Redis.from_url", fake_from_url
    )

    cache = OrderBookCache()
    _ = cache.redis
    assert captured_urls == ["redis://custom-redis:6380/2"]


@pytest.mark.asyncio
async def test_order_book_cache_close_is_noop_when_uninitialised(
    monkeypatch: pytest.MonkeyPatch,
):
    """Do not lazily open a Redis connection when closing an unused cache."""

    def fail_from_url(url: str, **kwargs: Any) -> Any:
        del url, kwargs
        raise AssertionError("Redis.from_url must not be called during close")

    monkeypatch.setattr(
        "order_book_simulator.common.cache.Redis.from_url", fail_from_url
    )

    cache = OrderBookCache()
    await cache.close()
    assert cache._redis is None


@pytest.mark.asyncio
async def test_order_book_cache_close_calls_aclose_and_resets_client():
    """Close an initialised Redis client with aclose and clear _redis."""
    fake_redis = AsyncMock()
    cache = OrderBookCache()
    cache.redis = cast(Redis, fake_redis)

    await cache.close()

    fake_redis.aclose.assert_awaited_once()
    assert cache._redis is None


@pytest.mark.asyncio
async def test_order_book_cache_close_handles_mock_without_aclose():
    """Reset _redis cleanly when a test double defines no close method."""
    cache = OrderBookCache()
    cache.redis = cast(Redis, object())

    await cache.close()

    assert cache._redis is None


@pytest.mark.asyncio
async def test_order_book_cache_close_logs_and_clears_on_close_error(
    caplog: pytest.LogCaptureFixture,
):
    """Clear _redis and log a warning without raising when aclose fails."""
    fake_redis = AsyncMock()
    fake_redis.aclose.side_effect = RuntimeError("redis socket closed")
    cache = OrderBookCache()
    cache.redis = cast(Redis, fake_redis)

    with caplog.at_level("WARNING"):
        await cache.close()

    fake_redis.aclose.assert_awaited_once()
    assert cache._redis is None
    assert "Error closing order book cache Redis client" in caplog.text
