import asyncio
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from order_book_simulator.common.models import OrderBookState, OrderSide, OrderType
from order_book_simulator.market_data.analytics import (
    _MIGRATE_LEGACY_TRADE_LUA,
    _RECORD_STATE_ANALYTICS_LUA,
    MarketDataAnalytics,
)
from order_book_simulator.matching.matching_engine import MatchingEngine
from tests.conftest import create_price_level

# add stream storage next to mock_data
streams: dict[str, list[tuple[str, dict]]] = {}


@pytest.mark.asyncio
async def test_record_state_and_depth(redis_stream_client):
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    now = datetime.now(UTC)

    state = OrderBookState(
        stock_id=stock_id,
        ticker="AAPL",
        bids=[
            create_price_level(price=Decimal("100.00"), quantity=Decimal(10)),
            create_price_level(price=Decimal("99.50"), quantity=Decimal(5)),
        ],
        asks=[
            create_price_level(price=Decimal("101.00"), quantity=Decimal(7)),
        ],
        last_trade_price=Decimal("100.50"),
        last_trade_quantity=Decimal(2),
        last_update_time=now,
    )
    await analytics.record_state(state)

    depth = await analytics.get_market_depth(stock_id)
    # Sum of bid quantity is 15.
    assert depth["bid_depth"] == Decimal(15)
    # Sum of ask quantity is 7.
    assert depth["ask_depth"] == Decimal(7)
    # Difference between bid and ask prices is 1.00.
    assert depth["spread"] == Decimal("1.00")
    # Middle of the highest bid and lowest ask is 100.50.
    assert depth["mid_price"] == Decimal("100.50")


@pytest.mark.asyncio
async def test_get_vwap(redis_stream_client):
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    base = datetime.now(UTC)

    # Two trades: (100 * 2) and (102 * 3) => VWAP = (200 + 306) / (2 + 3) = 101.2
    trades = [(Decimal(100), Decimal(2)), (Decimal(102), Decimal(3))]
    for index, (price, quantity) in enumerate(trades):
        state = OrderBookState(
            stock_id=stock_id,
            ticker="AAPL",
            bids=[],
            asks=[],
            last_trade_price=price,
            last_trade_quantity=quantity,
            last_update_time=base + timedelta(seconds=index),
        )
        await analytics.record_state(state)

    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=5))
    assert isinstance(vwap, Decimal)
    assert vwap == Decimal("101.2")


@pytest.mark.asyncio
async def test_get_vwap_returns_none_when_window_has_no_trades(redis_stream_client):
    """Returns None instead of NaN when stream entries contain no trades."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[create_price_level(Decimal("100.00"), Decimal(10))],
        ask_levels=[create_price_level(Decimal("101.00"), Decimal(5))],
        last_trade_price=None,
        last_trade_quantity=None,
        trades=[],
    )

    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=5))
    assert vwap is None


@pytest.mark.asyncio
async def test_get_vwap_accounts_for_every_fill_in_multi_fill_sweep(
    redis_stream_client,
    mock_kafka_producer: AsyncMock,
):
    """Includes every fill from a multi-level sweep rather than only the last."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)
    engine = MatchingEngine(mock_kafka_producer, analytics)

    for price, qty in (
        (Decimal("100.00"), Decimal(10)),
        (Decimal("104.00"), Decimal(30)),
    ):
        await engine.process_order(
            {
                "id": str(uuid4()),
                "stock_id": str(stock_id),
                "ticker": "AAPL",
                "price": price,
                "quantity": qty,
                "side": OrderSide.SELL,
                "order_type": OrderType.LIMIT,
            }
        )

    await engine.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "price": Decimal("105.00"),
            "quantity": Decimal(40),
            "side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
        }
    )

    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=5))
    # (100 * 10 + 104 * 30) / 40 = 103 (vs 102 unweighted mean, 104 last fill).
    assert vwap == Decimal(103)


@pytest.mark.asyncio
async def test_get_vwap_ignores_carried_last_trade_when_trades_empty(
    redis_stream_client,
):
    """Passing trades=[] never double-counts a carried-over last_trade_*."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[],
    )

    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=5)) is None


@pytest.mark.asyncio
async def test_get_vwap_decodes_bytes_stream_fields(
    redis_stream_client,
    monkeypatch: pytest.MonkeyPatch,
):
    """Handle Redis clients returning bytes keys and values in stream entries."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    async def bytes_xrange(key, min, max, **kwargs):
        if key == f"market_data_trades:{stock_id}":
            return [
                (
                    b"1-0",
                    {
                        b"trade_notional": b"1000.00",
                        b"trade_volume": b"10",
                    },
                ),
            ]
        return [
            (
                b"1-0",
                {
                    b"trade_notional": b"1000.00",
                    b"trade_volume": b"10",
                    b"trade_stream_mirrored": b"1",
                },
            ),
            (
                b"2-0",
                {
                    b"last_trade_price": b"104.00",
                    b"last_trade_quantity": b"30",
                },
            ),
        ]

    monkeypatch.setattr(redis_stream_client, "xrange", bytes_xrange)

    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=5)) == Decimal(
        103
    )


@pytest.mark.asyncio
async def test_get_vwap_queries_open_upper_stream_bound(
    redis_stream_client,
    monkeypatch: pytest.MonkeyPatch,
):
    """Passes max='+' to xrange so current-millisecond entries are not dropped."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)
    recorded_kwargs: list[dict] = []

    async def spy_xrange(key, min, max, **kwargs):
        recorded_kwargs.append({"key": key, "min": min, "max": max})
        return []

    monkeypatch.setattr(redis_stream_client, "xrange", spy_xrange)

    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) is None
    assert recorded_kwargs and recorded_kwargs[0]["max"] == "+"


@pytest.mark.asyncio
async def test_get_vwap_survives_1500_non_trade_depth_updates(redis_stream_client):
    """Keep trade entries available for 1-minute VWAP past 1,000 depth updates."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)
    bids = [create_price_level(Decimal("100.00"), Decimal(10))]
    asks = [create_price_level(Decimal("101.00"), Decimal(10))]

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=bids,
        ask_levels=asks,
        last_trade_price=Decimal("100.50"),
        last_trade_quantity=Decimal(25),
        trades=[{"price": Decimal("100.50"), "quantity": Decimal(25)}],
        sequence_number=1,
    )

    for seq in range(2, 1502):
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            bid_levels=bids,
            ask_levels=asks,
            last_trade_price=Decimal("100.50"),
            last_trade_quantity=Decimal(25),
            trades=[],
            sequence_number=seq,
        )

    # Confirm the combined depth stream evicted the original trade entry.
    depth_entries = await redis_stream_client.xrange(
        f"market_data:{stock_id}", min="-", max="+"
    )
    assert len(depth_entries) == 1000
    assert all(fields["trade_volume"] == "" for _, fields in depth_entries)

    # VWAP must still include the trade from the dedicated trade stream.
    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=1))
    assert vwap == Decimal("100.50")


