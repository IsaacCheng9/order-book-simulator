import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.models import Delta, DeltaType, OrderSide, OrderType
from order_book_simulator.gateway.app import app
from order_book_simulator.gateway.ws_manager import ws_manager


def _mock_stock(stock_id):
    """Creates a mock stock object with the given ID."""
    stock = MagicMock()
    stock.id = stock_id
    stock.ticker = "TICKER"
    return stock


def _patch_db(monkeypatch, stock):
    """Patches AsyncSessionLocal and get_stock_by_ticker."""

    async def mock_get_stock(ticker, db):
        return stock

    monkeypatch.setattr(
        "order_book_simulator.gateway.routers.ws_router.get_stock_by_ticker",
        mock_get_stock,
    )
    monkeypatch.setattr(
        "order_book_simulator.gateway.routers.ws_router.AsyncSessionLocal",
        MagicMock(
            return_value=MagicMock(
                __aenter__=AsyncMock(return_value=MagicMock()),
                __aexit__=AsyncMock(return_value=False),
            )
        ),
    )


# --- Fresh connection (no last_seen_sequence_number) ---


def test_ws_receives_initial_snapshot(matching_engine, monkeypatch):
    """Tests that a WebSocket client receives the initial snapshot on connect."""
    stock_id = uuid4()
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

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        data = ws.receive_json()
        assert data["type"] == "snapshot"
        assert "data" in data
        assert "current_sequence_number" in data
        assert data["data"]["bids"][0]["price"] == "100.00"


def test_ws_snapshot_includes_sequence_number(matching_engine, monkeypatch):
    """Tests that the snapshot includes the current sequence number."""
    stock_id = uuid4()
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

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        data = ws.receive_json()
        assert data["current_sequence_number"] >= 1


# --- Reconnect with sequence recovery ---


def test_ws_reconnect_receives_missed_deltas(matching_engine, monkeypatch):
    """
    Tests that a reconnecting client with a valid sequence number
    receives only the missed deltas instead of a full snapshot.
    """
    stock_id = uuid4()
    # Process two orders to generate deltas with sequence numbers.
    for price in ("100.00", "101.00"):
        order = {
            "id": str(uuid4()),
            "stock_id": str(stock_id),
            "ticker": "TICKER",
            "price": price,
            "quantity": "10.00",
            "side": OrderSide.BUY.value,
            "order_type": OrderType.LIMIT.value,
            "created_at": datetime.now(UTC),
        }
        asyncio.run(matching_engine.process_order(order))

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    # First connect to get the current sequence number.
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        snapshot = ws.receive_json()
        seq = snapshot["current_sequence_number"]

    # Process another order to generate a new delta.
    order = {
        "id": str(uuid4()),
        "stock_id": str(stock_id),
        "ticker": "TICKER",
        "price": "102.00",
        "quantity": "10.00",
        "side": OrderSide.BUY.value,
        "order_type": OrderType.LIMIT.value,
        "created_at": datetime.now(UTC),
    }
    asyncio.run(matching_engine.process_order(order))

    # Reconnect with the last seen sequence number.
    with client.websocket_connect(
        f"/v1/ws/TICKER?last_seen_sequence_number={seq}"
    ) as ws:
        data = ws.receive_json()
        assert data["type"] == "deltas"
        assert len(data["data"]) > 0
        assert "current_sequence_number" in data


def test_ws_reconnect_up_to_date_receives_empty_deltas(matching_engine, monkeypatch):
    """
    Tests that a reconnecting client that is already up to date
    receives an empty deltas list.
    """
    stock_id = uuid4()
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

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    # Get current sequence number.
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        snapshot = ws.receive_json()
        seq = snapshot["current_sequence_number"]

    # Reconnect with the latest sequence number - no new deltas.
    with client.websocket_connect(
        f"/v1/ws/TICKER?last_seen_sequence_number={seq}"
    ) as ws:
        data = ws.receive_json()
        assert data["type"] == "deltas"
        assert data["data"] == []


