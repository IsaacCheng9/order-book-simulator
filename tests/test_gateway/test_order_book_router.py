import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from order_book_simulator.common.events import validate_numeric_20_8
from order_book_simulator.common.models import OrderSide, OrderType, TimeInForce
from order_book_simulator.database.db_models import Stock as DbStock
from order_book_simulator.gateway import validation as validation_module
from order_book_simulator.gateway.app_state import CachedStock, app_state
from order_book_simulator.gateway.routers import order_book_router as router_module


def test_get_all_order_books_with_orders(test_client, matching_engine):
    """Tests getting all order books with existing orders."""
    # Create orders for two different stocks
    stock_ids = [uuid4(), uuid4()]
    for stock_id in stock_ids:
        order = {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "TICKER",
            "price": "100.00",
            "quantity": "10.00",
            "side": OrderSide.BUY.value,
            "order_type": OrderType.LIMIT.value,
            "created_at": datetime.now(UTC),
        }
        asyncio.run(matching_engine.process_order(order))

    # Get all order books
    response = test_client.get("/v1/order-book/collection")
    assert response.status_code == 200

    data = response.json()
    assert "timestamp" in data
    assert "order_books" in data
    assert len(data["order_books"]) == 2

    # Verify order books are sorted by stock ID
    received_ids = list(data["order_books"].keys())
    assert received_ids == sorted(received_ids)

    # Check each order book has the expected structure
    for stock_id in stock_ids:
        stock_id_str = str(stock_id)
        assert stock_id_str in data["order_books"]
        order_book = data["order_books"][stock_id_str]
        assert "bids" in order_book
        assert "asks" in order_book
        assert "trades" not in order_book
        assert len(order_book["bids"]) == 1  # Should have our buy order.
        assert len(order_book["asks"]) == 0  # No sell orders.


def test_get_order_book_for_nonexistent_stock(test_client):
    """Tests getting an order book for a stock that doesn't exist in the database."""
    response = test_client.get("/v1/order-book/non_existent_stock")
    # Should fail because the stock doesn't exist in the database.
    assert response.status_code == 404


def test_get_all_order_books_empty(test_client):
    """Tests getting all order books when none exist."""
    response = test_client.get("/v1/order-book/collection")
    assert response.status_code == 200
    data = response.json()
    assert "timestamp" in data
    assert "order_books" in data
    assert len(data["order_books"]) == 0


def test_cancel_order_derives_canonical_routing_from_stock(test_client, monkeypatch):
    """Routes cancellations using canonical stock.id and stock.ticker."""
    stock = SimpleNamespace(id=uuid4(), ticker="AAPL")
    order_id = uuid4()
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    async def mock_get_stock(ticker, db):
        assert ticker == "aapl"
        return stock

    monkeypatch.setattr(router_module, "get_stock_by_ticker", mock_get_stock)

    response = test_client.delete(
        f"/v1/order-book/orders/{order_id}",
        params={"ticker": "aapl"},
    )

    assert response.status_code == 200
    producer.cancel_order.assert_awaited_once_with(order_id, stock.id, "AAPL")


