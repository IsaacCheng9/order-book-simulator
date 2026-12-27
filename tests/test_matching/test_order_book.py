from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from order_book_simulator.common.models import (
    OrderBookEntry,
    OrderSide,
    OrderType,
    PriceLevel,
)
from order_book_simulator.matching.order_book import OrderBook, OrderRejectionError


def create_order(
    price: Decimal | None = None,
    quantity: Decimal = Decimal("1.0"),
    side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.LIMIT,
) -> dict:
    """Creates an order dictionary for testing."""
    return {
        "id": uuid4(),
        "price": price,
        "quantity": quantity,
        "side": side,
        "order_type": order_type,
        "created_at": datetime.now(UTC),
    }


def test_add_buy_limit_order_to_empty_book(order_book: OrderBook) -> None:
    """Tests adding a buy limit order to an empty order book."""
    order = create_order(price=Decimal(100), quantity=Decimal(10))
    trades = order_book.add_order(order)

    assert not trades
    assert len(order_book.bid_levels) == 1
    assert order_book.bid_levels[Decimal(100)].quantity == Decimal(10)
    assert order_book.bid_levels[Decimal(100)].order_count == 1


def test_add_sell_limit_order_to_empty_book(order_book: OrderBook) -> None:
    """Tests adding a sell limit order to an empty order book."""
    order = create_order(price=Decimal(100), quantity=Decimal(10), side=OrderSide.SELL)
    trades = order_book.add_order(order)

    assert not trades
    assert len(order_book.ask_levels) == 1
    assert order_book.ask_levels[Decimal(100)].quantity == Decimal(10)
    assert order_book.ask_levels[Decimal(100)].order_count == 1


def test_matching_limit_orders(order_book: OrderBook) -> None:
    """Tests matching of limit orders at the same price level."""
    sell_order = create_order(
        price=Decimal(100),
        quantity=Decimal(10),
        side=OrderSide.SELL,
    )
    order_book.add_order(sell_order)

    buy_order = create_order(price=Decimal(100), quantity=Decimal(5))
    trades = order_book.add_order(buy_order)

    assert len(trades) == 1
    assert trades[0]["id"] is not None
    assert trades[0]["price"] == Decimal(100)
    assert trades[0]["quantity"] == Decimal(5)
    assert trades[0]["buyer_order_id"] == buy_order["id"]
    assert trades[0]["seller_order_id"] == sell_order["id"]

    deltas = order_book.delta_buffer.get_deltas_since(0)
    assert deltas is not None
    trade_deltas = [d for d in deltas if d.trade_id is not None]
    assert len(trade_deltas) == 1
    assert trade_deltas[0].trade_id == trades[0]["id"]

    assert len(order_book.ask_levels) == 1
    assert order_book.ask_levels[Decimal(100)].quantity == Decimal(5)


def test_price_time_priority_matching(order_book: OrderBook) -> None:
    """Tests that orders match according to price-time priority."""
    # Add two sell orders at different prices
    first_sell = create_order(
        price=Decimal(100),
        quantity=Decimal(5),
        side=OrderSide.SELL,
    )
    second_sell = create_order(
        price=Decimal(101),
        quantity=Decimal(5),
        side=OrderSide.SELL,
    )
    order_book.add_order(first_sell)
    order_book.add_order(second_sell)

    # Add a buy order that could match either sell.
    buy_order = create_order(price=Decimal(101), quantity=Decimal(5))
    trades = order_book.add_order(buy_order)

    assert len(trades) == 1
    # Should match the better price.
    assert trades[0]["price"] == Decimal(100)
    # Shouild match the first order.
    assert trades[0]["seller_order_id"] == first_sell["id"]


def test_market_order_matching(order_book: OrderBook) -> None:
    """Tests matching of market orders against limit orders."""
    sell_order = create_order(
        price=Decimal(100),
        quantity=Decimal(10),
        side=OrderSide.SELL,
    )
    order_book.add_order(sell_order)

    market_buy = create_order(
        price=None,
        quantity=Decimal(5),
        order_type=OrderType.MARKET,
    )
    trades = order_book.add_order(market_buy)

    assert len(trades) == 1
    assert trades[0]["price"] == Decimal(100)
    assert trades[0]["quantity"] == Decimal(5)


