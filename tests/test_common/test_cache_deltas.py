from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import orjson
import pytest
from redis.asyncio import Redis

from order_book_simulator.common.cache import OrderBookCache, order_book_cache
from order_book_simulator.common.models import (
    Delta,
    DeltaType,
    OrderSide,
)


def _make_delta(
    seq: int,
    delta_type: DeltaType = DeltaType.LEVEL_UPDATE,
    side: OrderSide = OrderSide.BUY,
    price: Decimal = Decimal(100),
    quantity: Decimal = Decimal(50),
) -> Delta:
    """Creates a Delta with the given sequence number."""
    return Delta(
        sequence_number=seq,
        timestamp=1000.0 + seq,
        delta_type=delta_type,
        ticker="TEST",
        side=side,
        price=price,
        quantity=quantity,
        order_count=1,
    )


@pytest.mark.asyncio
async def test_store_and_retrieve_deltas():
    """Tests that stored deltas can be retrieved via get_deltas_since."""
    stock_id = uuid4()
    deltas = [_make_delta(1), _make_delta(2), _make_delta(3)]
    await order_book_cache.store_deltas(stock_id, deltas)

    result = await order_book_cache.get_deltas_since(stock_id, 0)
    assert result is not None
    assert len(result) == 3
    assert result[0]["sequence_number"] == 1
    assert result[2]["sequence_number"] == 3


@pytest.mark.asyncio
async def test_store_deltas_empty_list_is_noop():
    """Tests that storing an empty delta list does nothing."""
    stock_id = uuid4()
    await order_book_cache.store_deltas(stock_id, [])

    result = await order_book_cache.get_deltas_since(stock_id, 0)
    # No deltas stored, so should return empty list.
    assert result == []


@pytest.mark.asyncio
async def test_store_deltas_updates_sequence_number():
    """Tests that the current sequence number is updated after storing."""
    stock_id = uuid4()
    deltas = [_make_delta(5), _make_delta(6)]
    await order_book_cache.store_deltas(stock_id, deltas)

    seq = await order_book_cache.get_current_delta_sequence_number(stock_id)
    assert seq == 6


@pytest.mark.asyncio
async def test_get_deltas_since_filters_by_sequence():
    """Tests that only deltas newer than the given sequence are returned."""
    stock_id = uuid4()
    deltas = [_make_delta(1), _make_delta(2), _make_delta(3)]
    await order_book_cache.store_deltas(stock_id, deltas)

    result = await order_book_cache.get_deltas_since(stock_id, 2)
    assert result is not None
    assert len(result) == 1
    assert result[0]["sequence_number"] == 3


@pytest.mark.asyncio
async def test_get_deltas_since_returns_empty_when_up_to_date():
    """Tests that an empty list is returned when the client is current."""
    stock_id = uuid4()
    deltas = [_make_delta(1), _make_delta(2)]
    await order_book_cache.store_deltas(stock_id, deltas)

    result = await order_book_cache.get_deltas_since(stock_id, 2)
    assert result == []


@pytest.mark.asyncio
async def test_get_deltas_since_returns_none_when_evicted():
    """
    Tests that None is returned when the requested sequence has been
    evicted.
    """
    stock_id = uuid4()
    # Oldest delta starts at seq 10 - requesting seq 5 is too old.
    deltas = [_make_delta(10), _make_delta(11)]
    await order_book_cache.store_deltas(stock_id, deltas)

    result = await order_book_cache.get_deltas_since(stock_id, 5)
    assert result is None


@pytest.mark.asyncio
async def test_get_deltas_since_no_deltas_stored():
    """Tests that an empty list is returned when no deltas exist."""
    stock_id = uuid4()
    result = await order_book_cache.get_deltas_since(stock_id, 0)
    assert result == []


@pytest.mark.asyncio
async def test_get_current_delta_sequence_number_no_deltas():
    """Tests that 0 is returned when no deltas have been stored."""
    stock_id = uuid4()
    seq = await order_book_cache.get_current_delta_sequence_number(stock_id)
    assert seq == 0


