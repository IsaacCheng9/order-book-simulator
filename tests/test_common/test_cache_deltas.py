import shutil
import subprocess
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import orjson
import pytest
from redis.asyncio import Redis

from order_book_simulator.common.cache import (
    _GET_DELTAS_TAIL_LUA,
    _REPLACE_ORDER_BOOK_AND_DELTAS_LUA,
    _STORE_ORDER_BOOK_AND_DELTAS_LUA,
    OrderBookCache,
    order_book_cache,
)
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


@pytest.mark.parametrize(
    (
        "since_seq",
        "lua_response",
        "expect_fallback",
        "expected_seqs",
        "expected_current_seq",
    ),
    [
        pytest.param(0, [0, 0, False, False, []], False, [], 0, id="empty-up-to-date"),
        pytest.param(
            2, [5, 0, False, False, []], False, None, 5, id="empty-mismatched"
        ),
        pytest.param(
            5,
            [
                12,
                3,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(12).to_dict()),
                [],
            ],
            False,
            None,
            12,
            id="evicted",
        ),
        pytest.param(
            20,
            [
                12,
                3,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(12).to_dict()),
                [],
            ],
            False,
            None,
            12,
            id="ahead",
        ),
        pytest.param(
            10,
            [
                12,
                2,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(11).to_dict()),
                [],
            ],
            False,
            None,
            12,
            id="tail-watermark-mismatch",
        ),
        pytest.param(
            12,
            [
                12,
                3,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(12).to_dict()),
                [],
            ],
            False,
            [],
            12,
            id="up-to-date",
        ),
        pytest.param(
            10,
            [
                12,
                3,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(12).to_dict()),
                [],
            ],
            True,
            [11, 12],
            12,
            id="fallback-empty-tail",
        ),
        pytest.param(
            10,
            [
                12,
                3,
                orjson.dumps(_make_delta(10).to_dict()),
                orjson.dumps(_make_delta(12).to_dict()),
                [orjson.dumps(_make_delta(11).to_dict())],
            ],
            True,
            [11, 12],
            12,
            id="fallback-stale-tail-tip",
        ),
        pytest.param(
            3,
            [
                5,
                7,
                orjson.dumps(_make_delta(1).to_dict()),
                orjson.dumps(_make_delta(5).to_dict()),
                [
                    orjson.dumps(_make_delta(4).to_dict()),
                    orjson.dumps(_make_delta(4).to_dict()),
                    orjson.dumps(_make_delta(5).to_dict()),
                ],
            ],
            True,
            [4, 4, 4, 5],
            5,
            id="fallback-insufficient-tail",
        ),
    ],
)
@pytest.mark.asyncio
async def test_lua_get_deltas_validate_tail_window_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    since_seq: int,
    lua_response: list[Any],
    expect_fallback: bool,
    expected_seqs: list[int] | None,
    expected_current_seq: int,
):
    """Exercise _validate_tail_window outcomes and Lua full-scan fallback."""

    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            pass

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            del script, numkeys, keys_and_args
            return lua_response

    cache = OrderBookCache()
    cache.redis = _FakeRealRedis()
    stock_id = uuid4()

    fallback_calls: list[tuple[str, str, int]] = []
    fallback_result = (
        [_make_delta(seq).to_dict() for seq in expected_seqs]
        if expected_seqs is not None
        else None
    )

    async def fake_full_fallback(
        deltas_key: str, seq_key: str, sequence_number: int
    ) -> tuple[list[dict[str, Any]] | None, int]:
        fallback_calls.append((deltas_key, seq_key, sequence_number))
        return fallback_result, expected_current_seq

    monkeypatch.setattr(
        cache, "_get_deltas_since_with_sequence_full", fake_full_fallback
    )

    deltas, current_seq = await cache.get_deltas_since_with_sequence(
        stock_id, since_seq
    )
    assert current_seq == expected_current_seq
    if expected_seqs is None:
        assert deltas is None
    else:
        assert deltas is not None
        assert [d["sequence_number"] for d in deltas] == expected_seqs
    assert len(fallback_calls) == (1 if expect_fallback else 0)


def test_order_book_cache_rejects_negative_max_trade_history():
    """Reject negative max_trade_history bounds on OrderBookCache creation."""
    with pytest.raises(ValueError, match="non-negative"):
        OrderBookCache(max_trade_history=-1)