@pytest.mark.asyncio
async def test_record_trade_stream_uses_minid_and_deduplicates_sequence(
    redis_stream_client,
    monkeypatch: pytest.MonkeyPatch,
):
    """Trim the trade stream by minid (not maxlen) and skip duplicate seqs."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)
    xadd_calls: list[dict] = []
    original_xadd = redis_stream_client.xadd

    async def spy_xadd(key, fields, **kwargs):
        xadd_calls.append({"key": key, "fields": fields, "kwargs": kwargs})
        return await original_xadd(key, fields, **kwargs)

    monkeypatch.setattr(redis_stream_client, "xadd", spy_xadd)

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(10)}],
        sequence_number=7,
    )
    # Replaying the same sequence number must not append duplicate entries.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(10)}],
        sequence_number=7,
    )

    trade_calls = [
        call for call in xadd_calls if call["key"] == f"market_data_trades:{stock_id}"
    ]
    assert len(trade_calls) == 1
    assert "minid" in trade_calls[0]["kwargs"]
    assert "maxlen" not in trade_calls[0]["kwargs"]


@pytest.mark.asyncio
async def test_record_trade_stream_deduplicates_after_crash_before_depth_write(
    redis_stream_client,
):
    """Avoid duplicating market_data_trades when depth stream missed the write."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(10)}],
        sequence_number=7,
    )

    # Simulate a crash after the trade-stream xadd and before the depth-stream
    # xadd by deleting market_data:{stock_id}, then replaying sequence 7.
    await redis_stream_client.delete(f"market_data:{stock_id}")
    assert (
        await redis_stream_client.xrange(f"market_data:{stock_id}", min="-", max="+")
        == []
    )

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(10)}],
        sequence_number=7,
    )

    trade_entries = await redis_stream_client.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    depth_entries = await redis_stream_client.xrange(
        f"market_data:{stock_id}", min="-", max="+"
    )
    assert len(trade_entries) == 1
    assert len(depth_entries) == 1
    assert depth_entries[0][1]["sequence_number"] == "7"


@pytest.mark.asyncio
async def test_get_vwap_merges_pre_deploy_legacy_and_post_deploy_trades(
    redis_stream_client,
    monkeypatch: pytest.MonkeyPatch,
):
    """Preserve earlier legacy stream trades after the first post-deploy trade."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)
    now = datetime.now(UTC)

    # Pre-deploy legacy trade recorded only in market_data:{stock_id}.
    legacy_state = OrderBookState(
        stock_id=stock_id,
        ticker="AAPL",
        bids=[],
        asks=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        last_update_time=now - timedelta(seconds=20),
    )
    await analytics.record_state(legacy_state)

    # Post-deploy trade recorded in both market_data_trades and market_data.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[{"price": Decimal("104.00"), "quantity": Decimal(30)}],
        sequence_number=2,
    )

    xrange_calls: list[dict] = []
    original_xrange = redis_stream_client.xrange

    async def spy_xrange(key, min, max, **kwargs):
        xrange_calls.append({"key": key, "min": min, "max": max})
        return await original_xrange(key, min=min, max=max, **kwargs)

    monkeypatch.setattr(redis_stream_client, "xrange", spy_xrange)

    # Combined VWAP: (100 * 10 + 104 * 30) / (10 + 30) = 103.
    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=1))
    assert vwap == Decimal(103)

    # Confirm both streams were queried with '+' and mirrored depth entries
    # were marked and skipped rather than double-counted.
    depth_entries = await original_xrange(f"market_data:{stock_id}", min="-", max="+")
    assert len(xrange_calls) == 2
    assert xrange_calls[0]["key"] == f"market_data_trades:{stock_id}"
    assert xrange_calls[0]["max"] == "+"
    assert xrange_calls[1]["key"] == f"market_data:{stock_id}"
    assert xrange_calls[1]["max"] == "+"
    assert depth_entries[-1][1]["trade_stream_mirrored"] == "1"


def _parse_test_stream_id(entry_id: str | bytes) -> tuple[int, int]:
    """Parse a '<ms>-<seq>' Redis stream ID into an integer tuple."""
    decoded = entry_id.decode("utf-8") if isinstance(entry_id, bytes) else entry_id
    ms_part, _, seq_part = decoded.partition("-")
    return int(ms_part), int(seq_part or "0")


class _RangeAwareStreamRedis:
    """Minimal Redis Stream test double with monotonic IDs and xrange bounds."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict]]] = {}
        self.kv: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.kv.get(key)

    async def set(self, key: str, value: Any) -> None:
        self.kv[key] = value

    async def xadd(
        self,
        key: str,
        fields: dict,
        *,
        id: str | bytes = "*",
        entry_id: str | None = None,
        maxlen: int | None = None,
        minid: str | bytes | None = None,
        **kwargs,
    ) -> str:
        stream = self.streams.setdefault(key, [])
        requested_id = entry_id if entry_id is not None else id
        if isinstance(requested_id, bytes):
            requested_id = requested_id.decode("utf-8")
        if requested_id == "*":
            ts_ms = int(datetime.now(UTC).timestamp() * 1000)
            if stream:
                last_ms, last_seq = _parse_test_stream_id(stream[-1][0])
                if ts_ms <= last_ms:
                    ts_ms = last_ms
                    seq = last_seq + 1
                else:
                    seq = 0
            else:
                seq = 0
            resolved_id = f"{ts_ms}-{seq}"
        else:
            parsed = _parse_test_stream_id(requested_id)
            if parsed <= (0, 0):
                raise ResponseError("The ID specified in XADD must be greater than 0-0")
            if stream and parsed <= _parse_test_stream_id(stream[-1][0]):
                raise ResponseError(
                    "The ID specified in XADD is equal or smaller than the "
                    "target stream top item"
                )
            resolved_id = f"{parsed[0]}-{parsed[1]}"
        stream.append((resolved_id, dict(fields)))
        if minid is not None:
            min_bound = _parse_test_stream_id(minid)
            stream[:] = [
                item for item in stream if _parse_test_stream_id(item[0]) >= min_bound
            ]
        if maxlen and len(stream) > maxlen:
            self.streams[key] = stream[-maxlen:]
        return resolved_id

    async def xrevrange(
        self,
        key: str,
        max: str = "+",
        min: str = "-",
        count: int = 1,
        **kwargs,
    ) -> list[tuple[str, dict]]:
        return list(reversed(self.streams.get(key, [])))[:count]

    async def xrange(
        self,
        key: str,
        min: str = "-",
        max: str = "+",
        **kwargs,
    ) -> list[tuple[str, dict]]:
        result: list[tuple[str, dict]] = []
        min_bound = None if min == "-" else _parse_test_stream_id(min.lstrip("("))
        min_exclusive = min.startswith("(")
        max_bound = None if max == "+" else _parse_test_stream_id(max.lstrip("("))
        max_exclusive = max.startswith("(")
        for entry_id, fields in self.streams.get(key, []):
            parsed = _parse_test_stream_id(entry_id)
            if min_bound is not None:
                if min_exclusive and parsed <= min_bound:
                    continue
                if not min_exclusive and parsed < min_bound:
                    continue
            if max_bound is not None:
                if max_exclusive and parsed >= max_bound:
                    continue
                if not max_exclusive and parsed > max_bound:
                    continue
            result.append((entry_id, fields))
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_first", [True, False])
async def test_get_vwap_merges_same_millisecond_legacy_and_new_trades_both_orders(
    legacy_first: bool,
):
    """Merge same-ms legacy and mirrored trades accurately in either write order."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]

    now = datetime.now(UTC)
    same_ms = int(now.timestamp() * 1000)

    async def write_legacy() -> None:
        # Unmirrored legacy depth entry (10 @ 100.00) in the same millisecond.
        await fake_redis.xadd(
            f"market_data:{stock_id}",
            {
                "timestamp": now.isoformat(),
                "last_trade_price": "100.00",
                "last_trade_quantity": "10",
            },
            entry_id=f"{same_ms}-{'0' if legacy_first else '1'}",
        )

    async def write_new() -> None:
        # Dedicated trade stream gets independent per-stream ID <same_ms>-0.
        await fake_redis.xadd(
            f"market_data_trades:{stock_id}",
            {
                "timestamp": now.isoformat(),
                "trade_notional": "3120.00",
                "trade_volume": "30",
                "last_trade_price": "104.00",
                "last_trade_quantity": "30",
                "sequence_number": "2",
            },
            entry_id=f"{same_ms}-0",
        )
        await fake_redis.xadd(
            f"market_data:{stock_id}",
            {
                "timestamp": now.isoformat(),
                "trade_notional": "3120.00",
                "trade_volume": "30",
                "last_trade_price": "104.00",
                "last_trade_quantity": "30",
                "trade_stream_mirrored": "1",
                "sequence_number": "2",
            },
            entry_id=f"{same_ms}-{'1' if legacy_first else '0'}",
        )

    if legacy_first:
        await write_legacy()
        await write_new()
    else:
        await write_new()
        await write_legacy()

    # Combined VWAP: (100 * 10 + 104 * 30) / (10 + 30) = 103.
    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=1))
    assert vwap == Decimal(103)


@pytest.mark.asyncio
async def test_crash_replay_does_not_resurrect_expired_trade_in_vwap():
    """Keep expired trades out of 1-minute VWAP after a delayed crash replay."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]

    expired_at = datetime.now(UTC) - timedelta(seconds=65)
    expired_ms = int(expired_at.timestamp() * 1000)

    # Seed a 65-second-old trade in market_data_trades at sequence 7 while
    # market_data:{stock_id} is empty (crash before depth write).
    await fake_redis.xadd(
        f"market_data_trades:{stock_id}",
        {
            "timestamp": expired_at.isoformat(),
            "trade_notional": "1000.00",
            "trade_volume": "10",
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
            "sequence_number": "7",
        },
        entry_id=f"{expired_ms}-0",
    )

    # Replay sequence 7 now; trade stream deduplicates, depth stream writes a
    # fresh entry stamped with trade_stream_mirrored='1'.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("100.00"),
        last_trade_quantity=Decimal(10),
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(10)}],
        sequence_number=7,
    )

    trade_entries = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    depth_entries = await fake_redis.xrange(f"market_data:{stock_id}", min="-", max="+")
    assert len(trade_entries) == 1
    assert len(depth_entries) == 1
    assert depth_entries[0][1]["trade_stream_mirrored"] == "1"

    # The 65-second-old trade must remain expired in a 1-minute window.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) is None
    # It is still visible in a wider 2-minute window without double-counting.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=2)) == Decimal(
        100
    )