@pytest.mark.asyncio
async def test_store_deltas_preserves_trade_fields():
    """Tests that trade delta fields are correctly serialised and retrieved."""
    stock_id = uuid4()
    trade_id = uuid4()
    delta = Delta(
        sequence_number=1,
        timestamp=1000.0,
        delta_type=DeltaType.TRADE,
        ticker="TEST",
        side=None,
        price=Decimal("150.50"),
        quantity=Decimal(25),
        trade_id=trade_id,
    )
    await order_book_cache.store_deltas(stock_id, [delta])

    result = await order_book_cache.get_deltas_since(stock_id, 0)
    assert result is not None
    assert len(result) == 1
    assert result[0]["delta_type"] == "TRADE"
    assert result[0]["trade_id"] == str(trade_id)
    assert result[0]["side"] is None
    assert result[0]["price"] == "150.50"


@pytest.mark.asyncio
async def test_get_deltas_since_with_sequence_falls_back_on_empty_reset_or_tail_gap():
    """Return None to trigger snapshot fallback when delta continuity is broken."""
    stock_id = uuid4()

    # Empty deltas list with current_seq == 0 and client at 0 is up to date.
    deltas, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 0)
    assert deltas == []
    assert seq == 0

    # Empty deltas list while sequence watermark advanced must force snapshot.
    await order_book_cache.redis.set(order_book_cache._get_delta_seq_key(stock_id), 5)
    deltas, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 2)
    assert deltas is None
    assert seq == 5

    # Client ahead of Redis after a Redis reset must force snapshot.
    await order_book_cache.store_deltas(stock_id, [_make_delta(6), _make_delta(7)])
    deltas, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 99)
    assert deltas is None
    assert seq == 7

    # Tail mismatch (seq watermark ahead of latest stored delta) forces snapshot.
    await order_book_cache.redis.set(order_book_cache._get_delta_seq_key(stock_id), 10)
    deltas, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 6)
    assert deltas is None
    assert seq == 10

    # Reverse mismatch (deltas ahead of seq watermark) also forces snapshot.
    await order_book_cache.redis.set(order_book_cache._get_delta_seq_key(stock_id), 0)
    deltas, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 0)
    assert deltas is None
    assert seq == 0


def _install_pipeline_spy(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[str]]:
    """Record Redis MULTI/EXEC transaction command lists executed on the cache."""
    transactions: list[list[str]] = []
    redis_client: Any = order_book_cache.redis
    original_pipeline = redis_client.pipeline

    def spy_pipeline(transaction: bool = True) -> Any:
        assert transaction is True
        pipe: Any = original_pipeline(transaction=transaction)
        original_execute = pipe.execute

        async def spy_execute() -> list[Any]:
            transactions.append([op_name for op_name, _ in pipe._ops])
            return await original_execute()

        pipe.execute = spy_execute
        return pipe

    monkeypatch.setattr(redis_client, "pipeline", spy_pipeline)
    return transactions


@pytest.mark.asyncio
async def test_store_order_book_and_deltas_writes_atomically(
    monkeypatch: pytest.MonkeyPatch,
):
    """Persist snapshot, deltas, and sequence watermark in one transaction."""
    stock_id: UUID = uuid4()
    snapshot = {
        "bids": [{"price": "100", "quantity": "50", "order_count": 1}],
        "asks": [],
    }
    deltas = [_make_delta(1), _make_delta(2)]
    transactions = _install_pipeline_spy(monkeypatch)

    await order_book_cache.store_order_book_and_deltas(stock_id, snapshot, deltas)

    # Snapshot, delta append, trim, and sequence update must share one MULTI/EXEC.
    assert transactions == [["set", "rpush", "ltrim", "set"]]

    stored_book, stored_seq = await order_book_cache.get_order_book_with_sequence(
        stock_id
    )
    assert stored_book == snapshot
    assert stored_seq == 2

    # Replaying already-stored deltas must not duplicate entries in Redis.
    await order_book_cache.store_order_book_and_deltas(stock_id, snapshot, deltas)
    stored_deltas = await order_book_cache.get_deltas_since(stock_id, 0)
    assert stored_deltas is not None
    assert [d["sequence_number"] for d in stored_deltas] == [1, 2]