def test_cancel_order_rejects_mismatched_stock_id(test_client, monkeypatch):
    """Rejects cancellations when client stock_id disagrees with ticker."""
    stock = SimpleNamespace(id=uuid4(), ticker="AAPL")
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    async def mock_get_stock(ticker, db):
        return stock

    monkeypatch.setattr(router_module, "get_stock_by_ticker", mock_get_stock)

    response = test_client.delete(
        f"/v1/order-book/orders/{uuid4()}",
        params={"ticker": "AAPL", "stock_id": str(uuid4())},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "stock_id does not match ticker AAPL"
    producer.cancel_order.assert_not_awaited()


def test_cancel_order_rejects_unknown_ticker(test_client, monkeypatch):
    """Returns 404 when cancelling an order for an unknown ticker."""
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    async def mock_get_stock(ticker, db):
        return None

    monkeypatch.setattr(router_module, "get_stock_by_ticker", mock_get_stock)

    response = test_client.delete(
        f"/v1/order-book/orders/{uuid4()}",
        params={"ticker": "NOPE"},
    )

    assert response.status_code == 404
    producer.cancel_order.assert_not_awaited()


@pytest.mark.parametrize(
    "field_name,value",
    [
        ("ticker", "AA\x00PL"),
        ("time_in_force", "GTC\x00"),
        ("client_order_id", "ord-\x00-1"),
    ],
)
def test_create_order_rejects_nul_bytes_with_422(
    test_client, monkeypatch, field_name: str, value: str
):
    """Return HTTP 422 when string fields contain NUL bytes."""
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    payload = {
        "user_id": str(uuid4()),
        "ticker": "AAPL",
        "type": OrderType.LIMIT.value,
        "side": OrderSide.BUY.value,
        "price": "100.00",
        "quantity": "10",
        field_name: value,
    }
    response = test_client.post("/v1/order-book", json=payload)

    assert response.status_code == 422
    producer.send_order.assert_not_awaited()


def test_create_order_canonicalises_price_and_quantity_before_kafka(
    test_client, monkeypatch
):
    """Canonicalise high-scale Decimals so Kafka records match OrderBook."""
    stock = SimpleNamespace(
        id=uuid4(),
        ticker="AAPL",
        min_order_size=Decimal(1),
        max_order_size=Decimal(1000),
        price_precision=2,
    )
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    async def mock_get_stock(ticker, db):
        return stock

    monkeypatch.setattr(validation_module, "get_stock_by_ticker", mock_get_stock)

    response = test_client.post(
        "/v1/order-book",
        json={
            "user_id": str(uuid4()),
            "ticker": "AAPL",
            "type": OrderType.LIMIT.value,
            "side": OrderSide.BUY.value,
            "price": "100.000000000",
            "quantity": "10.000000000",
        },
    )

    assert response.status_code == 200
    producer.send_order.assert_awaited_once()
    sent_record = producer.send_order.call_args.args[0]
    assert str(sent_record["price"]) == "100.00"
    assert str(sent_record["quantity"]) == "10"
    # Verify the published strings satisfy the matching engine contract.
    assert validate_numeric_20_8(str(sent_record["price"]), "price") == Decimal(
        "100.00"
    )
    assert validate_numeric_20_8(str(sent_record["quantity"]), "quantity") == Decimal(
        10
    )


def test_get_order_book_skips_trade_lookup_when_snapshot_missing(
    test_client, monkeypatch
):
    """Avoid reading trades from Redis when the order book snapshot is missing."""
    stock = SimpleNamespace(id=uuid4(), ticker="AAPL")

    async def mock_get_stock(ticker, db):
        return stock

    monkeypatch.setattr(router_module, "get_stock_by_ticker", mock_get_stock)
    get_trades_mock = AsyncMock()
    monkeypatch.setattr(router_module.order_book_cache, "get_trades", get_trades_mock)

    response = test_client.get("/v1/order-book/AAPL")

    assert response.status_code == 404
    get_trades_mock.assert_not_awaited()


def test_create_order_releases_db_session_before_kafka_send_and_caches_stock(
    test_client, db_session, monkeypatch
):
    """Release DB before producer.send_order and reuse cached stock across calls."""
    events: list[str] = []
    stock = SimpleNamespace(
        id=uuid4(),
        ticker="AAPL",
        min_order_size=Decimal(1),
        max_order_size=Decimal(1000),
        price_precision=2,
    )
    db_lookups = 0

    async def mock_get_stock(ticker, db):
        nonlocal db_lookups
        del db
        db_lookups += 1
        events.append(f"db_lookup:{ticker}")
        return stock

    async def spy_close() -> None:
        events.append("db_close")

    def fail_on_begin() -> None:
        raise AssertionError("create_order must not open db.begin() across Kafka")

    producer = AsyncMock()

    async def spy_send_order(record) -> None:
        del record
        events.append("kafka_send")

    producer.send_order = AsyncMock(side_effect=spy_send_order)
    monkeypatch.setattr(app_state, "producer", producer)
    monkeypatch.setattr(validation_module, "get_stock_by_ticker", mock_get_stock)
    monkeypatch.setattr(db_session, "close", spy_close)
    monkeypatch.setattr(db_session, "begin", fail_on_begin)

    payload = {
        "user_id": str(uuid4()),
        "ticker": "AAPL",
        "type": OrderType.LIMIT.value,
        "side": OrderSide.BUY.value,
        "price": "100.00",
        "quantity": "10",
    }

    # First request: cache miss populates stock cache and closes DB before Kafka.
    resp1 = test_client.post("/v1/order-book", json=payload)
    assert resp1.status_code == 200
    assert events == ["db_lookup:AAPL", "db_close", "kafka_send"]

    # Second request: cache hit avoids PostgreSQL lookup entirely.
    events.clear()
    resp2 = test_client.post("/v1/order-book", json=payload)
    assert resp2.status_code == 200
    assert events == ["db_close", "kafka_send"]
    assert db_lookups == 1

    # Cache invalidation forces a fresh DB lookup on the next request.
    app_state.invalidate_stock_cache("aapl")
    events.clear()
    resp3 = test_client.post("/v1/order-book", json=payload)
    assert resp3.status_code == 200
    assert events == ["db_lookup:AAPL", "db_close", "kafka_send"]
    assert db_lookups == 2


def test_app_state_caches_detached_copy_of_orm_stock():
    """Convert SQLAlchemy Stock ORM rows into detached CachedStock instances."""
    orm_stock = DbStock(
        id=uuid4(),
        ticker="MSFT",
        company_name="Microsoft Corporation",
        min_order_size=Decimal(1),
        max_order_size=Decimal(1_000_000),
        price_precision=4,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    cached = app_state.cache_stock(orm_stock)
    assert isinstance(cached, CachedStock)
    assert cached.id == orm_stock.id
    assert cached.ticker == "MSFT"
    assert cached.price_precision == 4
    assert app_state.get_cached_stock("msft") == cached


def test_create_order_defaults_and_forwards_time_in_force(test_client, monkeypatch):
    """Default time_in_force to GTC, forward valid TIFs, and reject invalid ones."""
    stock = SimpleNamespace(
        id=uuid4(),
        ticker="AAPL",
        min_order_size=Decimal(1),
        max_order_size=Decimal(1000),
        price_precision=2,
    )
    producer = AsyncMock()
    monkeypatch.setattr(app_state, "producer", producer)

    async def mock_get_stock(ticker, db):
        del ticker, db
        return stock

    monkeypatch.setattr(validation_module, "get_stock_by_ticker", mock_get_stock)

    base_payload = {
        "user_id": str(uuid4()),
        "ticker": "AAPL",
        "type": OrderType.LIMIT.value,
        "side": OrderSide.BUY.value,
        "price": "100.00",
        "quantity": "10",
    }

    # Omitted and explicit null time_in_force both default to GTC.
    resp_default = test_client.post("/v1/order-book", json=base_payload)
    assert resp_default.status_code == 200
    assert resp_default.json()["time_in_force"] == TimeInForce.GTC.value
    assert producer.send_order.call_args.args[0]["time_in_force"] is TimeInForce.GTC

    resp_null = test_client.post(
        "/v1/order-book",
        json={**base_payload, "time_in_force": None},
    )
    assert resp_null.status_code == 200
    assert resp_null.json()["time_in_force"] == TimeInForce.GTC.value
    assert producer.send_order.call_args.args[0]["time_in_force"] is TimeInForce.GTC

    # Explicit IOC / FOK / DAY are forwarded cleanly.
    for tif in (TimeInForce.DAY, TimeInForce.IOC, TimeInForce.FOK):
        resp = test_client.post(
            "/v1/order-book",
            json={**base_payload, "time_in_force": tif.value},
        )
        assert resp.status_code == 200
        assert resp.json()["time_in_force"] == tif.value
        assert producer.send_order.call_args.args[0]["time_in_force"] is tif

    # Unknown time_in_force fails Pydantic validation with 422.
    bad_resp = test_client.post(
        "/v1/order-book",
        json={**base_payload, "time_in_force": "GTD"},
    )
    assert bad_resp.status_code == 422