@pytest.mark.asyncio
async def test_max_trade_history_zero_skips_trade_writes_and_avoids_ltrim_zero(
    monkeypatch: pytest.MonkeyPatch,
):
    """Never push or LTRIM -0 -1 on trades when max_trade_history == 0."""
    stock_id = uuid4()
    trades_key = order_book_cache._get_trades_key(stock_id)
    trade = {"id": str(uuid4()), "price": "100.00", "quantity": "5"}

    # Pre-populate a stale trade to verify zero retention clears it.
    await order_book_cache.append_trades(stock_id, [trade])
    assert len(await order_book_cache.get_trades(stock_id, limit=10)) == 1

    cache = OrderBookCache(max_trade_history=0)
    cache.redis = order_book_cache.redis

    original_rpush = cache.redis.rpush
    original_ltrim = cache.redis.ltrim

    async def guard_rpush(key: str, *values: Any) -> int:
        assert key != trades_key, "must not RPUSH trades when max_trade_history == 0"
        return await original_rpush(key, *values)  # pyrefly: ignore[not-async]

    async def guard_ltrim(key: str, start: int, end: int) -> None:
        assert key != trades_key, "must not LTRIM trades when max_trade_history == 0"
        await original_ltrim(key, start, end)  # pyrefly: ignore[not-async]

    monkeypatch.setattr(cache.redis, "rpush", guard_rpush)
    monkeypatch.setattr(cache.redis, "ltrim", guard_ltrim)

    await cache.append_trades(stock_id, [trade])
    assert await cache.get_trades(stock_id, limit=10) == []

    # store_order_book_and_deltas with deltas skips trade RPUSH/LTRIM.
    snapshot = {"bids": [], "asks": []}
    await cache.store_order_book_and_deltas(
        stock_id, snapshot, [_make_delta(1)], trades=[trade]
    )
    assert await cache.get_trades(stock_id, limit=10) == []
    stored_book, stored_seq = await cache.get_order_book_with_sequence(stock_id)
    assert stored_book == snapshot
    assert stored_seq == 1

    # store_order_book_and_deltas without new deltas still avoids trade writes.
    await cache.store_order_book_and_deltas(stock_id, snapshot, [], trades=[trade])
    assert await cache.get_trades(stock_id, limit=10) == []

    # Real Redis Lua path omits trades (num_trades=0, max_trade_history=0).
    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            self.eval_calls: list[tuple[Any, ...]] = []

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            self.eval_calls.append((script, numkeys, keys_and_args))
            return 2

    fake_redis = _FakeRealRedis()
    lua_cache = OrderBookCache(max_trade_history=0)
    lua_cache.redis = fake_redis
    await lua_cache.store_order_book_and_deltas(
        stock_id, snapshot, [_make_delta(2)], trades=[trade]
    )
    assert len(fake_redis.eval_calls) == 1
    _, numkeys, keys_and_args = fake_redis.eval_calls[0]
    assert numkeys == 4
    # ARGV layout after 4 KEYS: snapshot, max_delta_history, max_trade_history,
    # num_deltas, num_trades, ...
    assert keys_and_args[6] == 0
    assert keys_and_args[8] == 0


