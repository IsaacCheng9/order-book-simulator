from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import orjson
import pytest
from aiokafka.partitioner import DefaultPartitioner

from order_book_simulator.common.events import validate_market_data_event
from order_book_simulator.common.models import OrderSide, OrderType
from order_book_simulator.matching.matching_engine import (
    MAX_MARKET_DATA_MESSAGE_BYTES,
    MatchingEngine,
    _build_market_data_payloads,
)
from order_book_simulator.matching.order_book import OrderBook


def create_order(stock_id: UUID) -> dict[str, Any]:
    """Creates a test order with the specified stock ID."""
    return {
        "id": str(uuid4()),
        "stock_id": str(stock_id),
        "ticker": "TICKER",
        "price": Decimal(100),
        "quantity": Decimal(10),
        "side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "created_at": datetime.now(UTC),
    }


@pytest.mark.asyncio
async def test_creates_order_book_for_new_stock(matching_engine: MatchingEngine):
    """Tests that the engine creates a new order book when needed."""
    stock_id = uuid4()
    order = create_order(stock_id)
    await matching_engine.process_order(order)

    assert stock_id in matching_engine.order_books


@pytest.mark.asyncio
async def test_publishes_market_data_on_trade(
    matching_engine: MatchingEngine, mock_kafka_producer: AsyncMock
):
    """
    Tests that market data publishes carry the correct topic, snapshot,
    and trade payload after a resting order is matched.
    """
    stock_id = uuid4()

    # Add a sell order.
    sell_order = create_order(stock_id)
    sell_order["side"] = OrderSide.SELL
    await matching_engine.process_order(sell_order)
    # Add a matching buy order.
    buy_order = create_order(stock_id)
    await matching_engine.process_order(buy_order)

    calls = mock_kafka_producer.send_and_wait.call_args_list
    assert len(calls) == 2

    # First publish - sell rests on the book, no trades, no full book depth.
    first_topic, first_bytes = calls[0].args
    assert first_topic == "market-data"
    first_payload = validate_market_data_event(orjson.loads(first_bytes))
    assert first_payload["stock_id"] == str(stock_id)
    assert first_payload["ticker"] == "TICKER"
    assert "bids" not in first_payload
    assert "asks" not in first_payload
    assert first_payload["trades"] == []
    assert len(first_payload["order_updates"]) == 1

    # Second publish - buy lifts the offer, trade reported, no full book depth.
    second_topic, second_bytes = calls[1].args
    assert second_topic == "market-data"
    second_payload = validate_market_data_event(orjson.loads(second_bytes))
    assert second_payload["stock_id"] == str(stock_id)
    assert second_payload["ticker"] == "TICKER"
    assert "bids" not in second_payload
    assert "asks" not in second_payload
    assert len(second_payload["trades"]) == 1
    assert len(second_payload["order_updates"]) == 2
    trade = second_payload["trades"][0]
    assert UUID(trade["id"])
    assert trade["price"] == "100"
    assert trade["quantity"] == "10"
    assert trade["stock_id"] == str(stock_id)
    assert trade["buyer_order_id"] == str(buy_order["id"])
    assert trade["seller_order_id"] == str(sell_order["id"])
    assert "timestamp" in trade

    order_book = matching_engine.order_books[stock_id]
    deltas = order_book.delta_buffer.get_deltas_since(0)
    assert deltas is not None
    trade_deltas = [d for d in deltas if d.trade_id is not None]
    assert len(trade_deltas) == 1
    assert str(trade_deltas[0].trade_id) == trade["id"]


@pytest.mark.asyncio
async def test_cancel_order_success(
    matching_engine: MatchingEngine, mock_kafka_producer: AsyncMock
):
    """Tests successful order cancellation through the matching engine."""
    stock_id = uuid4()
    order = create_order(stock_id)

    # Add order first.
    await matching_engine.process_order(order)
    assert stock_id in matching_engine.order_books

    # Cancel it.
    cancel_msg = {
        "type": "cancel",
        "order_id": order["id"],
        "stock_id": str(stock_id),
        "ticker": "TICKER",
    }
    result = await matching_engine.cancel_order(cancel_msg)

    assert result["success"] is True
    # Should have published market data for both the order and the cancellation.
    assert mock_kafka_producer.send_and_wait.call_count == 2