@pytest.mark.asyncio
async def test_replace_order_book_and_deltas_writes_atomically(
    monkeypatch: pytest.MonkeyPatch,
):
    """Replace snapshot, deltas, and sequence watermark in one transaction."""
    stock_id: UUID = uuid4()
    await order_book_cache.store_order_book_and_deltas(
        stock_id,
        {"bids": [{"price": "99", "quantity": "10", "order_count": 1}], "asks": []},
        [_make_delta(1)],
    )

    rebuilt_snapshot = {
        "bids": [{"price": "100", "quantity": "50", "order_count": 1}],
        "asks": [],
    }
    rebuilt_deltas = [_make_delta(1), _make_delta(2), _make_delta(3)]
    transactions = _install_pipeline_spy(monkeypatch)

    await order_book_cache.replace_order_book_and_deltas(
        stock_id, rebuilt_snapshot, rebuilt_deltas, current_sequence=3
    )

    assert transactions == [["set", "delete", "rpush", "set"]]

    stored_book, stored_seq = await order_book_cache.get_order_book_with_sequence(
        stock_id
    )
    assert stored_book == rebuilt_snapshot
    assert stored_seq == 3
    stored_deltas = await order_book_cache.get_deltas_since(stock_id, 0)
    assert stored_deltas is not None
    assert [d["sequence_number"] for d in stored_deltas] == [1, 2, 3]


@pytest.mark.asyncio
async def test_store_order_book_and_deltas_merges_and_deduplicates_trades(
    monkeypatch: pytest.MonkeyPatch,
):
    """Write trades atomically with snapshot/deltas and skip on replay in O(1)."""
    stock_id = uuid4()
    trade_id = uuid4()
    snapshot = {"bids": [], "asks": []}
    deltas = [
        Delta(
            sequence_number=1,
            timestamp=1001.0,
            delta_type=DeltaType.TRADE,
            ticker="TEST",
            side=None,
            price=Decimal("100.00"),
            quantity=Decimal(5),
            trade_id=trade_id,
        ),
        _make_delta(2),
    ]
    trades = [
        {
            "id": str(trade_id),
            "price": "100.00",
            "quantity": "5",
            "buyer_order_id": str(uuid4()),
            "seller_order_id": str(uuid4()),
            "stock_id": str(stock_id),
            "timestamp": "2026-07-26T12:00:00+00:00",
        }
    ]
    transactions = _install_pipeline_spy(monkeypatch)

    async def fail_on_full_scan(key: str, start: int, end: int) -> list[Any]:
        if key == f"trades:{stock_id}" and start == 0 and end == -1:
            raise AssertionError("trades list must not be full-scanned")
        return []

    monkeypatch.setattr(order_book_cache.redis, "lrange", fail_on_full_scan)

    await order_book_cache.store_order_book_and_deltas(
        stock_id, snapshot, deltas, trades=trades
    )
    assert transactions == [["set", "rpush", "ltrim", "rpush", "ltrim", "set"]]

    # Replay of the same operation must skip both deltas and trades via seq watermark.
    await order_book_cache.store_order_book_and_deltas(
        stock_id, snapshot, deltas, trades=trades
    )
    assert len(transactions) == 1
    monkeypatch.undo()
    stored_trades = await order_book_cache.get_trades(stock_id, limit=10)
    assert [t["id"] for t in stored_trades] == [str(trade_id)]


