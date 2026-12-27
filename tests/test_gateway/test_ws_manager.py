import asyncio
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from fastapi import WebSocketDisconnect
from redis.exceptions import ConnectionError as RedisConnectionError

from order_book_simulator.gateway import ws_manager as ws_manager_module
from order_book_simulator.gateway.app_state import app_state
from order_book_simulator.gateway.ws_manager import (
    SLOW_CONSUMER_CLOSE_CODE,
    STREAM_INTERRUPTED_CLOSE_CODE,
    STREAM_INTERRUPTED_CLOSE_REASON,
    ClientConnection,
    WebSocketConnectionManager,
    redis_pubsub_delta_subscriber,
)


@pytest.fixture
def manager():
    """Creates a fresh WebSocket connection manager."""
    return WebSocketConnectionManager()


@pytest.fixture
def mock_client_cls(monkeypatch):
    """Patches ClientConnection to prevent real task creation."""
    mock_cls = MagicMock()
    # Ensure instances have an awaitable close method.
    mock_cls.return_value.close = AsyncMock()
    monkeypatch.setattr(ws_manager_module, "ClientConnection", mock_cls)
    return mock_cls


def _mock_ws() -> AsyncMock:
    """Creates a mock WebSocket with an async send_text."""
    ws = AsyncMock()
    ws.send_text = AsyncMock()
    return ws


# --- Subscribe / unsubscribe / count ---


def test_subscribe_adds_connection(mock_client_cls, manager):
    """Tests that subscribing adds the connection to the ticker."""
    ws = MagicMock()
    manager.subscribe(ws, "AAPL")

    assert manager.get_connection_count("AAPL") == 1


def test_subscribe_multiple_connections(mock_client_cls, manager):
    """Tests subscribing multiple connections to the same ticker."""
    ws1 = MagicMock()
    ws2 = MagicMock()
    manager.subscribe(ws1, "AAPL")
    manager.subscribe(ws2, "AAPL")

    assert manager.get_connection_count("AAPL") == 2


def test_subscribe_different_tickers(mock_client_cls, manager):
    """Tests subscribing to different tickers independently."""
    ws1 = MagicMock()
    ws2 = MagicMock()
    manager.subscribe(ws1, "AAPL")
    manager.subscribe(ws2, "GOOGL")

    assert manager.get_connection_count("AAPL") == 1
    assert manager.get_connection_count("GOOGL") == 1


@pytest.mark.asyncio
async def test_unsubscribe_removes_connection(mock_client_cls, manager):
    """Tests that unsubscribing removes the connection."""
    ws = MagicMock()
    manager.subscribe(ws, "AAPL")
    await manager.unsubscribe(ws, "AAPL")

    assert manager.get_connection_count("AAPL") == 0


@pytest.mark.asyncio
async def test_unsubscribe_cleans_up_empty_ticker(mock_client_cls, manager):
    """Tests that empty ticker entries are removed from the dict."""
    ws = MagicMock()
    manager.subscribe(ws, "AAPL")
    await manager.unsubscribe(ws, "AAPL")

    assert "AAPL" not in manager.connections_per_ticker


@pytest.mark.asyncio
async def test_unsubscribe_preserves_other_connections(mock_client_cls, manager):
    """Tests that unsubscribing one connection doesn't affect others."""
    ws1 = MagicMock()
    ws2 = MagicMock()
    manager.subscribe(ws1, "AAPL")
    manager.subscribe(ws2, "AAPL")
    await manager.unsubscribe(ws1, "AAPL")

    assert manager.get_connection_count("AAPL") == 1


@pytest.mark.asyncio
async def test_unsubscribe_cancels_sender_task(mock_client_cls, manager):
    """Tests that unsubscribing cancels the client's sender task."""
    ws = MagicMock()
    manager.subscribe(ws, "AAPL")
    client = manager.connections_per_ticker["AAPL"][ws]
    await manager.unsubscribe(ws, "AAPL")

    client.close.assert_called_once()


# --- Broadcast ---


def test_broadcast_enqueues_to_all_subscribers(manager):
    """Tests that broadcast enqueues the message to all subscribers."""
    client1 = MagicMock()
    client2 = MagicMock()
    manager.connections_per_ticker["AAPL"] = {
        MagicMock(): client1,
        MagicMock(): client2,
    }

    message = {"type": "deltas", "data": []}
    manager.broadcast(message, "AAPL")

    expected_text = orjson.dumps(message, default=str).decode("utf-8")
    client1.enqueue.assert_called_once_with(message, serialised=expected_text)
    client2.enqueue.assert_called_once_with(message, serialised=expected_text)