@pytest.mark.asyncio
async def test_get_market_depth_decodes_bytes_stream_fields(
    redis_stream_client,
    monkeypatch: pytest.MonkeyPatch,
):
    """Handle decode_responses=False Redis clients without raising KeyError."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    async def bytes_xrevrange(key, max="+", min="-", count=1, **kwargs):
        return [
            (
                b"1-0",
                {
                    b"bid_depth": b"15",
                    b"ask_depth": b"7",
                    b"spread": b"1.00",
                    b"mid_price": b"100.50",
                },
            )
        ]

    monkeypatch.setattr(redis_stream_client, "xrevrange", bytes_xrevrange)

    depth = await analytics.get_market_depth(stock_id)
    assert depth == {
        "bid_depth": Decimal(15),
        "ask_depth": Decimal(7),
        "spread": Decimal("1.00"),
        "mid_price": Decimal("100.50"),
    }


@pytest.mark.asyncio
async def test_legacy_trade_survives_new_trade_and_1500_depth_updates():
    """Preserve a pre-deploy legacy trade after a new trade and 1,500 depth writes."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]
    bids = [create_price_level(Decimal("100.00"), Decimal(10))]
    asks = [create_price_level(Decimal("101.00"), Decimal(10))]

    legacy_at = datetime.now(UTC) - timedelta(seconds=20)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=f"{legacy_ms}-0",
    )

    # First post-deploy trade (30 @ 104) must migrate legacy 10 @ 100 first.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=bids,
        ask_levels=asks,
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[{"price": Decimal("104.00"), "quantity": Decimal(30)}],
        sequence_number=1,
    )

    # Before eviction (legacy entry still in market_data), no double-counting.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        103
    )

    # Evict the legacy entry from market_data with 1,500 depth-only updates.
    for seq in range(2, 1502):
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            bid_levels=bids,
            ask_levels=asks,
            last_trade_price=Decimal("104.00"),
            last_trade_quantity=Decimal(30),
            trades=[],
            sequence_number=seq,
        )

    depth_entries = await fake_redis.xrange(f"market_data:{stock_id}", min="-", max="+")
    assert len(depth_entries) == 1000
    assert all(eid != f"{legacy_ms}-0" for eid, _ in depth_entries)

    # VWAP must remain (100 * 10 + 104 * 30) / 40 = 103.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        103
    )


