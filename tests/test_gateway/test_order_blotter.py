from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.testclient import TestClient

from order_book_simulator.common.models import (
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from order_book_simulator.database.connection import get_db
from order_book_simulator.database.db_models import Base, Order, Stock
from order_book_simulator.gateway.app import app


@pytest_asyncio.fixture
async def blotter_db() -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], dict[str, UUID]]
]:
    """Create an in-memory SQLite database seeded with stocks and orders."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    aapl_id = uuid4()
    msft_id = uuid4()
    user_a = uuid4()
    user_b = uuid4()
    o1_id = uuid4()
    o2_id = uuid4()
    o3_id = uuid4()
    o4_id = uuid4()
    base_time = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)

    async with session_factory() as session, session.begin():
        session.add_all(
            [
                Stock(
                    id=aapl_id,
                    ticker="AAPL",
                    company_name="Apple Inc.",
                    min_order_size=Decimal(1),
                    max_order_size=Decimal(1_000_000),
                    price_precision=2,
                    created_at=base_time,
                    updated_at=base_time,
                ),
                Stock(
                    id=msft_id,
                    ticker="MSFT",
                    company_name="Microsoft Corporation",
                    min_order_size=Decimal(1),
                    max_order_size=Decimal(1_000_000),
                    price_precision=2,
                    created_at=base_time,
                    updated_at=base_time,
                ),
                Order(
                    id=o1_id,
                    user_id=user_a,
                    stock_id=aapl_id,
                    type=OrderType.LIMIT,
                    side=OrderSide.BUY,
                    status=OrderStatus.PENDING,
                    price=Decimal("100.00"),
                    quantity=Decimal(10),
                    filled_quantity=Decimal(0),
                    total_fee=Decimal(0),
                    time_in_force=TimeInForce.GTC.value,
                    client_order_id="cid-1",
                    rejection_reason=None,
                    created_at=base_time,
                    updated_at=base_time,
                ),
                Order(
                    id=o2_id,
                    user_id=user_a,
                    stock_id=msft_id,
                    type=OrderType.LIMIT,
                    side=OrderSide.SELL,
                    status=OrderStatus.FILLED,
                    price=Decimal("250.50"),
                    quantity=Decimal(5),
                    filled_quantity=Decimal(5),
                    total_fee=Decimal(0),
                    time_in_force=TimeInForce.IOC.value,
                    client_order_id="cid-2",
                    rejection_reason=None,
                    created_at=base_time + timedelta(seconds=1),
                    updated_at=base_time + timedelta(seconds=1),
                ),
                Order(
                    id=o3_id,
                    user_id=user_b,
                    stock_id=aapl_id,
                    type=OrderType.STOP,
                    side=OrderSide.BUY,
                    status=OrderStatus.REJECTED,
                    price=Decimal("101.00"),
                    quantity=Decimal(20),
                    filled_quantity=Decimal(0),
                    total_fee=Decimal(0),
                    time_in_force=TimeInForce.DAY.value,
                    client_order_id="cid-3",
                    rejection_reason="STOP orders are not supported.",
                    created_at=base_time + timedelta(seconds=2),
                    updated_at=base_time + timedelta(seconds=2),
                ),
                Order(
                    id=o4_id,
                    user_id=user_b,
                    stock_id=aapl_id,
                    type=OrderType.MARKET,
                    side=OrderSide.SELL,
                    status=OrderStatus.CANCELLED,
                    price=None,
                    quantity=Decimal(8),
                    filled_quantity=Decimal(3),
                    total_fee=Decimal(0),
                    time_in_force=TimeInForce.FOK.value,
                    client_order_id=None,
                    rejection_reason=None,
                    created_at=base_time + timedelta(seconds=3),
                    updated_at=base_time + timedelta(seconds=3),
                ),
            ]
        )

    ids = {
        "aapl_id": aapl_id,
        "msft_id": msft_id,
        "user_a": user_a,
        "user_b": user_b,
        "o1_id": o1_id,
        "o2_id": o2_id,
        "o3_id": o3_id,
        "o4_id": o4_id,
    }
    try:
        yield session_factory, ids
    finally:
        await engine.dispose()


@pytest.fixture
def blotter_client(
    blotter_db: tuple[async_sessionmaker[AsyncSession], dict[str, UUID]],
) -> Iterator[tuple[TestClient, dict[str, UUID]]]:
    """Build a TestClient wired to the seeded SQLite blotter database."""
    session_factory, ids = blotter_db

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    previous_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app), ids
    finally:
        if previous_override is not None:
            app.dependency_overrides[get_db] = previous_override
        else:
            app.dependency_overrides.pop(get_db, None)


def test_get_order_by_id_returns_persisted_fields_and_404_when_missing(
    blotter_client: tuple[TestClient, dict[str, UUID]],
) -> None:
    """Return full order details for GET /orders/{order_id} and 404 if missing."""
    client, ids = blotter_client

    resp = client.get(f"/v1/order-book/orders/{ids['o3_id']}")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {
        "order_id",
        "stock_id",
        "ticker",
        "user_id",
        "type",
        "side",
        "price",
        "quantity",
        "filled_quantity",
        "status",
        "time_in_force",
        "rejection_reason",
        "created_at",
        "updated_at",
    }
    assert body["order_id"] == str(ids["o3_id"])
    assert body["stock_id"] == str(ids["aapl_id"])
    assert body["ticker"] == "AAPL"
    assert body["user_id"] == str(ids["user_b"])
    assert body["type"] == "STOP"
    assert body["side"] == "BUY"
    assert Decimal(body["price"]) == Decimal("101.00")
    assert Decimal(body["quantity"]) == Decimal(20)
    assert Decimal(body["filled_quantity"]) == Decimal(0)
    assert body["status"] == "REJECTED"
    assert body["time_in_force"] == "DAY"
    assert body["rejection_reason"] == "STOP orders are not supported."

    # Market order with null price serialises price as None.
    mkt_resp = client.get(f"/v1/order-book/orders/{ids['o4_id']}")
    assert mkt_resp.status_code == 200
    assert mkt_resp.json()["price"] is None
    assert mkt_resp.json()["rejection_reason"] is None

    # Unknown UUID returns 404.
    missing_resp = client.get(f"/v1/order-book/orders/{uuid4()}")
    assert missing_resp.status_code == 404

    # Invalid UUID returns 422.
    bad_resp = client.get("/v1/order-book/orders/not-a-uuid")
    assert bad_resp.status_code == 422


def test_list_orders_newest_first_and_filters(
    blotter_client: tuple[TestClient, dict[str, UUID]],
) -> None:
    """List orders newest-first and filter by user_id, ticker, status, and limit."""
    client, ids = blotter_client

    # Default listing is newest-first: o4, o3, o2, o1.
    resp = client.get("/v1/order-book/orders")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["count"] == 4
    assert [o["order_id"] for o in payload["orders"]] == [
        str(ids["o4_id"]),
        str(ids["o3_id"]),
        str(ids["o2_id"]),
        str(ids["o1_id"]),
    ]

    # Limit caps results while preserving newest-first order.
    limited = client.get("/v1/order-book/orders", params={"limit": 2})
    assert limited.status_code == 200
    assert [o["order_id"] for o in limited.json()["orders"]] == [
        str(ids["o4_id"]),
        str(ids["o3_id"]),
    ]

    # Case-insensitive ticker filter resolves via stock lookup / cache.
    by_ticker = client.get("/v1/order-book/orders", params={"ticker": "msft"})
    assert by_ticker.status_code == 200
    assert [o["order_id"] for o in by_ticker.json()["orders"]] == [str(ids["o2_id"])]

    # User filter.
    by_user = client.get(
        "/v1/order-book/orders", params={"user_id": str(ids["user_a"])}
    )
    assert by_user.status_code == 200
    assert [o["order_id"] for o in by_user.json()["orders"]] == [
        str(ids["o2_id"]),
        str(ids["o1_id"]),
    ]

    # Status filter including REJECTED.
    by_status = client.get("/v1/order-book/orders", params={"status": "REJECTED"})
    assert by_status.status_code == 200
    assert [o["order_id"] for o in by_status.json()["orders"]] == [str(ids["o3_id"])]

    # Combined filters.
    combined = client.get(
        "/v1/order-book/orders",
        params={
            "user_id": str(ids["user_b"]),
            "ticker": "aapl",
            "status": "CANCELLED",
        },
    )
    assert combined.status_code == 200
    assert [o["order_id"] for o in combined.json()["orders"]] == [str(ids["o4_id"])]


def test_list_orders_validation_bounds_unknown_ticker_and_route_precedence(
    blotter_client: tuple[TestClient, dict[str, UUID]],
) -> None:
    """Enforce limit bounds (1..1000), 404 unknown ticker, and route precedence."""
    client, _ = blotter_client

    assert client.get("/v1/order-book/orders", params={"limit": 0}).status_code == 422
    assert (
        client.get("/v1/order-book/orders", params={"limit": 1001}).status_code == 422
    )
    assert (
        client.get("/v1/order-book/orders", params={"user_id": "bad-uuid"}).status_code
        == 422
    )
    assert (
        client.get("/v1/order-book/orders", params={"status": "BOGUS"}).status_code
        == 422
    )
    assert (
        client.get("/v1/order-book/orders", params={"ticker": "NOPE"}).status_code
        == 404
    )

    # Route precedence check: /orders is NOT captured by /{ticker} (which would
    # return 404 "No stock found with ticker orders" or a book snapshot).
    route_resp = client.get("/v1/order-book/orders")
    assert route_resp.status_code == 200
    assert "orders" in route_resp.json()
    assert "book" not in route_resp.json()