def test_broadcast_does_not_send_to_other_tickers(manager):
    """Tests that broadcast only sends to the target ticker."""
    client_aapl = MagicMock()
    client_googl = MagicMock()
    manager.connections_per_ticker["AAPL"] = {
        MagicMock(): client_aapl,
    }
    manager.connections_per_ticker["GOOGL"] = {
        MagicMock(): client_googl,
    }

    manager.broadcast({"type": "deltas"}, "AAPL")

    client_aapl.enqueue.assert_called_once()
    client_googl.enqueue.assert_not_called()


def test_get_connection_count_unknown_ticker(manager):
    """Tests that an unknown ticker returns 0 without side effects."""
    assert manager.get_connection_count("UNKNOWN") == 0
    assert "UNKNOWN" not in manager.connections_per_ticker


# --- ClientConnection ---


@pytest.mark.asyncio
async def test_client_connection_enqueue_and_send():
    """Tests that enqueued messages are sent via the sender task."""
    ws = _mock_ws()
    client = ClientConnection(ws)

    message = {"type": "deltas", "data": []}
    assert client.enqueue(message) is True

    # Let the sender task process the message.
    await asyncio.sleep(0.01)

    ws.send_text.assert_called_once_with(
        orjson.dumps(message, default=str).decode("utf-8")
    )
    await client.close()


@pytest.mark.asyncio
async def test_client_connection_enqueue_full_queue():
    """Tests that enqueue returns False when the queue is full."""
    ws = _mock_ws()
    # Pause send_text so the queue fills up.
    ws.send_text = AsyncMock(side_effect=lambda _: asyncio.sleep(10))
    client = ClientConnection(ws, max_queue_size=2)

    assert client.enqueue({"seq": 1}) is True
    assert client.enqueue({"seq": 2}) is True
    # Queue is now full.
    assert client.enqueue({"seq": 3}) is False

    await client.close()


@pytest.mark.asyncio
async def test_client_connection_send_loop_exits_on_dead_ws():
    """Tests that the sender task exits when send_text raises."""
    ws = _mock_ws()
    ws.send_text.side_effect = WebSocketDisconnect()
    client = ClientConnection(ws)

    client.enqueue({"type": "deltas"})
    # Wait for the sender task to exit.
    await asyncio.sleep(0.01)
    assert client.sender_task.done()

    await client.close()


@pytest.mark.asyncio
async def test_overflow_disconnects_slow_consumer_and_unregisters():
    """Disconnects overflowing clients with code 1008 and removes them."""
    manager = WebSocketConnectionManager()
    ws = _mock_ws()
    ws.send_text = AsyncMock(side_effect=lambda _: asyncio.sleep(10))
    ws.close = AsyncMock()
    client = ClientConnection(
        ws,
        max_queue_size=1,
        on_disconnect=lambda sock: manager._remove_connection(sock, "AAPL"),
    )
    manager.connections_per_ticker["AAPL"][ws] = client

    assert client.enqueue({"seq": 1}) is True
    assert client.enqueue({"seq": 2}) is False
    await asyncio.sleep(0.01)

    ws.close.assert_awaited_once_with(
        code=SLOW_CONSUMER_CLOSE_CODE,
        reason="Slow consumer; reconnect to resync",
    )
    assert manager.get_connection_count("AAPL") == 0
    # Overflow cancels sender_task immediately so it never leaks.
    assert client.sender_task.done()
    # Unsubscribing with the retained connection closes cleanly even after
    # _remove_connection already unregistered the socket.
    await manager.unsubscribe(ws, "AAPL", connection=client)


@pytest.mark.asyncio
async def test_bootstrap_buffer_flushes_only_newer_deltas():
    """Drops buffered deltas <= baseline_seq and forwards newer deltas."""
    ws = _mock_ws()
    client = ClientConnection(ws, bootstrap=True)

    client.enqueue({"type": "deltas", "data": [{"sequence_number": 1}]})
    client.enqueue(
        {
            "type": "deltas",
            "data": [{"sequence_number": 2}, {"sequence_number": 3}],
        }
    )
    await asyncio.sleep(0.01)
    ws.send_text.assert_not_called()

    assert client.complete_bootstrap(baseline_sequence=2) is True
    await asyncio.sleep(0.01)

    ws.send_text.assert_awaited_once_with(
        orjson.dumps(
            {"type": "deltas", "data": [{"sequence_number": 3}]},
            default=str,
        ).decode("utf-8")
    )
    await client.close()