@pytest.mark.asyncio
async def test_legacy_trade_survives_1500_depth_only_updates_with_zero_new_trades():
    """Migrate legacy trades even when only depth-only updates follow deploy."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]
    bids = [create_price_level(Decimal("100.00"), Decimal(10))]
    asks = [create_price_level(Decimal("101.00"), Decimal(10))]

    legacy_at = datetime.now(UTC) - timedelta(seconds=15)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=f"{legacy_ms}-0",
    )

    for seq in range(1, 1501):
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            bid_levels=bids,
            ask_levels=asks,
            last_trade_price=Decimal("100.00"),
            last_trade_quantity=Decimal(10),
            trades=[],
            sequence_number=seq,
        )

    depth_entries = await fake_redis.xrange(f"market_data:{stock_id}", min="-", max="+")
    assert len(depth_entries) == 1000
    assert all(eid != f"{legacy_ms}-0" for eid, _ in depth_entries)

    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        100
    )


@pytest.mark.asyncio
async def test_legacy_trade_migration_is_idempotent_across_restart():
    """Do not duplicate trades or fail monotonic ID checks after restart."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics_before_restart = MarketDataAnalytics(
        fake_redis  # pyrefly: ignore[bad-argument-type]
    )

    legacy_at = datetime.now(UTC) - timedelta(seconds=15)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=f"{legacy_ms}-0",
    )

    await analytics_before_restart.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[{"price": Decimal("104.00"), "quantity": Decimal(30)}],
        sequence_number=1,
    )

    # Fresh instance simulates a process restart while the legacy entry is
    # still retained in market_data:{stock_id}.
    analytics_after_restart = MarketDataAnalytics(
        fake_redis  # pyrefly: ignore[bad-argument-type]
    )
    await analytics_after_restart.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[],
        sequence_number=2,
    )

    trade_entries = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    assert len(trade_entries) == 2
    assert await analytics_after_restart.get_vwap(
        stock_id, window=timedelta(minutes=1)
    ) == Decimal(103)


@pytest.mark.asyncio
async def test_migrated_legacy_trade_expires_by_original_timestamp_when_newer_exists():
    """Honour original legacy trade timestamp when migrated after a newer trade."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]

    now = datetime.now(UTC)
    legacy_at = now - timedelta(seconds=65)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    newer_at = now - timedelta(seconds=10)
    newer_ms = int(newer_at.timestamp() * 1000)

    # Unmirrored 65-second-old legacy trade (10 @ 100) in market_data.
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=f"{legacy_ms}-0",
    )

    # Newer trade (30 @ 104) already present in market_data_trades with a
    # higher stream ID so migration must fall back to id='*' + event_time_ms.
    await fake_redis.xadd(
        f"market_data_trades:{stock_id}",
        {
            "timestamp": newer_at.isoformat(),
            "trade_notional": "3120.00",
            "trade_volume": "30",
            "last_trade_price": "104.00",
            "last_trade_quantity": "30",
            "sequence_number": "1",
        },
        id=f"{newer_ms}-0",
    )

    # Trigger migration via a depth-only update.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[],
        sequence_number=2,
    )

    trade_entries = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    assert len(trade_entries) == 2
    migrated_fields = trade_entries[1][1]
    assert migrated_fields["legacy_source_id"] == f"{legacy_ms}-0"
    assert migrated_fields["event_time_ms"] == str(legacy_ms)

    # 1-minute window excludes the 65s-old migrated legacy trade -> 104.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        104
    )
    # 2-minute window includes both without double-counting -> 103.
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=2)) == Decimal(
        103
    )

    # Restarting again while legacy entry is still present remains idempotent.
    restarted = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]
    await restarted.record_state_from_order_book(
        stock_id=stock_id,
        bid_levels=[],
        ask_levels=[],
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[],
        sequence_number=3,
    )
    trade_entries_after = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    assert len(trade_entries_after) == 2


@pytest.mark.asyncio
async def test_record_state_from_order_book_with_precomputed_depths(
    redis_stream_client,
):
    """Record identical depth/spread/mid_price using O(1) precomputed stats."""
    stock_id = uuid4()
    analytics = MarketDataAnalytics(redis_stream_client)

    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        last_trade_price=Decimal("100.50"),
        last_trade_quantity=Decimal(5),
        trades=[{"price": Decimal("100.50"), "quantity": Decimal(5)}],
        sequence_number=1,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal("25.5"),
        ask_depth=Decimal("14.5"),
    )

    depth = await analytics.get_market_depth(stock_id)
    assert depth == {
        "bid_depth": Decimal("25.5"),
        "ask_depth": Decimal("14.5"),
        "spread": Decimal("1.00"),
        "mid_price": Decimal("100.50"),
    }
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=5)) == Decimal(
        "100.50"
    )

    # Empty book side with precomputed zero depth records empty spread/mid_price.
    await analytics.record_state_from_order_book(
        stock_id=stock_id,
        last_trade_price=None,
        last_trade_quantity=None,
        trades=[],
        sequence_number=2,
        best_bid=None,
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(0),
        ask_depth=Decimal("14.5"),
    )
    depth_after = await analytics.get_market_depth(stock_id)
    assert depth_after == {
        "bid_depth": Decimal(0),
        "ask_depth": Decimal("14.5"),
        "spread": None,
        "mid_price": None,
    }


@pytest.mark.asyncio
async def test_fenced_record_state_rejects_stale_token_and_preserves_depth(
    redis_stream_client,
):
    """Reject stale fencing tokens and prevent depth or sequence regression."""
    stock_id = uuid4()
    fence_key = f"matcher:fence:{stock_id}"
    analytics = MarketDataAnalytics(redis_stream_client)

    # Consumer 1 writes seq 1 (bid_depth=10) under fence token 1.
    applied_1 = await analytics.record_state_from_order_book(
        stock_id=stock_id,
        trades=[],
        sequence_number=1,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(5),
        fence_key=fence_key,
        fence_token=1,
    )
    assert applied_1 is True

    # Consumer 2 advances fence to 2 and writes seq 2 (bid_depth=20).
    applied_2 = await analytics.record_state_from_order_book(
        stock_id=stock_id,
        trades=[],
        sequence_number=2,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(20),
        ask_depth=Decimal(5),
        fence_key=fence_key,
        fence_token=2,
    )
    assert applied_2 is True

    # Delayed Consumer 1 (token 1) cannot regress depth back to 10 or append seq 1.
    stale_applied = await analytics.record_state_from_order_book(
        stock_id=stock_id,
        trades=[{"price": Decimal("100.00"), "quantity": Decimal(1)}],
        sequence_number=1,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(5),
        fence_key=fence_key,
        fence_token=1,
    )
    assert stale_applied is False

    depth = await analytics.get_market_depth(stock_id)
    assert depth["bid_depth"] == Decimal(20)
    entries = await redis_stream_client.xrange(
        f"market_data:{stock_id}", min="-", max="+"
    )
    assert [fields["sequence_number"] for _, fields in entries] == ["1", "2"]
    assert (
        await redis_stream_client.xrange(
            f"market_data_trades:{stock_id}", min="-", max="+"
        )
        == []
    )

    with pytest.raises(ValueError, match="fence_token is required"):
        await analytics.record_state_from_order_book(
            stock_id=stock_id, fence_key=fence_key
        )
    with pytest.raises(ValueError, match="fence_token must be positive"):
        await analytics.record_state_from_order_book(
            stock_id=stock_id, fence_key=fence_key, fence_token=0
        )


@pytest.mark.asyncio
async def test_fenced_record_state_dispatches_lua_on_real_redis_subclass():
    """Dispatch analytics stream writes through Lua eval on real Redis clients."""

    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            self.eval_calls: list[tuple[Any, ...]] = []
            self.return_values: list[int] = [1, 0]

        async def get(self, name: Any) -> Any:
            del name
            return b"1"

        async def xrange(
            self,
            name: Any,
            min: Any = "-",
            max: Any = "+",
            count: int | None = None,
        ) -> Any:
            del name, min, max, count
            return []

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            self.eval_calls.append((script, numkeys, keys_and_args))
            return self.return_values.pop(0)

    fake_redis = _FakeRealRedis()
    analytics = MarketDataAnalytics(fake_redis)
    stock_id = uuid4()
    fence_key = f"matcher:fence:{stock_id}"

    assert (
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            trades=[{"price": Decimal("100.00"), "quantity": Decimal(5)}],
            sequence_number=1,
            best_bid=Decimal("100.00"),
            best_ask=Decimal("101.00"),
            bid_depth=Decimal(10),
            ask_depth=Decimal(5),
            fence_key=fence_key,
            fence_token=2,
        )
        is True
    )
    assert (
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            trades=[],
            sequence_number=2,
            best_bid=Decimal("100.00"),
            best_ask=Decimal("101.00"),
            bid_depth=Decimal(10),
            ask_depth=Decimal(5),
            fence_key=fence_key,
            fence_token=1,
        )
        is False
    )

    assert len(fake_redis.eval_calls) == 2
    assert fake_redis.eval_calls[0][0] == _RECORD_STATE_ANALYTICS_LUA
    assert fake_redis.eval_calls[0][1] == 3
    assert fake_redis.eval_calls[0][2][2] == fence_key
    assert fake_redis.eval_calls[0][2][3] == 2
    assert fake_redis.eval_calls[1][2][3] == 1


@pytest.mark.skipif(shutil.which("luajit") is None, reason="luajit not installed")
def test_analytics_lua_fencing_and_sequence_guards_with_luajit():
    """Verify _RECORD_STATE_ANALYTICS_LUA atomically fences stale/regressing writes."""
    harness = r"""