@pytest.mark.asyncio
async def test_cancel_order_not_found(matching_engine: MatchingEngine):
    """Tests cancelling an order that doesn't exist."""
    stock_id = uuid4()

    # Create an order book by adding an order.
    order = create_order(stock_id)
    await matching_engine.process_order(order)

    # Try to cancel a different order.
    cancel_msg = {
        "type": "cancel",
        "order_id": str(uuid4()),  # Different order ID.
        "stock_id": str(stock_id),
        "ticker": "TICKER",
    }
    result = await matching_engine.cancel_order(cancel_msg)

    assert result["success"] is False
    assert result["reason"] == "Order not found"


@pytest.mark.asyncio
async def test_cancel_order_book_not_found(matching_engine: MatchingEngine):
    """Tests cancelling an order for a stock with no order book."""
    cancel_msg = {
        "type": "cancel",
        "order_id": str(uuid4()),
        "stock_id": str(uuid4()),  # No order book exists for this stock.
        "ticker": "TICKER",
    }
    result = await matching_engine.cancel_order(cancel_msg)

    assert result["success"] is False
    assert result["reason"] == "Order book not found"


@pytest.mark.asyncio
async def test_large_sweep_chunks_market_data_under_512_kib_in_fk_order(
    matching_engine: MatchingEngine, mock_kafka_producer: AsyncMock
):
    """Chunk a 1,600+ fill sweep below 512 KiB with order_updates before trades."""
    stock_id = uuid4()
    fill_count = 1_650
    book = OrderBook(stock_id, "TICKER")
    matching_engine.order_books[stock_id] = book

    # Seed resting sells directly so one market buy sweeps 1,650 orders.
    resting_ids: list[str] = []
    base_time = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    for index in range(fill_count):
        order_id = str(uuid4())
        resting_ids.append(order_id)
        book.add_order(
            {
                "id": order_id,
                "price": Decimal("100.00") + Decimal(index) * Decimal("0.01"),
                "quantity": Decimal(1),
                "side": OrderSide.SELL,
                "order_type": OrderType.LIMIT,
                "created_at": base_time,
            }
        )

    sweep_id = str(uuid4())
    await matching_engine.process_order(
        {
            "id": sweep_id,
            "stock_id": str(stock_id),
            "ticker": "TICKER",
            "price": None,
            "quantity": Decimal(fill_count),
            "side": OrderSide.BUY,
            "order_type": OrderType.MARKET,
            "gateway_received_at": base_time.isoformat(),
        }
    )

    calls = mock_kafka_producer.send_and_wait.call_args_list
    assert len(calls) >= 2

    all_updates: list[dict[str, Any]] = []
    all_trades: list[dict[str, Any]] = []
    seen_trade_chunk = False
    for call in calls:
        topic, raw_bytes = call.args
        assert topic == "market-data"
        assert call.kwargs == {"key": stock_id.bytes}
        assert len(raw_bytes) < MAX_MARKET_DATA_MESSAGE_BYTES
        assert len(raw_bytes) < 1_048_576

        payload = validate_market_data_event(orjson.loads(raw_bytes))
        assert "bids" not in payload
        assert "asks" not in payload
        updates = payload["order_updates"]
        trades = payload["trades"]
        if seen_trade_chunk:
            # Once trades begin, no later chunk may carry order_updates.
            assert updates == []
        if trades:
            seen_trade_chunk = True
        all_updates.extend(updates)
        all_trades.extend(trades)

    assert len(all_trades) == fill_count
    assert len(all_updates) == fill_count + 1
    assert {u["id"] for u in all_updates} == set(resting_ids) | {sweep_id}