def test_multiple_trades_from_single_order(order_book: OrderBook) -> None:
    """Tests an order matching against multiple resting orders."""
    # Add two sell orders at different prices.
    first_sell = create_order(
        price=Decimal(100),
        quantity=Decimal(5),
        side=OrderSide.SELL,
    )
    second_sell = create_order(
        price=Decimal(101),
        quantity=Decimal(5),
        side=OrderSide.SELL,
    )
    order_book.add_order(first_sell)
    order_book.add_order(second_sell)

    # Add a large buy order that should match both sells.
    buy_order = create_order(price=Decimal(101), quantity=Decimal(10))
    trades = order_book.add_order(buy_order)

    assert len(trades) == 2
    assert trades[0]["price"] == Decimal(100)
    assert trades[1]["price"] == Decimal(101)
    # The book should be empty.
    assert not order_book.ask_levels


def test_market_order_with_price_raises_error(order_book: OrderBook) -> None:
    """Tests that market orders with a price specified raise an error."""
    sell_order = create_order(
        price=Decimal(100),
        quantity=Decimal(10),
        side=OrderSide.SELL,
    )
    order_book.add_order(sell_order)
    market_buy = create_order(
        price=Decimal(100),
        quantity=Decimal(5),
        order_type=OrderType.MARKET,
    )

    # Prices shouldn't be provided for market orders.
    with pytest.raises(ValueError, match="Market orders should not have a price"):
        order_book.add_order(market_buy)


def test_market_order_with_price_raises_on_empty_book(order_book: OrderBook) -> None:
    """Tests that invalid market orders are rejected before liquidity checks."""
    market_buy = create_order(
        price=Decimal(100),
        quantity=Decimal(5),
        order_type=OrderType.MARKET,
    )

    with pytest.raises(ValueError, match="Market orders should not have a price"):
        order_book.add_order(market_buy)


def test_stop_order_raises_error(order_book: OrderBook) -> None:
    """Tests that unsupported stop orders are rejected."""
    stop_order = create_order(
        price=Decimal(100),
        quantity=Decimal(5),
        order_type=OrderType.STOP,
    )

    with pytest.raises(ValueError, match="STOP orders are not supported"):
        order_book.add_order(stop_order)


def test_limit_order_without_price_raises_error(order_book: OrderBook) -> None:
    """Tests that limit orders must provide a price."""
    order = create_order(price=None, quantity=Decimal(5))

    with pytest.raises(ValueError, match="Limit orders must have a price"):
        order_book.add_order(order)


@pytest.mark.parametrize("price", [Decimal(0), Decimal(-1)])
def test_limit_order_with_non_positive_price_raises_error(
    order_book: OrderBook,
    price: Decimal,
) -> None:
    """Tests that limit order prices must be positive."""
    order = create_order(price=price, quantity=Decimal(5))

    with pytest.raises(ValueError, match="Limit order price must be positive"):
        order_book.add_order(order)


@pytest.mark.parametrize("quantity", [Decimal(0), Decimal(-1)])
def test_order_with_non_positive_quantity_raises_error(
    order_book: OrderBook,
    quantity: Decimal,
) -> None:
    """Tests that orders must have a positive quantity."""
    order = create_order(price=Decimal(100), quantity=quantity)

    with pytest.raises(ValueError, match="Order quantity must be positive"):
        order_book.add_order(order)


def test_cancel_order_success(order_book: OrderBook) -> None:
    """Tests successful order cancellation."""
    order = create_order(price=Decimal(100), quantity=Decimal(10))
    order_book.add_order(order)

    assert order["id"] in order_book.order_id_to_order
    assert Decimal(100) in order_book.bid_levels

    success = order_book.cancel_order(order["id"])

    assert success is True
    assert order["id"] not in order_book.order_id_to_order


def test_cancel_order_not_found(order_book: OrderBook) -> None:
    """Tests cancelling a non-existent order."""
    success = order_book.cancel_order(uuid4())
    assert success is False


def test_cancel_order_removes_empty_price_level(order_book: OrderBook) -> None:
    """Tests that empty price levels are removed after cancellation."""
    order = create_order(price=Decimal(100), quantity=Decimal(10))
    order_book.add_order(order)

    assert Decimal(100) in order_book.bid_levels

    order_book.cancel_order(order["id"])

    assert Decimal(100) not in order_book.bid_levels


def test_cancel_order_preserves_other_orders_at_same_price(
    order_book: OrderBook,
) -> None:
    """Tests that cancelling one order doesn't affect others at the same price."""
    order1 = create_order(price=Decimal(100), quantity=Decimal(10))
    order2 = create_order(price=Decimal(100), quantity=Decimal(5))
    order_book.add_order(order1)
    order_book.add_order(order2)

    assert order_book.bid_levels[Decimal(100)].quantity == Decimal(15)

    order_book.cancel_order(order1["id"])

    assert Decimal(100) in order_book.bid_levels
    assert order_book.bid_levels[Decimal(100)].quantity == Decimal(5)
    assert order2["id"] in order_book.order_id_to_order


