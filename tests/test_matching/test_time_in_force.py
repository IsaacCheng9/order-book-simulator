from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import orjson
import pytest

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.events import (
    LEGACY_ORDER_EVENT_SCHEMA_VERSION,
    ORDER_EVENT_SCHEMA_VERSION,
    validate_market_data_event,
)
from order_book_simulator.common.models import (
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching import order_consumer as order_consumer_module
from order_book_simulator.matching.matching_engine import MatchingEngine
from order_book_simulator.matching.order_book import OrderBook, OrderRejectionError
from order_book_simulator.matching.order_consumer import OrderConsumer
from tests.test_matching.test_restart_recovery import (
    InMemoryKafkaCluster,
    ReplayableKafkaConsumer,
)


def _assert_book_invariants(book: OrderBook) -> None:
    """Assert depth totals, level totals, and order_id_to_order stay exact."""
    bid_sum = Decimal(0)
    indexed_ids = set()
    for price, level in book.bid_levels.items():
        level_sum = sum((o.quantity for o in level.orders.values()), Decimal(0))
        assert level.total_quantity == level_sum
        assert level.quantity == level_sum
        assert level.order_count == len(level.orders)
        assert level.order_count > 0
        for order_id, order in level.orders.items():
            assert order.price == price
            assert order.quantity > Decimal(0)
            assert book.order_id_to_order[order_id] is order
            indexed_ids.add(order_id)
        bid_sum += level_sum

    ask_sum = Decimal(0)
    for price, level in book.ask_levels.items():
        level_sum = sum((o.quantity for o in level.orders.values()), Decimal(0))
        assert level.total_quantity == level_sum
        assert level.quantity == level_sum
        assert level.order_count == len(level.orders)
        assert level.order_count > 0
        for order_id, order in level.orders.items():
            assert order.price == price
            assert order.quantity > Decimal(0)
            assert book.order_id_to_order[order_id] is order
            indexed_ids.add(order_id)
        ask_sum += level_sum

    assert book.total_bid_depth == bid_sum
    assert book.total_ask_depth == ask_sum
    assert set(book.order_id_to_order) == indexed_ids


def _make_order(
    *,
    side: OrderSide,
    order_type: OrderType = OrderType.LIMIT,
    price: Decimal | None = Decimal("100.00"),
    quantity: Decimal = Decimal(10),
    time_in_force: TimeInForce | str | None = TimeInForce.GTC,
    schema_version: int | None = ORDER_EVENT_SCHEMA_VERSION,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Create a deterministic order dict for OrderBook unit tests."""
    payload: dict[str, Any] = {
        "id": uuid4(),
        "side": side,
        "order_type": order_type,
        "price": price,
        "quantity": quantity,
        "time_in_force": time_in_force,
        "created_at": created_at or datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC),
    }
    if schema_version is not None:
        payload["schema_version"] = schema_version
    return payload


@pytest.mark.parametrize("tif", [TimeInForce.GTC, TimeInForce.DAY])
def test_gtc_and_day_limit_orders_rest_unfilled_remainder(tif: TimeInForce) -> None:
    """Match crossing quantity and rest unfilled remainder for GTC and DAY."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    sell = _make_order(
        side=OrderSide.SELL, price=Decimal("100.00"), quantity=Decimal(4)
    )
    book.add_order(sell)

    buy = _make_order(
        side=OrderSide.BUY,
        price=Decimal("100.00"),
        quantity=Decimal(10),
        time_in_force=tif,
    )
    trades = book.add_order(buy)

    assert len(trades) == 1
    assert trades[0]["quantity"] == Decimal(4)
    assert buy["id"] in book.order_id_to_order
    assert book.bid_levels[Decimal("100.00")].quantity == Decimal(6)
    assert book.total_bid_depth == Decimal(6)
    assert book.total_ask_depth == Decimal(0)
    incoming_update = book.last_order_updates[-1]
    assert incoming_update["id"] == str(buy["id"])
    assert incoming_update["status"] == OrderStatus.PARTIALLY_FILLED.value
    assert incoming_update["filled_quantity"] == "4"
    assert incoming_update["time_in_force"] == tif.value
    _assert_book_invariants(book)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_ioc_limit_full_partial_and_zero_fill(side: OrderSide) -> None:
    """Execute IOC immediately and cancel any unfilled remainder without resting."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    opposite = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY

    # Resting liquidity of 6 shares at 100.00.
    resting = _make_order(side=opposite, price=Decimal("100.00"), quantity=Decimal(6))
    book.add_order(resting)
    _assert_book_invariants(book)

    # 1. Zero fill (non-crossing limit price) -> CANCELLED, 0 filled, no rest.
    non_crossing_price = (
        Decimal("99.00") if side == OrderSide.BUY else Decimal("101.00")
    )
    ioc_zero = _make_order(
        side=side,
        price=non_crossing_price,
        quantity=Decimal(5),
        time_in_force=TimeInForce.IOC,
    )
    assert book.add_order(ioc_zero) == []
    assert book.last_deltas == []
    assert ioc_zero["id"] not in book.order_id_to_order
    assert ioc_zero["id"] in book.processed_order_ids
    assert book.last_order_updates == [
        pytest.approx(book.last_order_updates[0])  # checked explicitly below
    ]
    assert book.last_order_updates[0]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[0]["filled_quantity"] == "0"
    _assert_book_invariants(book)

    # 2. Full fill (4 of 6 resting) -> FILLED, 4 filled, not resting.
    ioc_full = _make_order(
        side=side,
        price=Decimal("100.00"),
        quantity=Decimal(4),
        time_in_force=TimeInForce.IOC,
    )
    trades = book.add_order(ioc_full)
    assert len(trades) == 1
    assert trades[0]["quantity"] == Decimal(4)
    assert ioc_full["id"] not in book.order_id_to_order
    assert ioc_full["id"] in book.processed_order_ids
    assert book.last_order_updates[-1]["status"] == OrderStatus.FILLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "4"
    _assert_book_invariants(book)

    # 3. Partial fill (wants 5, only 2 remain) -> CANCELLED with filled_quantity=2,
    # remainder of 3 MUST NOT rest on the book.
    ioc_partial = _make_order(
        side=side,
        price=Decimal("100.00"),
        quantity=Decimal(5),
        time_in_force=TimeInForce.IOC,
    )
    trades = book.add_order(ioc_partial)
    assert len(trades) == 1
    assert trades[0]["quantity"] == Decimal(2)
    assert ioc_partial["id"] not in book.order_id_to_order
    assert ioc_partial["id"] in book.processed_order_ids
    assert book.total_bid_depth == Decimal(0)
    assert book.total_ask_depth == Decimal(0)
    assert not book.bid_levels
    assert not book.ask_levels
    assert book.last_order_updates[-1]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "2"
    _assert_book_invariants(book)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_ioc_market_order_partial_and_zero_fill(side: OrderSide) -> None:
    """Enforce IOC market orders for partial and empty-book outcomes."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    opposite = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
    book.add_order(
        _make_order(side=opposite, price=Decimal("100.00"), quantity=Decimal(3))
    )

    mkt_partial = _make_order(
        side=side,
        order_type=OrderType.MARKET,
        price=None,
        quantity=Decimal(5),
        time_in_force=TimeInForce.IOC,
    )
    trades = book.add_order(mkt_partial)
    assert len(trades) == 1
    assert trades[0]["quantity"] == Decimal(3)
    assert book.last_order_updates[-1]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "3"
    assert mkt_partial["id"] not in book.order_id_to_order
    _assert_book_invariants(book)

    mkt_empty = _make_order(
        side=side,
        order_type=OrderType.MARKET,
        price=None,
        quantity=Decimal(5),
        time_in_force=TimeInForce.IOC,
    )
    assert book.add_order(mkt_empty) == []
    assert book.last_deltas == []
    assert book.last_order_updates[-1]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "0"
    _assert_book_invariants(book)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_fok_limit_kills_atomically_when_unfillable_and_fills_when_satisfiable(
    side: OrderSide,
) -> None:
    """Leave book untouched on unfillable FOK and fill completely when liquid."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    opposite = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY

    if side == OrderSide.BUY:
        level_1_price, level_2_price, level_3_price = (
            Decimal("100.00"),
            Decimal("101.00"),
            Decimal("105.00"),
        )
        limit_price = Decimal("101.00")
    else:
        level_1_price, level_2_price, level_3_price = (
            Decimal("101.00"),
            Decimal("100.00"),
            Decimal("95.00"),
        )
        limit_price = Decimal("100.00")

    r1 = _make_order(side=opposite, price=level_1_price, quantity=Decimal(4))
    r2 = _make_order(side=opposite, price=level_2_price, quantity=Decimal(6))
    # Level 3 is outside limit_price so it must NOT count toward FOK fillability.
    r3 = _make_order(side=opposite, price=level_3_price, quantity=Decimal(20))
    book.add_order(r1)
    book.add_order(r2)
    book.add_order(r3)

    snapshot_before = book.get_full_snapshot()
    seq_before = book.delta_buffer.current_sequence
    bid_depth_before = book.total_bid_depth
    ask_depth_before = book.total_ask_depth
    trades_before = list(book.recent_trades)

    # Only 10 shares available at or better than limit_price; requesting 11 MUST kill.
    fok_fail = _make_order(
        side=side,
        price=limit_price,
        quantity=Decimal(11),
        time_in_force=TimeInForce.FOK,
    )
    assert book.add_order(fok_fail) == []
    assert book.last_deltas == []
    assert book.delta_buffer.current_sequence == seq_before
    assert book.get_full_snapshot() == snapshot_before
    assert book.total_bid_depth == bid_depth_before
    assert book.total_ask_depth == ask_depth_before
    assert list(book.recent_trades) == trades_before
    assert fok_fail["id"] not in book.order_id_to_order
    assert fok_fail["id"] in book.processed_order_ids
    assert len(book.last_order_updates) == 1
    assert book.last_order_updates[0]["id"] == str(fok_fail["id"])
    assert book.last_order_updates[0]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[0]["filled_quantity"] == "0"
    _assert_book_invariants(book)

    # Duplicate delivery of killed FOK ID is suppressed.
    assert book.add_order(fok_fail) == []
    assert book.last_order_updates == []

    # Requesting exact fillable quantity (10 across two levels) executes completely.
    fok_pass = _make_order(
        side=side,
        price=limit_price,
        quantity=Decimal(10),
        time_in_force=TimeInForce.FOK,
    )
    trades = book.add_order(fok_pass)
    assert len(trades) == 2
    assert [t["price"] for t in trades] == [level_1_price, level_2_price]
    assert [t["quantity"] for t in trades] == [Decimal(4), Decimal(6)]
    assert fok_pass["id"] not in book.order_id_to_order
    assert fok_pass["id"] in book.processed_order_ids
    assert book.last_order_updates[-1]["id"] == str(fok_pass["id"])
    assert book.last_order_updates[-1]["status"] == OrderStatus.FILLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "10"
    # Only r3 (20 shares at level_3_price) remains.
    assert r1["id"] not in book.order_id_to_order
    assert r2["id"] not in book.order_id_to_order
    assert r3["id"] in book.order_id_to_order
    _assert_book_invariants(book)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_fok_market_order_checks_total_opposite_depth_before_mutating(
    side: OrderSide,
) -> None:
    """Kill FOK market order atomically if total opposite depth is insufficient."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    opposite = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
    book.add_order(
        _make_order(side=opposite, price=Decimal("100.00"), quantity=Decimal(3))
    )
    book.add_order(
        _make_order(side=opposite, price=Decimal("102.00"), quantity=Decimal(4))
    )

    snapshot_before = book.get_full_snapshot()
    seq_before = book.delta_buffer.current_sequence

    fok_mkt_fail = _make_order(
        side=side,
        order_type=OrderType.MARKET,
        price=None,
        quantity=Decimal(8),
        time_in_force=TimeInForce.FOK,
    )
    assert book.add_order(fok_mkt_fail) == []
    assert book.last_deltas == []
    assert book.delta_buffer.current_sequence == seq_before
    assert book.get_full_snapshot() == snapshot_before
    assert book.last_order_updates[0]["status"] == OrderStatus.CANCELLED.value
    assert book.last_order_updates[0]["filled_quantity"] == "0"
    _assert_book_invariants(book)

    fok_mkt_pass = _make_order(
        side=side,
        order_type=OrderType.MARKET,
        price=None,
        quantity=Decimal(7),
        time_in_force=TimeInForce.FOK,
    )
    trades = book.add_order(fok_mkt_pass)
    assert sum((t["quantity"] for t in trades), Decimal(0)) == Decimal(7)
    assert book.last_order_updates[-1]["status"] == OrderStatus.FILLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "7"
    assert book.total_bid_depth == Decimal(0)
    assert book.total_ask_depth == Decimal(0)
    _assert_book_invariants(book)


@pytest.mark.parametrize("legacy_tif", ["IOC", "FOK", "DAY", None])
def test_schema_v1_preserves_legacy_gtc_replay_semantics(
    legacy_tif: str | None,
) -> None:
    """Treat schema_version=1 orders as GTC so pre-PR-5 replays stay identical."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    book.add_order(
        _make_order(
            side=OrderSide.SELL,
            price=Decimal("100.00"),
            quantity=Decimal(4),
            time_in_force="GTC",
            schema_version=LEGACY_ORDER_EVENT_SCHEMA_VERSION,
        )
    )

    legacy_buy = _make_order(
        side=OrderSide.BUY,
        price=Decimal("100.00"),
        quantity=Decimal(10),
        time_in_force=legacy_tif,
        schema_version=LEGACY_ORDER_EVENT_SCHEMA_VERSION,
    )
    trades = book.add_order(legacy_buy)

    # Even for v1 IOC or FOK, partial fill executes and remainder of 6 rests.
    assert len(trades) == 1
    assert trades[0]["quantity"] == Decimal(4)
    assert legacy_buy["id"] in book.order_id_to_order
    assert book.bid_levels[Decimal("100.00")].quantity == Decimal(6)
    assert book.last_order_updates[-1]["status"] == OrderStatus.PARTIALLY_FILLED.value
    assert book.last_order_updates[-1]["filled_quantity"] == "4"
    assert book.last_order_updates[-1]["time_in_force"] == legacy_tif
    _assert_book_invariants(book)


@pytest.mark.parametrize("bad_tif", [None, "INVALID", 123])
def test_schema_v2_rejects_missing_or_invalid_time_in_force(bad_tif: Any) -> None:
    """Raise OrderRejectionError when schema_version=2 lacks a valid TIF."""
    book = OrderBook(stock_id=uuid4(), ticker="AAPL")
    order = _make_order(
        side=OrderSide.BUY,
        price=Decimal("100.00"),
        quantity=Decimal(5),
        time_in_force=bad_tif,
        schema_version=ORDER_EVENT_SCHEMA_VERSION,
    )
    with pytest.raises(OrderRejectionError):
        book.add_order(order)


@pytest.mark.asyncio
async def test_replay_mixed_v1_legacy_and_v2_tif_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay committed v1 IOC/FOK as GTC while enforcing live v2 IOC/FOK."""
    stock_id = uuid4()
    user_id = uuid4()
    base = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    v1_ioc_id = str(uuid4())
    v2_fok_kill_id = str(uuid4())
    v2_ioc_partial_id = str(uuid4())

    cluster = InMemoryKafkaCluster()
    # Committed v1 order labelled IOC with no opposing liquidity: MUST rest
    # during replay to remain bit-identical to pre-PR-5 history.
    cluster.append(
        {
            "schema_version": 1,
            "type": "order",
            "id": v1_ioc_id,
            "user_id": str(user_id),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "SELL",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "10",
            "time_in_force": "IOC",
            "gateway_received_at": base.isoformat(),
        }
    )
    # Uncommitted live v2 FOK buy for 15 shares: must kill without touching v1 sell.
    cluster.append(
        {
            "schema_version": 2,
            "type": "order",
            "id": v2_fok_kill_id,
            "user_id": str(user_id),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "15",
            "time_in_force": "FOK",
            "gateway_received_at": (base + timedelta(seconds=1)).isoformat(),
        }
    )
    # Uncommitted live v2 IOC buy for 12 shares: fills 10 and cancels 2.
    cluster.append(
        {
            "schema_version": 2,
            "type": "order",
            "id": v2_ioc_partial_id,
            "user_id": str(user_id),
            "stock_id": str(stock_id),
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "LIMIT",
            "price": "100.00",
            "quantity": "12",
            "time_in_force": "IOC",
            "gateway_received_at": (base + timedelta(seconds=2)).isoformat(),
        }
    )

    monkeypatch.setattr(
        order_consumer_module, "AIOKafkaConsumer", ReplayableKafkaConsumer
    )
    ReplayableKafkaConsumer.cluster = cluster
    ReplayableKafkaConsumer.stop_at_offset = None
    cluster.committed_offset = 1

    producer = AsyncMock()
    engine = MatchingEngine(producer, MarketDataAnalytics(order_book_cache.redis))
    await OrderConsumer(matching_engine=engine).start()

    assert producer.send_and_wait.call_count == 2
    ev_fok = validate_market_data_event(
        orjson.loads(producer.send_and_wait.call_args_list[0].args[1])
    )
    assert ev_fok["trades"] == []
    assert ev_fok["order_updates"][0]["id"] == v2_fok_kill_id
    assert ev_fok["order_updates"][0]["status"] == "CANCELLED"
    assert ev_fok["order_updates"][0]["filled_quantity"] == "0"

    ev_ioc = validate_market_data_event(
        orjson.loads(producer.send_and_wait.call_args_list[1].args[1])
    )
    assert len(ev_ioc["trades"]) == 1
    assert ev_ioc["trades"][0]["quantity"] == "10"
    by_id = {u["id"]: u for u in ev_ioc["order_updates"]}
    assert by_id[v1_ioc_id]["status"] == "FILLED"
    assert by_id[v2_ioc_partial_id]["status"] == "CANCELLED"
    assert by_id[v2_ioc_partial_id]["filled_quantity"] == "10"

    book = engine.order_books[stock_id]
    assert not book.bid_levels
    assert not book.ask_levels
    _assert_book_invariants(book)