local record_fn = assert(loadstring(arg[1]))

local function make_redis(state)
    local calls = {}
    local r = {}
    local next_id = 0
    function r.call(cmd, ...)
        local a = {...}
        calls[#calls + 1] = {cmd, unpack(a)}
        if cmd == 'GET' then
            return state.kv[a[1]]
        elseif cmd == 'SET' then
            state.kv[a[1]] = a[2]
            return 'OK'
        elseif cmd == 'XREVRANGE' then
            local s = state.streams[a[1]] or {}
            if #s == 0 then return {} end
            return {s[#s]}
        elseif cmd == 'XADD' then
            local key = a[1]
            state.streams[key] = state.streams[key] or {}
            -- Find '*' separator before field/value pairs.
            local star_idx = nil
            for i = 2, #a do
                if a[i] == '*' then
                    star_idx = i
                    break
                end
            end
            assert(star_idx ~= nil, 'XADD missing * id')
            local fields = {}
            for i = star_idx + 1, #a do
                fields[#fields + 1] = a[i]
            end
            next_id = next_id + 1
            local entry_id = tostring(1000 + next_id) .. '-0'
            state.streams[key][#state.streams[key] + 1] = {entry_id, fields}
            return entry_id
        end
        error('unexpected cmd: ' .. tostring(cmd))
    end
    return r, calls
end

local function has_write(calls)
    for _, c in ipairs(calls) do
        if c[1] == 'SET' or c[1] == 'XADD' then
            return true
        end
    end
    return false
end

local function get_field(entry, name)
    local fields = entry[2]
    for i = 1, #fields, 2 do
        if fields[i] == name then
            return fields[i + 1]
        end
    end
    return nil
end

local state = {kv = {}, streams = {}}

-- 1. Owner 1 writes seq 1 (bid_depth=10) with fence_token=1.
redis, calls = make_redis(state)
KEYS = {'market_data:s1', 'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '1', '1', '1', '1000', '0', '', '2', '0',
    'bid_depth', '10', 'sequence_number', '1',
}
assert(record_fn() == 1)
assert(state.kv['matcher:fence:s1'] == '1')
assert(#state.streams['market_data:s1'] == 1)

-- 2. Owner 2 advances fence to 2 and writes seq 2 (bid_depth=20) with trade.
redis, calls = make_redis(state)
KEYS = {'market_data:s1', 'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1', '2', '1000', '1', '0-0', '2', '2',
    'bid_depth', '20', 'sequence_number', '2',
    'trade_volume', '5', 'sequence_number', '2',
}
assert(record_fn() == 1)
assert(state.kv['matcher:fence:s1'] == '2')
assert(#state.streams['market_data:s1'] == 2)
assert(#state.streams['market_data_trades:s1'] == 1)

-- 3. Stale Owner 1 (token 1 < 2) attempting seq 1 (bid_depth=10) is rejected with 0 writes.
redis, calls = make_redis(state)
KEYS = {'market_data:s1', 'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '1', '1', '1', '1000', '1', '0-0', '2', '2',
    'bid_depth', '10', 'sequence_number', '1',
    'trade_volume', '1', 'sequence_number', '1',
}
assert(record_fn() == 0, 'stale token must return 0')
assert(not has_write(calls), 'stale token must issue zero writes')
assert(#state.streams['market_data:s1'] == 2)
assert(#state.streams['market_data_trades:s1'] == 1)
local latest = state.streams['market_data:s1'][#state.streams['market_data:s1']]
assert(get_field(latest, 'bid_depth') == '20')
assert(get_field(latest, 'sequence_number') == '2')

-- 4. Valid token (2) with regressing/duplicate seq 1 skips XADD and returns 1.
redis, calls = make_redis(state)
KEYS = {'market_data:s1', 'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1', '1', '1000', '0', '', '2', '0',
    'bid_depth', '10', 'sequence_number', '1',
}
assert(record_fn() == 1)
assert(not has_write(calls), 'regressing sequence must not XADD')
assert(#state.streams['market_data:s1'] == 2)

-- 5. Valid token (3 > 2) advances fence even when sequence is already present, without XADD.
redis, calls = make_redis(state)
KEYS = {'market_data:s1', 'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '3', '1', '2', '1000', '0', '', '2', '0',
    'bid_depth', '20', 'sequence_number', '2',
}
assert(record_fn() == 1)
assert(state.kv['matcher:fence:s1'] == '3')
assert(#state.streams['market_data:s1'] == 2)
"""
    proc = subprocess.run(
        ["luajit", "-", _RECORD_STATE_ANALYTICS_LUA],
        input=harness,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"luajit failed: {proc.stderr or proc.stdout}"


@pytest.mark.skipif(shutil.which("luajit") is None, reason="luajit not installed")
def test_migrate_legacy_trade_lua_fencing_and_idempotency_with_luajit():
    """Verify _MIGRATE_LEGACY_TRADE_LUA atomically fences and deduplicates."""
    harness = r"""
local migrate_fn = assert(loadstring(arg[1]))

local function parse_id(raw)
    local ms, seq = string.match(raw, '^(%d+)-(%d+)$')
    if ms ~= nil then
        return tonumber(ms), tonumber(seq)
    end
    return tonumber(raw) or 0, 0
end

local function id_lt(a, b)
    local ams, aseq = parse_id(a)
    local bms, bseq = parse_id(b)
    return ams < bms or (ams == bms and aseq < bseq)
end

local function id_ge(a, b)
    return not id_lt(a, b)
end

local function make_redis(state)
    local calls = {}
    local r = {}
    local auto_ms = 5000
    function r.call(cmd, ...)
        local a = {...}
        calls[#calls + 1] = {cmd, unpack(a)}
        if cmd == 'GET' then
            return state.kv[a[1]] or false
        elseif cmd == 'SET' then
            state.kv[a[1]] = a[2]
            return 'OK'
        elseif cmd == 'XRANGE' then
            local key, min_id, max_id = a[1], a[2], a[3]
            local out = {}
            for _, entry in ipairs(state.streams[key] or {}) do
                local ok_min = (min_id == '-') or id_ge(entry[1], min_id)
                local ok_max = (max_id == '+') or (not id_lt(max_id, entry[1]))
                if ok_min and ok_max then
                    out[#out + 1] = entry
                end
            end
            return out
        elseif cmd == 'XREVRANGE' then
            local s = state.streams[a[1]] or {}
            if #s == 0 then return {} end
            return {s[#s]}
        elseif cmd == 'XADD' then
            local key = a[1]
            state.streams[key] = state.streams[key] or {}
            local s = state.streams[key]
            local idx = 2
            if a[idx] == 'MINID' then
                idx = idx + 1
                if a[idx] == '~' then idx = idx + 1 end
                idx = idx + 1
            end
            local requested_id = a[idx]
            local entry_id = requested_id
            if requested_id == '*' then
                auto_ms = auto_ms + 1
                if #s > 0 then
                    local lms, lseq = parse_id(s[#s][1])
                    if auto_ms <= lms then
                        entry_id = tostring(lms) .. '-' .. tostring(lseq + 1)
                    else
                        entry_id = tostring(auto_ms) .. '-0'
                    end
                else
                    entry_id = tostring(auto_ms) .. '-0'
                end
            else
                if #s > 0 and not id_lt(s[#s][1], requested_id) then
                    error('non-monotonic XADD id: ' .. requested_id)
                end
            end
            local fields = {}
            for i = idx + 1, #a do
                fields[#fields + 1] = a[i]
            end
            s[#s + 1] = {entry_id, fields}
            return entry_id
        end
        error('unexpected cmd: ' .. tostring(cmd))
    end
    return r, calls
end

local function count_cmd(calls, name)
    local n = 0
    for _, c in ipairs(calls) do
        if c[1] == name then n = n + 1 end
    end
    return n
end

local function get_field(entry, name)
    local fields = entry[2]
    for i = 1, #fields, 2 do
        if fields[i] == name then return fields[i + 1] end
    end
    return nil
end

local state = {kv = {}, streams = {}}

-- 1. Monotonic legacy_id append advances fence from 0 -> 1 and writes explicit ID.
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '1', '1000-0', '2000-0', '2000', '0', '0', '0', '3',
    'trade_notional', '1000.00', 'trade_volume', '10', 'legacy_source_id', '2000-0',
}
assert(migrate_fn() == 1, 'monotonic append must return 1')
assert(state.kv['matcher:fence:s1'] == '1')
assert(count_cmd(calls, 'XADD') == 1)
assert(#state.streams['market_data_trades:s1'] == 1)
assert(state.streams['market_data_trades:s1'][1][1] == '2000-0')
assert(get_field(state.streams['market_data_trades:s1'][1], 'event_time_ms') == nil)

-- 2. Idempotent duplicate legacy_source_id skips XADD and returns 1.
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '1', '1000-0', '2000-0', '2000', '0', '0', '0', '3',
    'trade_notional', '1000.00', 'trade_volume', '10', 'legacy_source_id', '2000-0',
}
assert(migrate_fn() == 1, 'duplicate legacy_source_id must return 1')
assert(count_cmd(calls, 'XADD') == 0, 'duplicate must issue zero XADD')
assert(#state.streams['market_data_trades:s1'] == 1)

-- 3. Newer trade exists (3000-0, seq 5): migrating older legacy trade (1500-0, seq 2)
--    falls back to '*' with event_time_ms='1500' and preserves sequence_number='5'.
state.streams['market_data_trades:s1'][2] = {
    '3000-0',
    {'trade_notional', '3120.00', 'trade_volume', '30', 'sequence_number', '5'},
}
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1000-0', '1500-0', '1500', '0', '1', '2', '3',
    'trade_notional', '500.00', 'trade_volume', '5', 'legacy_source_id', '1500-0',
}
assert(migrate_fn() == 1, 'fallback * append must return 1')
assert(state.kv['matcher:fence:s1'] == '2')
assert(count_cmd(calls, 'XADD') == 1)
assert(#state.streams['market_data_trades:s1'] == 3)
local fallback_entry = state.streams['market_data_trades:s1'][3]
assert(fallback_entry[1] ~= '1500-0', 'fallback must use * id')
assert(get_field(fallback_entry, 'event_time_ms') == '1500')
assert(get_field(fallback_entry, 'legacy_source_id') == '1500-0')
assert(get_field(fallback_entry, 'sequence_number') == '5')

-- 4. Duplicate of fallback-migrated legacy_source_id (1500-0) also skips XADD.
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1000-0', '1500-0', '1500', '0', '1', '2', '3',
    'trade_notional', '500.00', 'trade_volume', '5', 'legacy_source_id', '1500-0',
}
assert(migrate_fn() == 1)
assert(count_cmd(calls, 'XADD') == 0)

-- 5. Stale fence (token 1 < cur 2) is rejected with return 0 and zero writes.
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '1', '1000-0', '1800-0', '1800', '0', '0', '0', '3',
    'trade_notional', '200.00', 'trade_volume', '2', 'legacy_source_id', '1800-0',
}
assert(migrate_fn() == 0, 'stale fence must return 0')
assert(count_cmd(calls, 'XADD') == 0, 'stale fence must issue zero XADD')
assert(count_cmd(calls, 'SET') == 0, 'stale fence must issue zero SET')
assert(state.kv['matcher:fence:s1'] == '2')
assert(#state.streams['market_data_trades:s1'] == 3)

-- 6. Existing non-migrated trade with SAME raw ID (4000-0) and no
--    legacy_source_id must NOT suppress migration of legacy trade 4000-0.
state.streams['market_data_trades:s1'][4] = {
    '4000-0',
    {'trade_notional', '3120.00', 'trade_volume', '30', 'sequence_number', '6'},
}
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1000-0', '4000-0', '4000', '0', '0', '0', '3',
    'trade_notional', '1000.00', 'trade_volume', '10', 'legacy_source_id', '4000-0',
}
assert(migrate_fn() == 1, 'same-id non-migrated trade must still migrate')
assert(count_cmd(calls, 'XADD') == 1, 'must XADD migrated trade via *')
assert(#state.streams['market_data_trades:s1'] == 5)
local same_ms_entry = state.streams['market_data_trades:s1'][5]
assert(same_ms_entry[1] ~= '4000-0', 'same-id fallback must use * id')
assert(get_field(same_ms_entry, 'legacy_source_id') == '4000-0')
assert(get_field(same_ms_entry, 'event_time_ms') == '4000')
assert(get_field(same_ms_entry, 'sequence_number') == '6')

-- 7. Subsequent migration of 4000-0 skips XADD because legacy_source_id matches.
redis, calls = make_redis(state)
KEYS = {'market_data_trades:s1', 'matcher:fence:s1'}
ARGV = {
    '2', '1000-0', '4000-0', '4000', '0', '0', '0', '3',
    'trade_notional', '1000.00', 'trade_volume', '10', 'legacy_source_id', '4000-0',
}
assert(migrate_fn() == 1)
assert(count_cmd(calls, 'XADD') == 0, 'legacy_source_id match must skip XADD')
assert(#state.streams['market_data_trades:s1'] == 5)
"""
    proc = subprocess.run(
        ["luajit", "-", _MIGRATE_LEGACY_TRADE_LUA],
        input=harness,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"luajit failed: {proc.stderr or proc.stdout}"


@pytest.mark.asyncio
async def test_legacy_migration_dispatches_lua_and_aborts_on_stale_fence():
    """Dispatch legacy trade migration through Lua on Redis subclasses."""
    stock_id = uuid4()
    fence_key = f"matcher:fence:{stock_id}"
    legacy_at = datetime.now(UTC) - timedelta(seconds=15)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    legacy_id = f"{legacy_ms}-0"

    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            self.eval_calls: list[tuple[Any, ...]] = []
            self.fence_value = b"1"
            self.eval_return = 0

        async def get(self, name: Any) -> Any:
            del name
            return self.fence_value

        async def xrange(
            self,
            name: Any,
            min: Any = "-",
            max: Any = "+",
            count: int | None = None,
        ) -> Any:
            del min, max, count
            if name == f"market_data:{stock_id}":
                return [
                    (
                        legacy_id,
                        {
                            "timestamp": legacy_at.isoformat(),
                            "last_trade_price": "100.00",
                            "last_trade_quantity": "10",
                        },
                    )
                ]
            return []

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            self.eval_calls.append((script, numkeys, keys_and_args))
            return self.eval_return

    fake_redis = _FakeRealRedis()
    analytics = MarketDataAnalytics(fake_redis)

    applied = await analytics.record_state_from_order_book(
        stock_id=stock_id,
        trades=[],
        sequence_number=1,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(5),
        fence_key=fence_key,
        fence_token=1,
    )

    assert applied is False
    assert stock_id not in analytics._migrated_legacy_stocks
    assert len(fake_redis.eval_calls) == 1
    assert fake_redis.eval_calls[0][0] == _MIGRATE_LEGACY_TRADE_LUA
    assert fake_redis.eval_calls[0][1] == 2
    assert fake_redis.eval_calls[0][2][0] == f"market_data_trades:{stock_id}"
    assert fake_redis.eval_calls[0][2][1] == fence_key
    assert fake_redis.eval_calls[0][2][2] == 1


@pytest.mark.asyncio
async def test_suspended_legacy_migration_across_fence_advance_preserves_vwap(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reject gen-1 legacy migration resumed after gen-2 advances fence and writes."""
    stock_id = uuid4()
    fence_key = f"matcher:fence:{stock_id}"
    fake_redis = _RangeAwareStreamRedis()
    analytics_gen1 = MarketDataAnalytics(
        fake_redis  # pyrefly: ignore[bad-argument-type]
    )
    analytics_gen2 = MarketDataAnalytics(
        fake_redis  # pyrefly: ignore[bad-argument-type]
    )

    legacy_at = datetime.now(UTC) - timedelta(seconds=20)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    legacy_id = f"{legacy_ms}-0"
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=legacy_id,
    )

    gen1_suspended = asyncio.Event()
    resume_gen1 = asyncio.Event()
    original_xrevrange = fake_redis.xrevrange
    suspended_once = False

    async def suspending_xrevrange(
        key: str,
        max: str = "+",
        min: str = "-",
        count: int = 1,
        **kwargs: Any,
    ) -> list[tuple[str, dict]]:
        nonlocal suspended_once
        if not suspended_once and key == f"market_data_trades:{stock_id}":
            suspended_once = True
            gen1_suspended.set()
            await resume_gen1.wait()
        return await original_xrevrange(key, max=max, min=min, count=count, **kwargs)

    monkeypatch.setattr(fake_redis, "xrevrange", suspending_xrevrange)

    # Gen 1 starts migrating 10@100 with fence token 1 and suspends right
    # before the migration XADD.
    gen1_task = asyncio.create_task(
        analytics_gen1.record_state_from_order_book(
            stock_id=stock_id,
            trades=[],
            sequence_number=1,
            best_bid=Decimal("100.00"),
            best_ask=Decimal("101.00"),
            bid_depth=Decimal(10),
            ask_depth=Decimal(10),
            fence_key=fence_key,
            fence_token=1,
        )
    )
    await asyncio.wait_for(gen1_suspended.wait(), timeout=2.0)

    # Gen 2 takes over with fence token 2, migrates 10@100, and records 30@104.
    gen2_applied = await analytics_gen2.record_state_from_order_book(
        stock_id=stock_id,
        trades=[{"price": Decimal("104.00"), "quantity": Decimal(30)}],
        sequence_number=1,
        best_bid=Decimal("104.00"),
        best_ask=Decimal("105.00"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(10),
        fence_key=fence_key,
        fence_token=2,
    )
    assert gen2_applied is True
    assert await analytics_gen2.get_vwap(stock_id, window=timedelta(minutes=1)) == (
        Decimal(103)
    )

    # Resume gen 1: it must be fenced out without appending a duplicate legacy
    # trade or caching stock_id in _migrated_legacy_stocks.
    resume_gen1.set()
    gen1_applied = await asyncio.wait_for(gen1_task, timeout=2.0)
    assert gen1_applied is False
    assert stock_id not in analytics_gen1._migrated_legacy_stocks

    trade_entries = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    legacy_copies = [
        entry
        for entry in trade_entries
        if entry[1].get("legacy_source_id") == legacy_id
    ]
    assert len(legacy_copies) == 1
    assert await analytics_gen2.get_vwap(stock_id, window=timedelta(minutes=1)) == (
        Decimal(103)
    )

    # Defense-in-depth: even if duplicate legacy_source_id entries already
    # existed in trade_entries, get_vwap() deduplicates them.
    await fake_redis.xadd(
        f"market_data_trades:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "trade_notional": "1000.00",
            "trade_volume": "10",
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
            "legacy_source_id": legacy_id,
            "event_time_ms": str(legacy_ms),
        },
        id="*",
    )
    assert await analytics_gen2.get_vwap(stock_id, window=timedelta(minutes=1)) == (
        Decimal(103)
    )


@pytest.mark.asyncio
async def test_pre_migration_stale_fence_aborts_without_xadd_or_caching():
    """Abort legacy migration before any XADD when fence is already newer."""
    stock_id = uuid4()
    fence_key = f"matcher:fence:{stock_id}"
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]

    legacy_at = datetime.now(UTC) - timedelta(seconds=15)
    legacy_ms = int(legacy_at.timestamp() * 1000)
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": legacy_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=f"{legacy_ms}-0",
    )
    await fake_redis.set(fence_key, 2)

    applied = await analytics.record_state_from_order_book(
        stock_id=stock_id,
        trades=[],
        sequence_number=1,
        best_bid=Decimal("100.00"),
        best_ask=Decimal("101.00"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(5),
        fence_key=fence_key,
        fence_token=1,
    )

    assert applied is False
    assert stock_id not in analytics._migrated_legacy_stocks
    assert (
        await fake_redis.xrange(f"market_data_trades:{stock_id}", min="-", max="+")
        == []
    )
    assert (
        len(await fake_redis.xrange(f"market_data:{stock_id}", min="-", max="+")) == 1
    )


@pytest.mark.asyncio
async def test_same_ms_legacy_and_new_trade_survive_migration_and_1500_depth_updates():
    """Migrate same-ms legacy trade despite a shared raw <ms>-0 trade ID."""
    stock_id = uuid4()
    fake_redis = _RangeAwareStreamRedis()
    analytics = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]

    trade_at = datetime.now(UTC) - timedelta(seconds=5)
    same_ms = int(trade_at.timestamp() * 1000)
    shared_id = f"{same_ms}-0"

    # Legacy trade (10 @ 100) in market_data:{stock_id}.
    await fake_redis.xadd(
        f"market_data:{stock_id}",
        {
            "timestamp": trade_at.isoformat(),
            "last_trade_price": "100.00",
            "last_trade_quantity": "10",
        },
        id=shared_id,
    )

    # Independent new trade (30 @ 104) in market_data_trades:{stock_id}
    # sharing the exact same raw <ms>-0 stream ID without legacy_source_id.
    await fake_redis.xadd(
        f"market_data_trades:{stock_id}",
        {
            "timestamp": trade_at.isoformat(),
            "trade_notional": "3120.00",
            "trade_volume": "30",
            "last_trade_price": "104.00",
            "last_trade_quantity": "30",
            "sequence_number": "1",
        },
        id=shared_id,
    )

    # 1,500 depth-only updates trigger migration and evict the legacy entry
    # from the 1,000-entry market_data:{stock_id} window.
    for seq in range(2, 1502):
        await analytics.record_state_from_order_book(
            stock_id=stock_id,
            last_trade_price=Decimal("104.00"),
            last_trade_quantity=Decimal(30),
            trades=[],
            sequence_number=seq,
            best_bid=Decimal("103.50"),
            best_ask=Decimal("104.50"),
            bid_depth=Decimal(10),
            ask_depth=Decimal(10),
        )

    depth_entries = await fake_redis.xrange(f"market_data:{stock_id}", min="-", max="+")
    assert all(entry_id != shared_id for entry_id, _ in depth_entries)

    trade_entries = await fake_redis.xrange(
        f"market_data_trades:{stock_id}", min="-", max="+"
    )
    assert len(trade_entries) == 2
    assert trade_entries[0][0] == shared_id
    migrated_id, migrated_fields = trade_entries[1]
    assert migrated_id != shared_id
    assert migrated_fields["legacy_source_id"] == shared_id
    assert migrated_fields["event_time_ms"] == str(same_ms)

    # Combined VWAP: (100 * 10 + 104 * 30) / 40 = 103 (not 104).
    assert await analytics.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        103
    )

    # Fresh analytics instance after restart stays idempotent on source ID.
    restarted = MarketDataAnalytics(fake_redis)  # pyrefly: ignore[bad-argument-type]
    await restarted.record_state_from_order_book(
        stock_id=stock_id,
        last_trade_price=Decimal("104.00"),
        last_trade_quantity=Decimal(30),
        trades=[],
        sequence_number=1502,
        best_bid=Decimal("103.50"),
        best_ask=Decimal("104.50"),
        bid_depth=Decimal(10),
        ask_depth=Decimal(10),
    )
    assert (
        len(await fake_redis.xrange(f"market_data_trades:{stock_id}", min="-", max="+"))
        == 2
    )
    assert await restarted.get_vwap(stock_id, window=timedelta(minutes=1)) == Decimal(
        103
    )