def test_cancel_sell_order(order_book: OrderBook) -> None:
    """Tests cancelling a sell order."""
    order = create_order(price=Decimal(100), quantity=Decimal(10), side=OrderSide.SELL)
    order_book.add_order(order)

    assert Decimal(100) in order_book.ask_levels

    success = order_book.cancel_order(order["id"])

    assert success is True
    assert Decimal(100) not in order_book.ask_levels
    assert order["id"] not in order_book.order_id_to_order


def test_duplicate_order_id_is_idempotent_noop(order_book: OrderBook) -> None:
    """Ignore repeated internal order IDs without re-executing or mutating."""
    sell = create_order(price=Decimal(100), quantity=Decimal(10), side=OrderSide.SELL)
    order_book.add_order(sell)

    buy = create_order(price=Decimal(100), quantity=Decimal(5), side=OrderSide.BUY)
    first_trades = order_book.add_order(dict(buy))
    seq_after_first = order_book.delta_buffer.current_sequence

    # Redeliver same ID as both UUID and str.
    repeat_uuid = order_book.add_order(dict(buy))
    repeat_str = order_book.add_order({**buy, "id": str(buy["id"])})

    assert len(first_trades) == 1
    assert repeat_uuid == []
    assert repeat_str == []
    assert order_book.last_deltas == []
    assert order_book.delta_buffer.current_sequence == seq_after_first
    assert order_book.ask_levels[Decimal(100)].quantity == Decimal(5)


def test_matching_is_deterministic_across_fresh_books() -> None:
    """Produce identical fill IDs, timestamps, and deltas across two runs."""
    stock_id = uuid4()
    t1 = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 21, 12, 0, 1, tzinfo=UTC)
    sell_id = uuid4()
    buy_id = uuid4()

    results = []
    for _ in range(2):
        book = OrderBook(stock_id=stock_id, ticker="AAPL")
        book.add_order(
            {
                "id": str(sell_id),
                "price": Decimal("100.00"),
                "quantity": Decimal(10),
                "side": OrderSide.SELL,
                "order_type": OrderType.LIMIT,
                "created_at": t1,
            }
        )
        trades = book.add_order(
            {
                "id": buy_id,
                "price": Decimal("100.00"),
                "quantity": Decimal(6),
                "side": OrderSide.BUY,
                "order_type": OrderType.LIMIT,
                "created_at": t2,
            }
        )
        results.append((trades, book.delta_buffer.get_deltas_since(0)))

    assert results[0] == results[1]


def test_cancel_order_accepts_str_and_uuid_interchangeably(
    order_book: OrderBook,
) -> None:
    """Normalise order IDs so str cancellations match UUID resting orders."""
    order = create_order(price=Decimal(100), quantity=Decimal(10))
    order_book.add_order(order)

    assert order_book.cancel_order(str(order["id"])) is True
    assert order["id"] not in order_book.order_id_to_order


def test_bounded_processed_order_ids_keeps_active_and_evicts_oldest_terminal() -> None:
    """Retain active resting orders indefinitely while bounding terminal IDs."""
    book = OrderBook(stock_id=uuid4(), ticker="TEST", max_recent_order_ids=3)

    # Active resting order must stay tracked even after many terminal orders.
    resting_bid = create_order(price=Decimal(90), quantity=Decimal(10))
    book.add_order(resting_bid)

    terminal_ids = []
    for _ in range(5):
        sell = create_order(
            price=Decimal(100), quantity=Decimal(5), side=OrderSide.SELL
        )
        book.add_order(sell)
        assert book.cancel_order(sell["id"]) is True
        terminal_ids.append(sell["id"])

    assert resting_bid["id"] in book.processed_order_ids
    # Only the 3 most recent terminal orders remain; the oldest 2 were evicted.
    assert terminal_ids[0] not in book.processed_order_ids
    assert terminal_ids[1] not in book.processed_order_ids
    for recent_id in terminal_ids[2:]:
        assert recent_id in book.processed_order_ids
    assert len(book.processed_order_ids) == 4