def test_build_market_data_payloads_splits_strictly_below_budget():
    """Split chunks when adding an update or trade would hit exact max_message_bytes."""
    stock_id = uuid4()
    timestamp = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat()
    header = {
        "schema_version": 1,
        "stock_id": str(stock_id),
        "ticker": "TICKER",
        "timestamp": timestamp,
        "sequence_number": 7,
    }
    update_a = {"id": str(uuid4()), "status": "PENDING", "quantity": "10"}
    update_b = {"id": str(uuid4()), "status": "FILLED", "quantity": "10"}
    trade_a = {"id": str(uuid4()), "price": "100.00", "quantity": "10"}
    trade_b = {"id": str(uuid4()), "price": "100.50", "quantity": "5"}

    # Exact byte length of two updates packed into one payload.
    exact_updates_bytes = len(
        orjson.dumps({**header, "trades": [], "order_updates": [update_a, update_b]})
    )
    update_chunks = _build_market_data_payloads(
        stock_id=stock_id,
        ticker="TICKER",
        timestamp=timestamp,
        sequence_number=7,
        order_updates=[update_a, update_b],
        trades=[],
        max_message_bytes=exact_updates_bytes,
    )
    assert len(update_chunks) == 2
    assert all(len(chunk) < exact_updates_bytes for chunk in update_chunks)

    # Exact byte length of one update and one trade packed into one payload.
    exact_mixed_bytes = len(
        orjson.dumps({**header, "trades": [trade_a], "order_updates": [update_a]})
    )
    mixed_chunks = _build_market_data_payloads(
        stock_id=stock_id,
        ticker="TICKER",
        timestamp=timestamp,
        sequence_number=7,
        order_updates=[update_a],
        trades=[trade_a],
        max_message_bytes=exact_mixed_bytes,
    )
    assert len(mixed_chunks) == 2
    assert all(len(chunk) < exact_mixed_bytes for chunk in mixed_chunks)
    assert orjson.loads(mixed_chunks[0])["trades"] == []
    assert orjson.loads(mixed_chunks[1])["order_updates"] == []

    # Exact byte length of two trades packed into one payload.
    exact_trades_bytes = len(
        orjson.dumps({**header, "trades": [trade_a, trade_b], "order_updates": []})
    )
    trade_chunks = _build_market_data_payloads(
        stock_id=stock_id,
        ticker="TICKER",
        timestamp=timestamp,
        sequence_number=7,
        order_updates=[],
        trades=[trade_a, trade_b],
        max_message_bytes=exact_trades_bytes,
    )
    assert len(trade_chunks) == 2
    assert all(len(chunk) < exact_trades_bytes for chunk in trade_chunks)


@pytest.mark.asyncio
async def test_large_sweep_market_data_chunks_keyed_to_single_partition(
    matching_engine: MatchingEngine, mock_kafka_producer: AsyncMock
):
    """Route every chunk of a 1,650-fill sweep to one partition via stock_id."""
    stock_id = uuid4()
    fill_count = 1_650
    book = OrderBook(stock_id, "TICKER")
    matching_engine.order_books[stock_id] = book

    base_time = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)
    for index in range(fill_count):
        book.add_order(
            {
                "id": str(uuid4()),
                "price": Decimal("100.00") + Decimal(index) * Decimal("0.01"),
                "quantity": Decimal(1),
                "side": OrderSide.SELL,
                "order_type": OrderType.LIMIT,
                "created_at": base_time,
            }
        )

    await matching_engine.process_order(
        {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "TICKER",
            "price": None,
            "quantity": Decimal(fill_count),
            "side": OrderSide.BUY,
            "order_type": OrderType.MARKET,
            "gateway_received_at": base_time.isoformat(),
        }
    )

    calls = mock_kafka_producer.send_and_wait.call_args_list
    assert len(calls) >= 2

    all_partitions = list(range(8))
    routed_partitions = set()
    for call in calls:
        assert call.args[0] == "market-data"
        key = call.kwargs.get("key")
        assert key == stock_id.bytes
        partition = DefaultPartitioner.__call__(key, all_partitions, all_partitions)
        routed_partitions.add(partition)

    assert len(routed_partitions) == 1


def test_set_ownership_epoch_valid_and_none(matching_engine: MatchingEngine):
    """Update and clear _ownership_epoch for valid positive ints and None."""
    assert matching_engine._ownership_epoch is None

    matching_engine.set_ownership_epoch(1)
    assert matching_engine._ownership_epoch == 1

    matching_engine.set_ownership_epoch(42)
    assert matching_engine._ownership_epoch == 42

    matching_engine.set_ownership_epoch(None)
    assert matching_engine._ownership_epoch is None

    matching_engine.set_ownership_epoch(7)
    matching_engine.clear_fence_tokens()
    assert matching_engine._ownership_epoch is None


@pytest.mark.parametrize("invalid_epoch", [0, -1, True, False])
def test_set_ownership_epoch_rejects_invalid_values(
    matching_engine: MatchingEngine,
    invalid_epoch: int,
):
    """Reject non-positive and boolean epochs without mutating stored state."""
    matching_engine.set_ownership_epoch(5)

    with pytest.raises(
        ValueError,
        match="ownership epoch must be a positive integer or None",
    ):
        matching_engine.set_ownership_epoch(invalid_epoch)

    assert matching_engine._ownership_epoch == 5
