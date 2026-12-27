import asyncio
from unittest.mock import AsyncMock, MagicMock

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
    """Creates a mock WebSocket with an async send_json."""
    ws = AsyncMock()
    ws.send_json = AsyncMock()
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

    client1.enqueue.assert_called_once_with(message)
    client2.enqueue.assert_called_once_with(message)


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

    ws.send_json.assert_called_once_with(message)
    await client.close()


@pytest.mark.asyncio
async def test_client_connection_enqueue_full_queue():
    """Tests that enqueue returns False when the queue is full."""
    ws = _mock_ws()
    # Pause send_json so the queue fills up.
    ws.send_json = AsyncMock(side_effect=lambda _: asyncio.sleep(10))
    client = ClientConnection(ws, max_queue_size=2)

    assert client.enqueue({"seq": 1}) is True
    assert client.enqueue({"seq": 2}) is True
    # Queue is now full.
    assert client.enqueue({"seq": 3}) is False

    await client.close()


@pytest.mark.asyncio
async def test_client_connection_send_loop_exits_on_dead_ws():
    """Tests that the sender task exits when send_json raises."""
    ws = _mock_ws()
    ws.send_json.side_effect = WebSocketDisconnect()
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
    ws.send_json = AsyncMock(side_effect=lambda _: asyncio.sleep(10))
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
    ws.send_json.assert_not_called()

    assert client.complete_bootstrap(baseline_sequence=2) is True
    await asyncio.sleep(0.01)

    ws.send_json.assert_awaited_once_with(
        {"type": "deltas", "data": [{"sequence_number": 3}]}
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

    def fake_from_url(url: str):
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
        ws_manager_module.Redis, "from_url", lambda _: FakeRedisClient()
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

    async def record_send(message: dict) -> None:
        first_delta_sent.set()

    ws.send_json = AsyncMock(side_effect=record_send)
    isolated_manager.subscribe(ws, "AAPL")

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

    def fake_from_url(url: str):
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
        ws.send_json.assert_awaited_once_with(
            {"type": "deltas", "data": [{"sequence_number": 1}]}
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

    isolated_manager.subscribe(ws_hung, "AAPL")
    isolated_manager.subscribe(ws_healthy, "AAPL")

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

    def fake_from_url(url: str):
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
    isolated_manager.subscribe(ws, "AAPL")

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
        ws_manager_module.Redis, "from_url", lambda _: FakeRedisClient()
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

    def fake_from_url(url: str):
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

    def fake_from_url(url: str):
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