def test_bounded_processed_order_ids_tracks_completed_resting_and_market_orders() -> (
    None
):
    """Move fully filled resting orders and market orders into the FIFO window."""
    book = OrderBook(stock_id=uuid4(), ticker="TEST", max_recent_order_ids=2)

    sell = create_order(price=Decimal(100), quantity=Decimal(5), side=OrderSide.SELL)
    book.add_order(sell)
    market_buy = create_order(
        price=None, quantity=Decimal(5), order_type=OrderType.MARKET
    )
    book.add_order(market_buy)

    assert sell["id"] not in book.order_id_to_order
    assert sell["id"] in book.processed_order_ids
    assert market_buy["id"] in book.processed_order_ids

    # One more terminal order evicts the earliest terminal order (sell) in FIFO order.
    empty_market = create_order(
        price=None, quantity=Decimal(1), order_type=OrderType.MARKET
    )
    book.add_order(empty_market)

    assert sell["id"] not in book.processed_order_ids
    assert market_buy["id"] in book.processed_order_ids
    assert empty_market["id"] in book.processed_order_ids
    assert len(book.processed_order_ids) == 2


def test_order_book_rejects_negative_max_recent_order_ids() -> None:
    """Reject negative max_recent_order_ids bounds on OrderBook creation."""
    with pytest.raises(ValueError, match="non-negative"):
        OrderBook(stock_id=uuid4(), ticker="TEST", max_recent_order_ids=-1)


def test_bounded_processed_order_ids_zero_retains_only_active_orders() -> None:
    """Track active orders without retaining terminal IDs when bound is 0."""
    book = OrderBook(stock_id=uuid4(), ticker="TEST", max_recent_order_ids=0)

    resting_bid = create_order(price=Decimal(90), quantity=Decimal(10))
    book.add_order(resting_bid)

    cancelled_sell = create_order(
        price=Decimal(100), quantity=Decimal(5), side=OrderSide.SELL
    )
    book.add_order(cancelled_sell)
    assert book.cancel_order(cancelled_sell["id"]) is True

    market_buy = create_order(
        price=None, quantity=Decimal(1), order_type=OrderType.MARKET
    )
    book.add_order(market_buy)

    assert resting_bid["id"] in book.processed_order_ids
    assert cancelled_sell["id"] not in book.processed_order_ids
    assert market_buy["id"] not in book.processed_order_ids
    assert len(book.processed_order_ids) == 1


@pytest.mark.parametrize(
    "field,raw_value",
    [
        ("price", "100.000000000"),
        ("quantity", "10.000000000"),
        ("price", "10." + "0" * 66_000),
        ("quantity", "10." + "0" * 66_000),
    ],
)
def test_order_book_rejects_over_padded_decimals_deterministically(
    order_book: OrderBook,
    field: str,
    raw_value: str,
) -> None:
    """Reject over-padded decimals past 8 fractional places as OrderRejectionError."""
    order: dict[str, object] = {
        "id": uuid4(),
        "price": "100.00",
        "quantity": "10",
        "side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "created_at": datetime.now(UTC),
    }
    order[field] = raw_value

    with pytest.raises(OrderRejectionError, match="exponent out of range"):
        order_book.add_order(order)

    assert not order_book.bid_levels
    assert not order_book.ask_levels
    assert order_book.delta_buffer.current_sequence == 0