@pytest.mark.asyncio
async def test_redis_pubsub_subscriber_reconnects_and_updates_health(monkeypatch):
    """Marks health degraded on Redis errors, then recovers after reconnect."""
    attempts = 0
    recovered = asyncio.Event()

    class FakePubSub:
        def __init__(self, should_fail: bool) -> None:
            self.should_fail = should_fail
            self.acked = False

        async def psubscribe(self, pattern: str) -> None:
            if self.should_fail:
                raise RedisConnectionError("redis down")

        async def get_message(self, **kwargs):
            if not self.acked:
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            recovered.set()
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

    class FakeRedisClient:
        def __init__(self, should_fail: bool) -> None:
            self._pubsub = FakePubSub(should_fail)

        def pubsub(self):
            return self._pubsub

        async def aclose(self) -> None:
            return None

    def fake_from_url(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return FakeRedisClient(should_fail=(attempts == 1))

    monkeypatch.setattr(ws_manager_module.Redis, "from_url", fake_from_url)
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        assert attempts == 2
        assert app_state.redis_pubsub_healthy is True
        assert app_state.redis_pubsub_error is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert app_state.redis_pubsub_healthy is False


@pytest.mark.asyncio
async def test_redis_pubsub_subscriber_survives_malformed_json_message(monkeypatch):
    """Skip malformed Pub/Sub payloads without killing the subscriber task."""
    valid_delivered = asyncio.Event()
    broadcasts: list[tuple[dict, str]] = []

    def fake_broadcast(message: dict, ticker: str) -> None:
        broadcasts.append((message, ticker))
        valid_delivered.set()

    messages = [
        {
            "type": "psubscribe",
            "pattern": b"ws:deltas:*",
            "channel": b"ws:deltas:*",
            "data": 1,
        },
        {"type": "pmessage", "channel": b"ws:deltas:AAPL", "data": b"not-json{{{"},
        {
            "type": "pmessage",
            "channel": b"ws:deltas:AAPL",
            "data": b'[{"sequence_number": 5}]',
        },
    ]

    class FakePubSub:
        async def psubscribe(self, pattern: str) -> None:
            return None

        async def get_message(self, **kwargs):
            if messages:
                return messages.pop(0)
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def pubsub(self):
            return FakePubSub()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        ws_manager_module.Redis, "from_url", lambda _, **kwargs: FakeRedisClient()
    )
    monkeypatch.setattr(ws_manager_module.ws_manager, "broadcast", fake_broadcast)

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        await asyncio.wait_for(valid_delivered.wait(), timeout=1.0)
        assert app_state.redis_pubsub_healthy is True
        assert broadcasts == [
            ({"type": "deltas", "data": [{"sequence_number": 5}]}, "AAPL")
        ]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_close_all_sends_close_code_and_reason_when_provided():
    """Close all registered sockets with the requested close code and reason."""
    manager = WebSocketConnectionManager()
    ws_aapl = _mock_ws()
    ws_aapl.close = AsyncMock()
    ws_msft = _mock_ws()
    ws_msft.close = AsyncMock()

    manager.subscribe(ws_aapl, "AAPL")
    manager.subscribe(ws_msft, "MSFT")

    await manager.close_all(
        code=STREAM_INTERRUPTED_CLOSE_CODE,
        reason=STREAM_INTERRUPTED_CLOSE_REASON,
    )

    ws_aapl.close.assert_awaited_once_with(
        code=1011,
        reason="Market data stream interrupted; reconnect to resync",
    )
    ws_msft.close.assert_awaited_once_with(
        code=1011,
        reason="Market data stream interrupted; reconnect to resync",
    )
    assert manager.get_connection_count("AAPL") == 0
    assert manager.get_connection_count("MSFT") == 0