def test_ws_reconnect_evicted_sequence_falls_back_to_snapshot(monkeypatch):
    """
    Tests that a reconnecting client with an evicted sequence number
    falls back to a full snapshot.
    """
    stock_id = uuid4()
    snapshot = {
        "bids": [{"price": "100.00", "quantity": "10.00"}],
        "asks": [],
    }
    evicted_window = [
        Delta(
            sequence_number=seq,
            timestamp=1000.0 + seq,
            delta_type=DeltaType.LEVEL_UPDATE,
            ticker="TICKER",
            side=OrderSide.BUY,
            price=Decimal("100.00"),
            quantity=Decimal(10),
            order_count=1,
        )
        for seq in (5, 6, 7)
    ]
    asyncio.run(
        order_book_cache.store_order_book_and_deltas(stock_id, snapshot, evicted_window)
    )

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    # Sequence 0 predates the retained delta window [5, 7], forcing fallback.
    with client.websocket_connect("/v1/ws/TICKER?last_seen_sequence_number=0") as ws:
        data = ws.receive_json()
        assert data["type"] == "snapshot"
        assert data["data"] == snapshot
        assert data["current_sequence_number"] == 7


def test_ws_rejects_negative_last_seen_sequence_number(monkeypatch):
    """Reject negative last_seen_sequence_number values during validation."""
    _patch_db(monkeypatch, _mock_stock(uuid4()))

    client = TestClient(app)
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/v1/ws/TICKER?last_seen_sequence_number=-1"),
    ):
        pass


def test_ws_handles_binary_frames_without_crashing(matching_engine, monkeypatch):
    """Ignore client binary frames cleanly instead of raising KeyError."""
    stock_id = uuid4()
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
    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        snapshot = ws.receive_json()
        assert snapshot["type"] == "snapshot"

        ws.send_bytes(b"\x00\x01\x02")
        ws.portal.call(
            ws_manager.broadcast,
            {"type": "deltas", "data": [{"seq": 2}]},
            "TICKER",
        )
        live_update = ws.receive_json()
        assert live_update == {"type": "deltas", "data": [{"seq": 2}]}

    assert ws_manager.get_connection_count("TICKER") == 0


def test_ws_lowercase_ticker_subscribes_under_canonical_ticker(
    matching_engine, monkeypatch
):
    """Subscribes lowercase ticker paths under the stock's canonical ticker."""
    stock_id = uuid4()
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

    _patch_db(monkeypatch, _mock_stock(stock_id))

    client = TestClient(app)
    with client.websocket_connect("/v1/ws/ticker") as ws:
        snapshot = ws.receive_json()
        assert snapshot["type"] == "snapshot"
        assert ws_manager.get_connection_count("TICKER") == 1
        assert ws_manager.get_connection_count("ticker") == 0

        ws.portal.call(
            ws_manager.broadcast,
            {"type": "deltas", "data": [{"seq": 2}]},
            "TICKER",
        )
        live_update = ws.receive_json()
        assert live_update == {"type": "deltas", "data": [{"seq": 2}]}

    assert ws_manager.get_connection_count("TICKER") == 0


def test_ws_bootstrap_buffers_deltas_arriving_during_snapshot_read(
    matching_engine, monkeypatch
):
    """Delivers deltas published while snapshot is read without gaps or dupes."""
    stock_id = uuid4()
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
    _patch_db(monkeypatch, _mock_stock(stock_id))

    original_fetch = order_book_cache.get_order_book_with_sequence

    async def interleaved_fetch(sid):
        snapshot, seq = await original_fetch(sid)
        # Simulate live deltas arriving during bootstrap (one stale, one newer).
        ws_manager.broadcast(
            {
                "type": "deltas",
                "data": [{"sequence_number": seq}, {"sequence_number": seq + 1}],
            },
            "TICKER",
        )
        return snapshot, seq

    monkeypatch.setattr(
        order_book_cache, "get_order_book_with_sequence", interleaved_fetch
    )

    client = TestClient(app)
    with client.websocket_connect("/v1/ws/TICKER") as ws:
        snapshot = ws.receive_json()
        assert snapshot["type"] == "snapshot"
        seq = snapshot["current_sequence_number"]

        flushed = ws.receive_json()
        assert flushed == {"type": "deltas", "data": [{"sequence_number": seq + 1}]}