@pytest.mark.asyncio
async def test_append_trades_deduplicates_without_full_lrange_scan(
    monkeypatch: pytest.MonkeyPatch,
):
    """Standalone append_trades checks only the tail instead of LRANGE 0 -1."""
    stock_id = uuid4()
    t1 = {"id": str(uuid4()), "price": "100", "quantity": "1"}
    t2 = {"id": str(uuid4()), "price": "101", "quantity": "2"}
    original_lrange = order_book_cache.redis.lrange
    lrange_calls: list[tuple[str, int, int]] = []

    async def spy_lrange(key: str, start: int, end: int) -> list[Any]:
        lrange_calls.append((key, start, end))
        assert not (start == 0 and end == -1), "append_trades must not scan 0 -1"
        return await original_lrange(key, start, end)  # pyrefly: ignore[not-async]

    monkeypatch.setattr(order_book_cache.redis, "lrange", spy_lrange)

    await order_book_cache.append_trades(stock_id, [t1])
    await order_book_cache.append_trades(stock_id, [t1])  # Duplicate via LINDEX -1.
    await order_book_cache.append_trades(stock_id, [t1, t2])  # Partial overlap tail.
    await order_book_cache.append_trades(stock_id, [t1, t2])  # Duplicate batch.

    # Only bounded tail ranges (never 0 -1) were used.
    assert all(start < 0 for _, start, _ in lrange_calls)
    monkeypatch.undo()
    stored = await order_book_cache.get_trades(stock_id, limit=10)
    assert [t["id"] for t in stored] == [t2["id"], t1["id"]]


@pytest.mark.asyncio
async def test_append_trades_sequence_number_fast_path_skips_or_appends(
    monkeypatch: pytest.MonkeyPatch,
):
    """Skip reads/writes when delta_seq >= sequence_number; append if newer."""
    stock_id = uuid4()
    await order_book_cache.redis.set(order_book_cache._get_delta_seq_key(stock_id), 5)

    t1 = {"id": str(uuid4()), "price": "100", "quantity": "1"}
    t2 = {"id": str(uuid4()), "price": "101", "quantity": "2"}
    t3 = {"id": str(uuid4()), "price": "102", "quantity": "3"}

    original_lindex = order_book_cache.redis.lindex
    original_lrange = order_book_cache.redis.lrange
    original_rpush = order_book_cache.redis.rpush
    calls: list[tuple[str, Any]] = []

    async def spy_lindex(key: str, index: int) -> Any:
        calls.append(("lindex", (key, index)))
        return await original_lindex(key, index)  # pyrefly: ignore[not-async]

    async def spy_lrange(key: str, start: int, end: int) -> list[Any]:
        calls.append(("lrange", (key, start, end)))
        return await original_lrange(key, start, end)  # pyrefly: ignore[not-async]

    async def spy_rpush(key: str, *values: Any) -> int:
        calls.append(("rpush", (key, len(values))))
        return await original_rpush(key, *values)  # pyrefly: ignore[not-async]

    monkeypatch.setattr(order_book_cache.redis, "lindex", spy_lindex)
    monkeypatch.setattr(order_book_cache.redis, "lrange", spy_lrange)
    monkeypatch.setattr(order_book_cache.redis, "rpush", spy_rpush)

    # current_seq (5) >= sequence_number (5 and 3): O(1) skip, zero list ops.
    await order_book_cache.append_trades(stock_id, [t1], sequence_number=5)
    await order_book_cache.append_trades(stock_id, [t1, t2], sequence_number=3)
    assert calls == []

    # current_seq (5) < sequence_number (6 and 7): appends proceed normally.
    await order_book_cache.append_trades(stock_id, [t1], sequence_number=6)
    await order_book_cache.append_trades(stock_id, [t2, t3], sequence_number=7)
    op_names = [name for name, _ in calls]
    assert "rpush" in op_names
    assert op_names == ["lindex", "rpush", "lrange", "rpush"]

    monkeypatch.undo()
    stored = await order_book_cache.get_trades(stock_id, limit=10)
    assert [t["id"] for t in stored] == [t3["id"], t2["id"], t1["id"]]