@pytest.mark.asyncio
async def test_redis_pubsub_drop_disconnects_connected_clients_with_1011(
    monkeypatch,
):
    """Disconnect pre-drop and mid-outage clients with code 1011 on recovery."""
    attempts = 0
    first_delta_sent = asyncio.Event()
    ws_closed = asyncio.Event()
    mid_outage_closed = asyncio.Event()
    recovered = asyncio.Event()
    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws = _mock_ws()

    async def close_initial(*, code: int, reason: str) -> None:
        ws_closed.set()

    ws.close = AsyncMock(side_effect=close_initial)

    async def record_send(message: str) -> None:
        del message
        first_delta_sent.set()

    ws.send_text = AsyncMock(side_effect=record_send)

    ws_mid_outage = _mock_ws()

    async def close_mid_outage(*, code: int, reason: str) -> None:
        mid_outage_closed.set()

    ws_mid_outage.close = AsyncMock(side_effect=close_mid_outage)

    class FakePubSub:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt
            self.acked = False
            self.sent_initial = False

        async def psubscribe(self, pattern: str) -> None:
            if self.attempt == 2:
                # Subscribe a client during the outage window before Pub/Sub
                # finishes re-subscribing; it must also be closed with 1011.
                isolated_manager.subscribe(ws_mid_outage, "AAPL")

        async def get_message(self, **kwargs):
            if not self.acked:
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            if self.attempt == 1:
                if not self.sent_initial:
                    self.sent_initial = True
                    # Subscribe once initial psubscribe ack has made fan-out live.
                    assert app_state.redis_pubsub_healthy is True
                    isolated_manager.subscribe(ws, "AAPL")
                    return {
                        "type": "pmessage",
                        "channel": b"ws:deltas:AAPL",
                        "data": b'[{"sequence_number": 1}]',
                    }
                await first_delta_sent.wait()
                raise RedisConnectionError("redis dropped")
            recovered.set()
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def __init__(self, attempt: int) -> None:
            self._pubsub = FakePubSub(attempt)

        def pubsub(self):
            return self._pubsub

        async def aclose(self) -> None:
            return None

    def fake_from_url(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return FakeRedisClient(attempts)

    monkeypatch.setattr(ws_manager_module.Redis, "from_url", fake_from_url)
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        await asyncio.wait_for(ws_closed.wait(), timeout=1.0)
        await asyncio.wait_for(mid_outage_closed.wait(), timeout=1.0)
        ws.send_text.assert_awaited_once_with(
            orjson.dumps(
                {"type": "deltas", "data": [{"sequence_number": 1}]},
                default=str,
            ).decode("utf-8")
        )
        ws.close.assert_awaited_once_with(
            code=1011,
            reason="Market data stream interrupted; reconnect to resync",
        )
        ws_mid_outage.close.assert_awaited_once_with(
            code=1011,
            reason="Market data stream interrupted; reconnect to resync",
        )
        assert isolated_manager.get_connection_count("AAPL") == 0
        assert app_state.redis_pubsub_healthy is True
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await isolated_manager.close_all()


@pytest.mark.asyncio
async def test_redis_pubsub_recovery_not_blocked_by_stalled_ws_close(monkeypatch):
    """Reconnect Pub/Sub immediately even if a client close handshake hangs."""
    attempts = 0
    hung_close_started = asyncio.Event()
    unblock_hung_close = asyncio.Event()
    healthy_closed = asyncio.Event()
    recovered = asyncio.Event()
    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws_hung = _mock_ws()

    async def stalled_close(*, code: int, reason: str) -> None:
        hung_close_started.set()
        await unblock_hung_close.wait()

    ws_hung.close = AsyncMock(side_effect=stalled_close)

    ws_healthy = _mock_ws()

    async def fast_close(*, code: int, reason: str) -> None:
        healthy_closed.set()

    ws_healthy.close = AsyncMock(side_effect=fast_close)

    class FakePubSub:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt
            self.acked = False

        async def psubscribe(self, pattern: str) -> None:
            return None

        async def get_message(self, **kwargs):
            if not self.acked:
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            if self.attempt == 1:
                assert app_state.redis_pubsub_healthy is True
                isolated_manager.subscribe(ws_hung, "AAPL")
                isolated_manager.subscribe(ws_healthy, "AAPL")
                raise RedisConnectionError("redis dropped")
            recovered.set()
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def __init__(self, attempt: int) -> None:
            self._pubsub = FakePubSub(attempt)

        def pubsub(self):
            return self._pubsub

        async def aclose(self) -> None:
            return None

    def fake_from_url(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return FakeRedisClient(attempts)

    monkeypatch.setattr(ws_manager_module.Redis, "from_url", fake_from_url)
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        # Subscriber must reconnect and resubscribe without waiting on ws_hung.
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        await asyncio.wait_for(hung_close_started.wait(), timeout=1.0)
        await asyncio.wait_for(healthy_closed.wait(), timeout=1.0)
        assert attempts == 2
        assert app_state.redis_pubsub_healthy is True
        assert isolated_manager.get_connection_count("AAPL") == 0
        ws_healthy.close.assert_awaited_once_with(
            code=STREAM_INTERRUPTED_CLOSE_CODE,
            reason=STREAM_INTERRUPTED_CLOSE_REASON,
        )
        assert not unblock_hung_close.is_set()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await isolated_manager.close_all(background_close_timeout=0.05)
        assert not isolated_manager._background_close_tasks


@pytest.mark.asyncio
async def test_redis_pubsub_unexpected_error_disconnects_clients_with_1011(
    monkeypatch,
):
    """Disconnect clients in background when subscriber exits on unexpected error."""
    ws_closed = asyncio.Event()
    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws = _mock_ws()

    async def close_socket(*, code: int, reason: str) -> None:
        ws_closed.set()

    ws.close = AsyncMock(side_effect=close_socket)

    class FakePubSub:
        def __init__(self) -> None:
            self.acked = False

        async def psubscribe(self, pattern: str) -> None:
            return None

        async def get_message(self, **kwargs):
            if not self.acked:
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            assert app_state.redis_pubsub_healthy is True
            isolated_manager.subscribe(ws, "AAPL")
            raise RuntimeError("unexpected subscriber crash")

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def pubsub(self):
            return FakePubSub()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        ws_manager_module.Redis, "from_url", lambda _, **kwargs: FakeRedisClient()
    )
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    try:
        with pytest.raises(RuntimeError, match="unexpected subscriber crash"):
            await redis_pubsub_delta_subscriber(
                "redis://localhost:6379/0", reconnect_delay=0.01
            )
        await asyncio.wait_for(ws_closed.wait(), timeout=1.0)
        assert isolated_manager.get_connection_count("AAPL") == 0
        assert app_state.redis_pubsub_healthy is False
        assert app_state.redis_pubsub_error == "unexpected subscriber crash"
        ws.close.assert_awaited_once_with(
            code=STREAM_INTERRUPTED_CLOSE_CODE,
            reason=STREAM_INTERRUPTED_CLOSE_REASON,
        )
    finally:
        await isolated_manager.close_all()


@pytest.mark.asyncio
async def test_redis_pubsub_waits_for_psubscribe_ack_before_healthy_and_close(
    monkeypatch,
):
    """Hold health False and close post-psubscribe clients only after ack."""
    attempts = 0
    reconnect_psubscribe_sent = asyncio.Event()
    release_reconnect_ack = asyncio.Event()
    late_client_closed = asyncio.Event()
    recovered = asyncio.Event()
    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws_late = _mock_ws()

    async def close_late(*, code: int, reason: str) -> None:
        late_client_closed.set()

    ws_late.close = AsyncMock(side_effect=close_late)

    class FakePubSub:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt
            self.acked = False

        async def psubscribe(self, pattern: str) -> None:
            if self.attempt == 2:
                reconnect_psubscribe_sent.set()

        async def get_message(self, **kwargs):
            if not self.acked:
                if self.attempt == 2:
                    await release_reconnect_ack.wait()
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            if self.attempt == 1:
                raise RedisConnectionError("redis dropped")
            recovered.set()
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def __init__(self, attempt: int) -> None:
            self._pubsub = FakePubSub(attempt)

        def pubsub(self):
            return self._pubsub

        async def aclose(self) -> None:
            return None

    def fake_from_url(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return FakeRedisClient(attempts)

    monkeypatch.setattr(ws_manager_module.Redis, "from_url", fake_from_url)
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        # Wait until reconnect has sent psubscribe() but server ack is pending.
        await asyncio.wait_for(reconnect_psubscribe_sent.wait(), timeout=1.0)
        isolated_manager.subscribe(ws_late, "AAPL")
        await asyncio.sleep(0.02)

        assert app_state.redis_pubsub_healthy is False
        assert isolated_manager.get_connection_count("AAPL") == 1
        ws_late.close.assert_not_awaited()

        # Release the psubscribe ack; health flips True and late client closes.
        release_reconnect_ack.set()
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        await asyncio.wait_for(late_client_closed.wait(), timeout=1.0)

        assert app_state.redis_pubsub_healthy is True
        assert app_state.redis_pubsub_error is None
        assert isolated_manager.get_connection_count("AAPL") == 0
        ws_late.close.assert_awaited_once_with(
            code=STREAM_INTERRUPTED_CLOSE_CODE,
            reason=STREAM_INTERRUPTED_CLOSE_REASON,
        )
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await isolated_manager.close_all()


@pytest.mark.asyncio
async def test_redis_pubsub_reconnects_when_psubscribe_ack_times_out(monkeypatch):
    """Reconnect if Redis fails to acknowledge psubscribe before the timeout."""
    attempts = 0
    recovered = asyncio.Event()

    class FakePubSub:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt
            self.acked = False

        async def psubscribe(self, pattern: str) -> None:
            return None

        async def get_message(self, **kwargs):
            if self.attempt == 1:
                await asyncio.sleep(min(kwargs.get("timeout", 0.01), 0.01))
                return None
            if not self.acked:
                self.acked = True
                return {
                    "type": b"psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            recovered.set()
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def __init__(self, attempt: int) -> None:
            self._pubsub = FakePubSub(attempt)

        def pubsub(self):
            return self._pubsub

        async def aclose(self) -> None:
            return None

    def fake_from_url(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return FakeRedisClient(attempts)

    monkeypatch.setattr(ws_manager_module.Redis, "from_url", fake_from_url)
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber(
            "redis://localhost:6379/0",
            reconnect_delay=0.01,
            subscribe_ack_timeout=0.05,
        )
    )
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        assert attempts == 2
        assert app_state.redis_pubsub_healthy is True
        assert app_state.redis_pubsub_error is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_redis_pubsub_initial_psubscribe_ack_closes_pre_ack_clients_with_1011(
    monkeypatch,
):
    """Close clients subscribed before the initial psubscribe ack with 1011."""
    initial_psubscribe_sent = asyncio.Event()
    release_initial_ack = asyncio.Event()
    pre_ack_closed = asyncio.Event()
    live_delta_sent = asyncio.Event()
    allow_live_delta = asyncio.Event()
    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws_pre_ack = _mock_ws()

    async def close_pre_ack(*, code: int, reason: str) -> None:
        pre_ack_closed.set()

    ws_pre_ack.close = AsyncMock(side_effect=close_pre_ack)

    ws_post_ack = _mock_ws()

    async def send_post_ack(message: str) -> None:
        del message
        live_delta_sent.set()

    ws_post_ack.send_text = AsyncMock(side_effect=send_post_ack)

    class FakePubSub:
        def __init__(self) -> None:
            self.acked = False
            self.sent_delta = False

        async def psubscribe(self, pattern: str) -> None:
            initial_psubscribe_sent.set()

        async def get_message(self, **kwargs):
            if not self.acked:
                await release_initial_ack.wait()
                self.acked = True
                return {
                    "type": "psubscribe",
                    "pattern": b"ws:deltas:*",
                    "channel": b"ws:deltas:*",
                    "data": 1,
                }
            if not self.sent_delta:
                await allow_live_delta.wait()
                self.sent_delta = True
                return {
                    "type": "pmessage",
                    "channel": b"ws:deltas:AAPL",
                    "data": b'[{"sequence_number": 9}]',
                }
            await asyncio.sleep(10)

        async def punsubscribe(self, pattern: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class FakeRedisClient:
        def pubsub(self):
            return FakePubSub()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        ws_manager_module.Redis, "from_url", lambda _, **kwargs: FakeRedisClient()
    )
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber("redis://localhost:6379/0", reconnect_delay=0.01)
    )
    try:
        await asyncio.wait_for(initial_psubscribe_sent.wait(), timeout=1.0)
        isolated_manager.subscribe(ws_pre_ack, "AAPL")
        await asyncio.sleep(0.02)
        assert app_state.redis_pubsub_healthy is False
        ws_pre_ack.close.assert_not_awaited()

        # Releasing the initial ack must close the pre-ack client with 1011
        # so it reconnects and cannot silently skip deltas.
        release_initial_ack.set()
        await asyncio.wait_for(pre_ack_closed.wait(), timeout=1.0)
        assert app_state.redis_pubsub_healthy is True
        assert isolated_manager.get_connection_count("AAPL") == 0
        ws_pre_ack.close.assert_awaited_once_with(
            code=STREAM_INTERRUPTED_CLOSE_CODE,
            reason=STREAM_INTERRUPTED_CLOSE_REASON,
        )
        ws_pre_ack.send_text.assert_not_awaited()

        # Clients subscribed after initial ack receive live deltas normally.
        isolated_manager.subscribe(ws_post_ack, "AAPL")
        allow_live_delta.set()
        await asyncio.wait_for(live_delta_sent.wait(), timeout=1.0)
        ws_post_ack.send_text.assert_awaited_once_with(
            orjson.dumps(
                {"type": "deltas", "data": [{"sequence_number": 9}]},
                default=str,
            ).decode("utf-8")
        )
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await isolated_manager.close_all()


async def _read_resp_command(reader: asyncio.StreamReader) -> list[bytes] | None:
    """Read a single RESP array command from a TCP stream."""
    header = await reader.readline()
    if not header:
        return None
    if not header.startswith(b"*"):
        return [header.strip()]
    count = int(header[1:].strip())
    parts: list[bytes] = []
    for _ in range(count):
        size_line = await reader.readline()
        if not size_line:
            return None
        size = int(size_line[1:].strip())
        payload = await reader.readexactly(size + 2)
        parts.append(payload[:-2])
    return parts


def _encode_resp_array(parts: list[bytes | int]) -> bytes:
    """Encode a RESP2 array frame containing bulk strings and integers."""
    encoded = [f"*{len(parts)}\r\n".encode("ascii")]
    for part in parts:
        if isinstance(part, int):
            encoded.append(f":{part}\r\n".encode("ascii"))
        else:
            encoded.append(f"${len(part)}\r\n".encode("ascii") + part + b"\r\n")
    return b"".join(encoded)


@pytest.mark.asyncio
async def test_redis_pubsub_real_redis_idle_and_stalled_reconnect_bounded_by_timeout(
    monkeypatch,
):
    """Stay healthy when idle, bound stalled CLIENT SETINFO, and recover."""
    conn_count = 0
    health_when_conn2_stalled: bool | None = None
    conn1_acked = asyncio.Event()
    drop_conn1 = asyncio.Event()
    conn2_stalled = asyncio.Event()
    release_stalled = asyncio.Event()
    conn3_acked = asyncio.Event()
    publish_conn3_delta = asyncio.Event()
    pre_drop_closed = asyncio.Event()
    post_recovery_delta = asyncio.Event()
    handler_tasks: set[asyncio.Task[None]] = set()

    isolated_manager = WebSocketConnectionManager()
    monkeypatch.setattr(ws_manager_module, "ws_manager", isolated_manager)

    ws_before_drop = _mock_ws()

    async def close_before_drop(*, code: int, reason: str) -> None:
        pre_drop_closed.set()

    ws_before_drop.close = AsyncMock(side_effect=close_before_drop)

    ws_after_recovery = _mock_ws()

    async def send_after_recovery(message: str) -> None:
        del message
        post_recovery_delta.set()

    ws_after_recovery.send_text = AsyncMock(side_effect=send_after_recovery)

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal conn_count, health_when_conn2_stalled
        conn_count += 1
        conn_id = conn_count
        try:
            while True:
                cmd = await _read_resp_command(reader)
                if not cmd:
                    break
                op = cmd[0].upper()
                if op == b"CLIENT":
                    if conn_id == 2:
                        # Stall the replacement connection's CLIENT SETINFO
                        # handshake to verify socket_timeout bounds recovery.
                        health_when_conn2_stalled = app_state.redis_pubsub_healthy
                        conn2_stalled.set()
                        await release_stalled.wait()
                        return
                    writer.write(b"+OK\r\n")
                    await writer.drain()
                elif op == b"PSUBSCRIBE":
                    pattern = cmd[1]
                    writer.write(_encode_resp_array([b"psubscribe", pattern, 1]))
                    await writer.drain()
                    if conn_id == 1:
                        conn1_acked.set()
                        await drop_conn1.wait()
                        return
                    if conn_id == 3:
                        conn3_acked.set()
                        await publish_conn3_delta.wait()
                        writer.write(
                            _encode_resp_array(
                                [
                                    b"pmessage",
                                    pattern,
                                    b"ws:deltas:AAPL",
                                    b'[{"sequence_number": 42}]',
                                ]
                            )
                        )
                        await writer.drain()
                elif op == b"PUNSUBSCRIBE":
                    pattern = cmd[1]
                    writer.write(_encode_resp_array([b"punsubscribe", pattern, 0]))
                    await writer.drain()
                    return
        except asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def spawn_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        handler_task = asyncio.create_task(handle_client(reader, writer))
        handler_tasks.add(handler_task)
        handler_task.add_done_callback(handler_tasks.discard)

    server = await asyncio.start_server(spawn_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    app_state.redis_pubsub_healthy = False
    app_state.redis_pubsub_error = None

    task = asyncio.create_task(
        redis_pubsub_delta_subscriber(
            f"redis://127.0.0.1:{port}/0",
            reconnect_delay=0.02,
            max_reconnect_delay=0.05,
            subscribe_ack_timeout=1.0,
            socket_connect_timeout=0.15,
            socket_timeout=0.15,
        )
    )
    try:
        # 1. Initial connection acks and stays healthy across multiple idle
        # get_message polls without tripping socket_timeout.
        await asyncio.wait_for(conn1_acked.wait(), timeout=2.0)
        for _ in range(50):
            if app_state.redis_pubsub_healthy:
                break
            await asyncio.sleep(0.01)
        assert app_state.redis_pubsub_healthy is True
        isolated_manager.subscribe(ws_before_drop, "AAPL")

        # poll_timeout is 0.075s; sleeping 0.25s covers 3+ idle polls and
        # exceeds socket_timeout=0.15s.
        await asyncio.sleep(0.25)
        assert conn_count == 1
        assert app_state.redis_pubsub_healthy is True
        assert isolated_manager.get_connection_count("AAPL") == 1
        ws_before_drop.close.assert_not_awaited()

        # 2. Drop conn 1; conn 2 stalls CLIENT SETINFO and must time out via
        # socket_timeout, closing clients with 1011 and moving on to conn 3.
        drop_conn1.set()
        await asyncio.wait_for(pre_drop_closed.wait(), timeout=2.0)
        await asyncio.wait_for(conn2_stalled.wait(), timeout=2.0)
        assert health_when_conn2_stalled is False
        ws_before_drop.close.assert_awaited_once_with(
            code=STREAM_INTERRUPTED_CLOSE_CODE,
            reason=STREAM_INTERRUPTED_CLOSE_REASON,
        )

        # 3. Conn 3 connects cleanly after conn 2 hits socket_timeout (while
        # conn 2 is still stalled), marks health True, and delivers deltas.
        await asyncio.wait_for(conn3_acked.wait(), timeout=2.0)
        assert not release_stalled.is_set()
        for _ in range(50):
            if app_state.redis_pubsub_healthy:
                break
            await asyncio.sleep(0.01)
        assert app_state.redis_pubsub_healthy is True
        assert app_state.redis_pubsub_error is None

        isolated_manager.subscribe(ws_after_recovery, "AAPL")
        publish_conn3_delta.set()
        await asyncio.wait_for(post_recovery_delta.wait(), timeout=2.0)
        ws_after_recovery.send_text.assert_awaited_once_with(
            orjson.dumps(
                {"type": "deltas", "data": [{"sequence_number": 42}]},
                default=str,
            ).decode("utf-8")
        )
    finally:
        release_stalled.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await isolated_manager.close_all()
        for handler_task in list(handler_tasks):
            handler_task.cancel()
        if handler_tasks:
            await asyncio.gather(*handler_tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_broadcast_serialises_once_with_orjson_and_sends_text_to_all(
    monkeypatch: pytest.MonkeyPatch,
):
    """Serialise live broadcast payload once across N subscribers via send_text."""
    manager = WebSocketConnectionManager()
    sent_payloads: list[str] = []

    def _make_recording_ws() -> AsyncMock:
        ws = _mock_ws()

        async def _record(text_payload: str) -> None:
            sent_payloads.append(text_payload)

        ws.send_text = AsyncMock(side_effect=_record)
        return ws

    sockets = [_make_recording_ws() for _ in range(5)]
    for ws in sockets:
        manager.subscribe(ws, "AAPL")

    serialise_calls = 0
    original_serialise = ws_manager_module._serialise_ws_payload

    def spy_serialise(message: dict) -> str:
        nonlocal serialise_calls
        serialise_calls += 1
        return original_serialise(message)

    monkeypatch.setattr(ws_manager_module, "_serialise_ws_payload", spy_serialise)

    message = {"type": "deltas", "data": [{"sequence_number": 7, "price": "100.00"}]}
    manager.broadcast(message, "AAPL")
    await asyncio.sleep(0.02)

    assert serialise_calls == 1
    assert len(sent_payloads) == 5
    # Every subscriber receives the exact same pre-serialised JSON text.
    assert len({id(payload) for payload in sent_payloads}) == 1
    assert orjson.loads(sent_payloads[0]) == message
    for ws in sockets:
        ws.send_json.assert_not_called()
    await manager.close_all()


@pytest.mark.asyncio
async def test_complete_bootstrap_reuses_pre_serialised_payload_unless_filtered(
    monkeypatch: pytest.MonkeyPatch,
):
    """Reuse broadcast JSON for unfiltered batches; re-encode only filtered."""
    manager = WebSocketConnectionManager()
    sent_payloads: list[str] = []
    ws = _mock_ws()

    async def _record_send(text_payload: str) -> None:
        sent_payloads.append(text_payload)

    ws.send_text = AsyncMock(side_effect=_record_send)
    client = manager.subscribe(ws, "AAPL", bootstrap=True)

    serialise_calls: list[tuple[dict, str]] = []
    original_serialise = ws_manager_module._serialise_ws_payload

    def spy_serialise(message: dict) -> str:
        encoded = original_serialise(message)
        serialise_calls.append((message, encoded))
        return encoded

    monkeypatch.setattr(ws_manager_module, "_serialise_ws_payload", spy_serialise)

    all_newer_batch = {
        "type": "deltas",
        "data": [{"sequence_number": 6}, {"sequence_number": 7}],
    }
    mixed_batch = {
        "type": "deltas",
        "data": [{"sequence_number": 4}, {"sequence_number": 8}],
    }
    non_delta_message = {"type": "heartbeat", "ts": 123}

    try:
        manager.broadcast(all_newer_batch, "AAPL")
        manager.broadcast(mixed_batch, "AAPL")
        manager.broadcast(non_delta_message, "AAPL")

        assert len(serialise_calls) == 3
        assert sent_payloads == []
        pre_serialised_all_newer = serialise_calls[0][1]
        pre_serialised_non_delta = serialise_calls[2][1]

        assert manager.complete_bootstrap(ws, "AAPL", baseline_sequence=5) is True
        await asyncio.wait_for(client.queue.join(), timeout=1.0)

        # Only the partially filtered mixed batch is re-serialised on flush;
        # the all-newer delta batch and non-delta message reuse broadcast text.
        assert len(serialise_calls) == 4
        assert serialise_calls[3][0] == {
            "type": "deltas",
            "data": [{"sequence_number": 8}],
        }
        assert len(sent_payloads) == 3
        assert sent_payloads[0] is pre_serialised_all_newer
        assert orjson.loads(sent_payloads[1]) == {
            "type": "deltas",
            "data": [{"sequence_number": 8}],
        }
        assert sent_payloads[2] is pre_serialised_non_delta
    finally:
        await manager.close_all()