def test_incremental_price_level_and_book_depths_across_lifecycle(
    order_book: OrderBook,
) -> None:
    """Maintain PriceLevel.total_quantity, book depths, and top-of-book in O(1)."""
    assert order_book.best_bid is None
    assert order_book.best_ask is None
    assert order_book.total_bid_depth == Decimal(0)
    assert order_book.total_ask_depth == Decimal(0)

    # Add resting bids across two levels (two orders at 100.00, one at 99.50).
    bid1 = create_order(price=Decimal("100.00"), quantity=Decimal("10.5"))
    bid2 = create_order(price=Decimal("100.00"), quantity=Decimal("4.5"))
    bid3 = create_order(price=Decimal("99.50"), quantity=Decimal(20))
    order_book.add_order(bid1)
    order_book.add_order(bid2)
    order_book.add_order(bid3)

    assert order_book.best_bid == Decimal("100.00")
    assert order_book.bid_levels[Decimal("100.00")].total_quantity == Decimal("15.0")
    assert order_book.bid_levels[Decimal("100.00")].quantity == Decimal("15.0")
    assert order_book.total_bid_depth == Decimal("35.0")

    # Add resting asks across two levels.
    ask1 = create_order(
        price=Decimal("101.00"), quantity=Decimal(8), side=OrderSide.SELL
    )
    ask2 = create_order(
        price=Decimal("102.00"), quantity=Decimal(12), side=OrderSide.SELL
    )
    order_book.add_order(ask1)
    order_book.add_order(ask2)

    assert order_book.best_ask == Decimal("101.00")
    assert order_book.total_ask_depth == Decimal(20)

    # Partial fill against bid1 (matches 6 of 10.5).
    partial_sell = create_order(
        price=Decimal("100.00"), quantity=Decimal(6), side=OrderSide.SELL
    )
    order_book.add_order(partial_sell)
    assert order_book.bid_levels[Decimal("100.00")].total_quantity == Decimal("9.0")
    assert order_book.total_bid_depth == Decimal("29.0")
    assert order_book.best_bid == Decimal("100.00")

    # Full sweep of 100.00 bid level plus partial fill into 99.50 (matches 9 + 5).
    sweep_sell = create_order(
        price=Decimal("99.50"), quantity=Decimal(14), side=OrderSide.SELL
    )
    order_book.add_order(sweep_sell)
    assert Decimal("100.00") not in order_book.bid_levels
    assert order_book.best_bid == Decimal("99.50")
    assert order_book.bid_levels[Decimal("99.50")].total_quantity == Decimal(15)
    assert order_book.total_bid_depth == Decimal("15.0")

    # Cancel remaining bid and all asks; depths reset cleanly to exact Decimal(0).
    assert order_book.cancel_order(bid3["id"]) is True
    assert order_book.best_bid is None
    assert order_book.total_bid_depth == Decimal(0)
    assert str(order_book.total_bid_depth) == "0"

    assert order_book.cancel_order(ask1["id"]) is True
    assert order_book.best_ask == Decimal("102.00")
    assert order_book.total_ask_depth == Decimal(12)

    assert order_book.cancel_order(ask2["id"]) is True
    assert order_book.best_ask is None
    assert order_book.total_ask_depth == Decimal(0)
    assert str(order_book.total_ask_depth) == "0"


def test_price_level_post_init_computes_total_quantity_for_existing_orders() -> None:
    """Compute total_quantity in __post_init__ when orders dict is pre-populated."""
    entry1 = OrderBookEntry(
        id=uuid4(),
        order_type=OrderType.LIMIT,
        side=OrderSide.BUY,
        quantity=Decimal("3.25"),
        price=Decimal("50.00"),
        entry_time=1,
    )
    entry2 = OrderBookEntry(
        id=uuid4(),
        order_type=OrderType.LIMIT,
        side=OrderSide.BUY,
        quantity=Decimal("6.75"),
        price=Decimal("50.00"),
        entry_time=2,
    )
    level = PriceLevel(
        price=Decimal("50.00"),
        orders={entry1.id: entry1, entry2.id: entry2},
    )
    assert level.total_quantity == Decimal("10.00")
    assert level.quantity == Decimal("10.00")


def test_price_level_add_order_overwriting_existing_id_updates_total_quantity() -> None:
    """Replace an existing order ID without double-counting total_quantity."""
    shared_id = uuid4()
    other_id = uuid4()
    level = PriceLevel(price=Decimal("100.00"))

    level.add_order(
        OrderBookEntry(
            id=shared_id,
            order_type=OrderType.LIMIT,
            side=OrderSide.BUY,
            quantity=Decimal("10.00"),
            price=Decimal("100.00"),
            entry_time=1,
        )
    )
    level.add_order(
        OrderBookEntry(
            id=other_id,
            order_type=OrderType.LIMIT,
            side=OrderSide.BUY,
            quantity=Decimal("5.00"),
            price=Decimal("100.00"),
            entry_time=2,
        )
    )
    assert level.total_quantity == Decimal("15.00")
    assert level.order_count == 2

    # Overwriting shared_id with a smaller quantity replaces its contribution.
    level.add_order(
        OrderBookEntry(
            id=shared_id,
            order_type=OrderType.LIMIT,
            side=OrderSide.BUY,
            quantity=Decimal("3.50"),
            price=Decimal("100.00"),
            entry_time=3,
        )
    )
    assert level.total_quantity == Decimal("8.50")
    assert level.quantity == Decimal("8.50")
    assert level.order_count == 2

    # Overwriting with a larger quantity still keeps exact resting total.
    level.add_order(
        OrderBookEntry(
            id=shared_id,
            order_type=OrderType.LIMIT,
            side=OrderSide.BUY,
            quantity=Decimal("12.25"),
            price=Decimal("100.00"),
            entry_time=4,
        )
    )
    assert level.total_quantity == Decimal("17.25")
    assert level.order_count == 2