@pytest.mark.asyncio
async def test_get_deltas_since_with_sequence_uses_tail_slice_not_full_scan(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fetch only the needed tail window rather than LRANGE 0 -1."""
    stock_id = uuid4()
    deltas = [_make_delta(seq) for seq in range(1, 51)]
    await order_book_cache.store_deltas(stock_id, deltas)

    lrange_calls: list[tuple[str, int, int]] = []
    original_lrange = order_book_cache.redis.lrange

    async def spy_lrange(key: str, start: int, end: int) -> list[Any]:
        lrange_calls.append((key, start, end))
        return await original_lrange(key, start, end)  # pyrefly: ignore[not-async]

    monkeypatch.setattr(order_book_cache.redis, "lrange", spy_lrange)

    # Up-to-date client: O(1) LINDEX/LLEN/GET only, zero LRANGE calls.
    up_to_date, seq = await order_book_cache.get_deltas_since_with_sequence(
        stock_id, 50
    )
    assert up_to_date == []
    assert seq == 50
    assert lrange_calls == []

    # Client 3 deltas behind: bounded tail LRANGE(-4, -1), never LRANGE(0, -1).
    tail, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 47)
    assert seq == 50
    assert tail is not None
    assert [d["sequence_number"] for d in tail] == [48, 49, 50]
    assert lrange_calls == [(f"deltas:{stock_id}", -4, -1)]


@pytest.mark.asyncio
async def test_get_deltas_since_with_sequence_falls_back_safely_on_sequence_dups():
    """Fall back to full scan if duplicate sequences make tail slice insufficient."""
    stock_id = uuid4()
    deltas_key = order_book_cache._get_deltas_key(stock_id)
    seq_key = order_book_cache._get_delta_seq_key(stock_id)
    # Construct a list with duplicate seq=4 entries so needed=(5-3+1)=3 tail
    # elements are [4, 4, 5] and cannot prove all seq>3 entries without fallback.
    raw_entries = [
        orjson.dumps(_make_delta(seq).to_dict()) for seq in (1, 2, 3, 4, 4, 4, 5)
    ]
    await order_book_cache.redis.rpush(deltas_key, *raw_entries)  # pyrefly: ignore[not-async]
    await order_book_cache.redis.set(seq_key, 5)

    result, seq = await order_book_cache.get_deltas_since_with_sequence(stock_id, 3)
    assert seq == 5
    assert result is not None
    assert [d["sequence_number"] for d in result] == [4, 4, 4, 5]


@pytest.mark.asyncio
async def test_store_and_get_deltas_invoke_lua_scripts_on_real_redis_subclass():
    """Use single-round-trip Lua eval when the client is a real Redis instance."""

    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            self.eval_calls: list[tuple[Any, ...]] = []

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            self.eval_calls.append((script, numkeys, keys_and_args))
            if numkeys == 4:
                return 2
            d1 = orjson.dumps(_make_delta(1).to_dict())
            d2 = orjson.dumps(_make_delta(2).to_dict())
            return [2, 2, d1, d2, [d1, d2]]

    fake_redis = _FakeRealRedis()
    cache = OrderBookCache()
    cache.redis = fake_redis
    stock_id = uuid4()
    trade_id = uuid4()
    deltas = [
        Delta(
            sequence_number=1,
            timestamp=1001.0,
            delta_type=DeltaType.TRADE,
            ticker="TEST",
            side=None,
            price=Decimal("100.00"),
            quantity=Decimal(5),
            trade_id=trade_id,
        ),
        _make_delta(2),
    ]
    trades = [{"id": str(trade_id), "price": "100.00", "quantity": "5"}]

    await cache.store_order_book_and_deltas(
        stock_id, {"bids": [], "asks": []}, deltas, trades=trades
    )
    fetched, current_seq = await cache.get_deltas_since_with_sequence(stock_id, 1)

    assert len(fake_redis.eval_calls) == 2
    assert fake_redis.eval_calls[0][1] == 4
    assert fake_redis.eval_calls[1][1] == 2
    assert current_seq == 2
    assert fetched is not None
    assert [d["sequence_number"] for d in fetched] == [2]