@pytest.mark.skipif(shutil.which("luajit") is None, reason="luajit not installed")
def test_lua_scripts_syntax_and_runtime_guards_with_luajit():
    """Verify Lua scripts skip LRANGE on eviction and LTRIM -0 on 0 cap."""
    harness = r"""
local get_tail_fn = assert(loadstring(arg[1]))
local store_fn = assert(loadstring(arg[2]))

local function make_redis(state)
    local calls = {}
    local r = {}
    function r.call(cmd, ...)
        local a = {...}
        calls[#calls + 1] = {cmd, unpack(a)}
        if cmd == 'GET' then
            return state.kv[a[1]]
        elseif cmd == 'SET' then
            state.kv[a[1]] = a[2]
            return 'OK'
        elseif cmd == 'DEL' then
            state.kv[a[1]] = nil
            state.lists[a[1]] = nil
            return 1
        elseif cmd == 'LLEN' then
            local lst = state.lists[a[1]]
            return lst and #lst or 0
        elseif cmd == 'LINDEX' then
            local lst = state.lists[a[1]]
            if not lst or #lst == 0 then return false end
            local idx = a[2]
            if idx < 0 then idx = #lst + idx + 1 else idx = idx + 1 end
            return lst[idx] or false
        elseif cmd == 'LRANGE' then
            local lst = state.lists[a[1]] or {}
            local s, e = a[2], a[3]
            if s < 0 then s = math.max(1, #lst + s + 1) else s = s + 1 end
            if e < 0 then e = #lst + e + 1 else e = e + 1 end
            local out = {}
            for i = s, math.min(e, #lst) do out[#out + 1] = lst[i] end
            return out
        elseif cmd == 'RPUSH' then
            local key = a[1]
            state.lists[key] = state.lists[key] or {}
            local lst = state.lists[key]
            for i = 2, #a do lst[#lst + 1] = a[i] end
            return #lst
        elseif cmd == 'LTRIM' then
            local key = a[1]
            local lst = state.lists[key] or {}
            local s, e = a[2], a[3]
            if s < 0 then s = math.max(1, #lst + s + 1) else s = s + 1 end
            if e < 0 then e = #lst + e + 1 else e = e + 1 end
            local out = {}
            for i = s, math.min(e, #lst) do out[#out + 1] = lst[i] end
            state.lists[key] = out
            return 'OK'
        end
        error('unexpected cmd: ' .. tostring(cmd))
    end
    return r, calls
end

local function has_cmd(calls, cmd, key)
    for _, c in ipairs(calls) do
        if c[1] == cmd and (key == nil or c[2] == key) then
            return true
        end
    end
    return false
end

-- 1. Evicted client (since_seq=5, oldest=10) must NOT invoke LRANGE.
local state1 = {
    kv = {['seq'] = '12'},
    lists = {['deltas'] = {
        '{"sequence_number":10}',
        '{"sequence_number":11}',
        '{"sequence_number":12}',
    }},
}
redis, calls = make_redis(state1)
KEYS = {'deltas', 'seq'}
ARGV = {'5'}
local res1 = get_tail_fn()
assert(res1[1] == 12 and res1[2] == 3 and #res1[5] == 0)
assert(not has_cmd(calls, 'LRANGE'), 'evicted client must skip LRANGE')

-- 2. Watermark/latest mismatch (latest=11, current_seq=12) must NOT invoke LRANGE.
local state2 = {
    kv = {['seq'] = '12'},
    lists = {['deltas'] = {
        '{"sequence_number":10}',
        '{"sequence_number":11}',
    }},
}
redis, calls = make_redis(state2)
KEYS = {'deltas', 'seq'}
ARGV = {'10'}
local res2 = get_tail_fn()
assert(res2[1] == 12 and res2[2] == 2 and #res2[5] == 0)
assert(not has_cmd(calls, 'LRANGE'), 'latest mismatch must skip LRANGE')

-- 3. Boundary non-evicted client (since_seq=9, oldest=10) MUST invoke LRANGE.
redis, calls = make_redis(state1)
KEYS = {'deltas', 'seq'}
ARGV = {'9'}
local res3 = get_tail_fn()
assert(res3[1] == 12 and res3[2] == 3 and #res3[5] == 3)
assert(has_cmd(calls, 'LRANGE'), 'non-evicted boundary client must call LRANGE')

-- 4. Evicted check also works via cjson.decode and falls back on pcall error.
cjson = {
    decode = function(raw)
        local n = string.match(raw, '"sequence_number"%s*:%s*(-?%d+)')
        return {sequence_number = tonumber(n)}
    end,
}
redis, calls = make_redis(state1)
KEYS = {'deltas', 'seq'}
ARGV = {'5'}
local res_cjson = get_tail_fn()
assert(res_cjson[1] == 12 and res_cjson[2] == 3 and #res_cjson[5] == 0)
assert(not has_cmd(calls, 'LRANGE'), 'cjson evicted client must skip LRANGE')

cjson = { decode = function() error('decode failed') end }
redis, calls = make_redis(state1)
KEYS = {'deltas', 'seq'}
ARGV = {'5'}
local res_pcall_fb = get_tail_fn()
assert(res_pcall_fb[1] == 12 and res_pcall_fb[2] == 3 and #res_pcall_fb[5] == 0)
assert(not has_cmd(calls, 'LRANGE'), 'pcall fallback must still skip LRANGE')
cjson = nil

-- 5. Store Lua with max_trade_history=0 deletes trades_key and avoids RPUSH/LTRIM.
local state4 = {
    kv = {['seq'] = '0'},
    lists = {['trades'] = {'{"id":"stale"}'}},
}
redis, calls = make_redis(state4)
KEYS = {'book', 'deltas', 'seq', 'trades'}
ARGV = {'{}', '2000', '0', '1', '1', '1', '{"sequence_number":1}', '1', '{"id":"t1"}'}
local latest = store_fn()
assert(latest == 1)
assert(has_cmd(calls, 'DEL', 'trades'), 'max_trade_history=0 must DEL trades')
assert(not has_cmd(calls, 'RPUSH', 'trades'), 'max_trade_history=0 must not RPUSH')
assert(not has_cmd(calls, 'LTRIM', 'trades'), 'max_trade_history=0 must not LTRIM')
assert(state4.lists['trades'] == nil)
"""
    proc = subprocess.run(
        [
            "luajit",
            "-",
            _GET_DELTAS_TAIL_LUA,
            _STORE_ORDER_BOOK_AND_DELTAS_LUA,
        ],
        input=harness,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"luajit failed: {proc.stderr or proc.stdout}"


@pytest.mark.asyncio
async def test_fenced_replace_and_store_reject_stale_tokens_on_mock_redis():
    """Reject stale fencing tokens and apply current or newer tokens cleanly."""
    stock_id = uuid4()
    fence_key = order_book_cache.get_fence_key(stock_id)

    t1 = await order_book_cache.acquire_fence_token(fence_key)
    t2 = await order_book_cache.acquire_fence_token(fence_key)
    assert (t1, t2) == (1, 2)

    owner2_snapshot = {
        "bids": [{"price": "205.00", "quantity": "40", "order_count": 2}],
        "asks": [],
    }
    applied = await order_book_cache.replace_order_book_and_deltas(
        stock_id,
        owner2_snapshot,
        [_make_delta(5)],
        current_sequence=5,
        trades=[{"id": str(uuid4()), "price": "205.00", "quantity": "1"}],
        fence_key=fence_key,
        fence_token=t2,
    )
    assert applied is True

    stale_snapshot = {
        "bids": [{"price": "200.00", "quantity": "15", "order_count": 1}],
        "asks": [],
    }
    stale_replace = await order_book_cache.replace_order_book_and_deltas(
        stock_id,
        stale_snapshot,
        [_make_delta(1)],
        current_sequence=1,
        trades=[],
        fence_key=fence_key,
        fence_token=t1,
    )
    assert stale_replace is False

    stale_store = await order_book_cache.store_order_book_and_deltas(
        stock_id,
        stale_snapshot,
        [_make_delta(6)],
        fence_key=fence_key,
        fence_token=t1,
    )
    assert stale_store is False

    # Snapshot-only store (no new deltas) must also reject stale fencing tokens.
    stale_snapshot_only = await order_book_cache.store_order_book_and_deltas(
        stock_id,
        stale_snapshot,
        [],
        fence_key=fence_key,
        fence_token=t1,
    )
    assert stale_snapshot_only is False

    stored_book, stored_seq = await order_book_cache.get_order_book_with_sequence(
        stock_id
    )
    assert stored_book == owner2_snapshot
    assert stored_seq == 5

    # Higher token advances stored fence and applies cleanly.
    newer_snapshot = {
        "bids": [{"price": "206.00", "quantity": "20", "order_count": 1}],
        "asks": [],
    }
    applied_store = await order_book_cache.store_order_book_and_deltas(
        stock_id,
        newer_snapshot,
        [_make_delta(6)],
        fence_key=fence_key,
        fence_token=t2 + 1,
    )
    assert applied_store is True
    stored_book, stored_seq = await order_book_cache.get_order_book_with_sequence(
        stock_id
    )
    assert stored_book == newer_snapshot
    assert stored_seq == 6
    assert int(await order_book_cache.redis.get(fence_key) or 0) == 3

    with pytest.raises(ValueError, match="fence_token is required"):
        await order_book_cache.replace_order_book_and_deltas(
            stock_id, stale_snapshot, [], 1, fence_key=fence_key
        )
    with pytest.raises(ValueError, match="fence_token must be positive"):
        await order_book_cache.replace_order_book_and_deltas(
            stock_id, stale_snapshot, [], 1, fence_key=fence_key, fence_token=0
        )
    with pytest.raises(ValueError, match="fence_token must be positive"):
        await order_book_cache.replace_order_book_and_deltas(
            stock_id, stale_snapshot, [], 1, fence_key=fence_key, fence_token=True
        )
    with pytest.raises(ValueError, match="fence_token must be positive"):
        await order_book_cache.replace_order_book_and_deltas(
            stock_id, stale_snapshot, [], 1, fence_key=fence_key, fence_token=False
        )


@pytest.mark.asyncio
async def test_fenced_replace_and_store_dispatch_lua_on_real_redis_subclass():
    """Dispatch fenced replace and store through Redis Lua eval with 5 keys."""

    class _FakeRealRedis(Redis):
        def __init__(self) -> None:
            self.eval_calls: list[tuple[Any, ...]] = []
            self.incr_calls: list[str] = []
            self.return_values: list[int] = [0, 1, -1, 3]

        async def incr(self, name: Any, amount: int = 1) -> Any:
            del amount
            self.incr_calls.append(str(name))
            return len(self.incr_calls)

        async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
            self.eval_calls.append((script, numkeys, keys_and_args))
            return self.return_values.pop(0)

    fake_redis = _FakeRealRedis()
    cache = OrderBookCache()
    cache.redis = fake_redis
    stock_id = uuid4()
    fence_key = cache.get_fence_key(stock_id)

    token = await cache.acquire_fence_token(fence_key)
    assert token == 1
    assert fake_redis.incr_calls == [fence_key]

    assert (
        await cache.replace_order_book_and_deltas(
            stock_id,
            {"bids": [], "asks": []},
            [_make_delta(1)],
            1,
            trades=[],
            fence_key=fence_key,
            fence_token=1,
        )
        is False
    )
    assert (
        await cache.replace_order_book_and_deltas(
            stock_id,
            {"bids": [], "asks": []},
            [_make_delta(1)],
            1,
            trades=[],
            fence_key=fence_key,
            fence_token=2,
        )
        is True
    )
    assert (
        await cache.store_order_book_and_deltas(
            stock_id,
            {"bids": [], "asks": []},
            [_make_delta(2)],
            fence_key=fence_key,
            fence_token=1,
        )
        is False
    )
    assert (
        await cache.store_order_book_and_deltas(
            stock_id,
            {"bids": [], "asks": []},
            [_make_delta(3)],
            fence_key=fence_key,
            fence_token=2,
        )
        is True
    )

    assert len(fake_redis.eval_calls) == 4
    assert fake_redis.eval_calls[0][0] == _REPLACE_ORDER_BOOK_AND_DELTAS_LUA
    assert fake_redis.eval_calls[0][1] == 5
    assert fake_redis.eval_calls[0][2][4] == fence_key
    assert fake_redis.eval_calls[2][0] == _STORE_ORDER_BOOK_AND_DELTAS_LUA
    assert fake_redis.eval_calls[2][1] == 5
    assert fake_redis.eval_calls[2][2][4] == fence_key
    assert fake_redis.eval_calls[2][2][-1] == 1


@pytest.mark.skipif(shutil.which("luajit") is None, reason="luajit not installed")
def test_lua_fencing_scripts_reject_stale_and_apply_valid_tokens_with_luajit():
    """Verify replace and store Lua scripts atomically enforce fencing tokens."""
    harness = r"""
local replace_fn = assert(loadstring(arg[1]))
local store_fn = assert(loadstring(arg[2]))

local function make_redis(state)
    local calls = {}
    local r = {}
    function r.call(cmd, ...)
        local a = {...}
        calls[#calls + 1] = {cmd, unpack(a)}
        if cmd == 'GET' then
            return state.kv[a[1]]
        elseif cmd == 'SET' then
            state.kv[a[1]] = a[2]
            return 'OK'
        elseif cmd == 'DEL' then
            state.kv[a[1]] = nil
            state.lists[a[1]] = nil
            return 1
        elseif cmd == 'RPUSH' then
            local key = a[1]
            state.lists[key] = state.lists[key] or {}
            local lst = state.lists[key]
            for i = 2, #a do lst[#lst + 1] = a[i] end
            return #lst
        elseif cmd == 'LTRIM' then
            local key = a[1]
            local lst = state.lists[key] or {}
            local s, e = a[2], a[3]
            if s < 0 then s = math.max(1, #lst + s + 1) else s = s + 1 end
            if e < 0 then e = #lst + e + 1 else e = e + 1 end
            local out = {}
            for i = s, math.min(e, #lst) do out[#out + 1] = lst[i] end
            state.lists[key] = out
            return 'OK'
        end
        error('unexpected cmd: ' .. tostring(cmd))
    end
    return r, calls
end

local function has_write(calls)
    for _, c in ipairs(calls) do
        if c[1] == 'SET' or c[1] == 'DEL' or c[1] == 'RPUSH' or c[1] == 'LTRIM' then
            return true
        end
    end
    return false
end

-- 1. Replace Lua rejects stale fence_token (1 < 2) without mutating any key.
local state = {
    kv = {['book'] = '{"owner":2}', ['seq'] = '5', ['fence'] = '2'},
    lists = {
        ['deltas'] = {'{"sequence_number":5}'},
        ['trades'] = {'{"id":"t5"}'},
    },
}
redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":1}', '1', '1', '1', '1', '1', '{"sequence_number":1}', '{"id":"t1"}'}
local res_stale_replace = replace_fn()
assert(res_stale_replace == 0, 'stale replace must return 0')
assert(not has_write(calls), 'stale replace must not issue any write')
assert(state.kv['book'] == '{"owner":2}')
assert(state.kv['seq'] == '5')
assert(#state.lists['deltas'] == 1 and state.lists['deltas'][1] == '{"sequence_number":5}')
assert(#state.lists['trades'] == 1 and state.lists['trades'][1] == '{"id":"t5"}')

-- 2. Replace Lua applies when fence_token == current_fence (2 == 2).
redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":2,"v":2}', '6', '1', '1', '1', '2', '{"sequence_number":6}', '{"id":"t6"}'}
local res_eq_replace = replace_fn()
assert(res_eq_replace == 1, 'matching token replace must return 1')
assert(state.kv['book'] == '{"owner":2,"v":2}')
assert(state.kv['seq'] == '6')
assert(#state.lists['deltas'] == 1 and state.lists['deltas'][1] == '{"sequence_number":6}')
assert(#state.lists['trades'] == 1 and state.lists['trades'][1] == '{"id":"t6"}')

-- 3. Replace Lua applies and advances fence when fence_token > current_fence (3 > 2).
redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":3}', '7', '1', '0', '0', '3', '{"sequence_number":7}'}
local res_gt_replace = replace_fn()
assert(res_gt_replace == 1, 'higher token replace must return 1')
assert(state.kv['fence'] == '3', 'higher token must advance stored fence')
assert(state.kv['book'] == '{"owner":3}')
assert(state.kv['seq'] == '7')
-- replace_trades=0 preserves existing trades list.
assert(#state.lists['trades'] == 1 and state.lists['trades'][1] == '{"id":"t6"}')

-- 4. Store Lua rejects stale fence_token (2 < 3) and returns -1 with zero writes.
redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":2}', '2000', '1000', '1', '1', '8', '{"sequence_number":8}', '8', '{"id":"t8"}', '2'}
local res_stale_store = store_fn()
assert(res_stale_store == -1, 'stale store must return -1')
assert(not has_write(calls), 'stale store must not issue any write')
assert(state.kv['book'] == '{"owner":3}')
assert(state.kv['seq'] == '7')

-- 5. Store Lua applies when fence_token >= current_fence (3 == 3 and 4 > 3).
redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":3,"v":2}', '2000', '1000', '1', '1', '8', '{"sequence_number":8}', '8', '{"id":"t8"}', '3'}
local res_ok_store = store_fn()
assert(res_ok_store == 8, 'matching token store must return latest_seq')
assert(state.kv['book'] == '{"owner":3,"v":2}')
assert(state.kv['seq'] == '8')
assert(#state.lists['deltas'] == 2)
assert(#state.lists['trades'] == 2)

redis, calls = make_redis(state)
KEYS = {'book', 'deltas', 'seq', 'trades', 'fence'}
ARGV = {'{"owner":4}', '2000', '1000', '1', '0', '9', '{"sequence_number":9}', '4'}
local res_hi_store = store_fn()
assert(res_hi_store == 9, 'higher token store must return latest_seq')
assert(state.kv['fence'] == '4')
assert(state.kv['seq'] == '9')
"""
    proc = subprocess.run(
        [
            "luajit",
            "-",
            _REPLACE_ORDER_BOOK_AND_DELTAS_LUA,
            _STORE_ORDER_BOOK_AND_DELTAS_LUA,
        ],
        input=harness,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"luajit failed: {proc.stderr or proc.stdout}"
