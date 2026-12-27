from typing import cast
from unittest.mock import AsyncMock, MagicMock

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaConnectionError

from order_book_simulator.gateway.app_state import app_state
from order_book_simulator.gateway.producer import OrderProducer


def _fake_producer(*, healthy: bool = True) -> MagicMock:
    """Create a mock producer with an async check_health method."""
    producer = MagicMock()
    producer.check_health = AsyncMock(return_value=healthy)
    return producer


def test_health_check_healthy(test_client, monkeypatch):
    """Returns 200 healthy when producer and Redis fan-out are active."""
    fake_task = MagicMock()
    fake_task.done.return_value = False
    producer = _fake_producer(healthy=True)
    monkeypatch.setattr(app_state, "producer", producer)
    monkeypatch.setattr(app_state, "redis_subscriber_task", fake_task)
    monkeypatch.setattr(app_state, "redis_pubsub_healthy", True)
    monkeypatch.setattr(app_state, "redis_pubsub_error", None)

    response = test_client.get("/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["components"]["kafka_producer"] == "healthy"
    assert body["components"]["redis_fanout"] == "healthy"
    assert "timestamp" in body
    producer.check_health.assert_awaited_once_with(use_cache=True)


def test_health_check_degraded_when_redis_fanout_down(test_client, monkeypatch):
    """Returns 503 degraded when the Redis Pub/Sub fan-out task is unhealthy."""
    fake_task = MagicMock()
    fake_task.done.return_value = True
    monkeypatch.setattr(app_state, "producer", _fake_producer(healthy=True))
    monkeypatch.setattr(app_state, "redis_subscriber_task", fake_task)
    monkeypatch.setattr(app_state, "redis_pubsub_healthy", False)
    monkeypatch.setattr(app_state, "redis_pubsub_error", "connection lost")

    response = test_client.get("/v1/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["components"]["redis_fanout"] == "unhealthy"
    assert body["components"]["redis_fanout_error"] == "connection lost"


def test_health_check_degraded_when_kafka_unhealthy(test_client, monkeypatch):
    """Returns 503 degraded when Kafka broker metadata probe fails."""
    fake_task = MagicMock()
    fake_task.done.return_value = False
    producer = _fake_producer(healthy=False)
    monkeypatch.setattr(app_state, "producer", producer)
    monkeypatch.setattr(app_state, "redis_subscriber_task", fake_task)
    monkeypatch.setattr(app_state, "redis_pubsub_healthy", True)
    monkeypatch.setattr(app_state, "redis_pubsub_error", None)

    response = test_client.get("/v1/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["components"]["kafka_producer"] == "unhealthy"
    assert body["components"]["redis_fanout"] == "healthy"
    producer.check_health.assert_awaited_once_with(use_cache=True)


def test_kafka_health_uses_live_metadata_probe_without_publishing(
    test_client, monkeypatch
):
    """Verify /v1/health/kafka probes metadata without writing to orders."""
    order_producer = OrderProducer()
    mock_kafka = MagicMock()
    mock_kafka.send_and_wait = AsyncMock()
    mock_kafka.client = MagicMock()
    mock_kafka.client.fetch_all_metadata = AsyncMock(return_value=object())
    order_producer.producer = cast(AIOKafkaProducer, mock_kafka)
    monkeypatch.setattr(app_state, "producer", order_producer)

    ok_response = test_client.get("/v1/health/kafka")
    assert ok_response.status_code == 200
    assert ok_response.json()["kafka_producer"] == "healthy"
    mock_kafka.send_and_wait.assert_not_awaited()
    assert mock_kafka.client.fetch_all_metadata.await_count == 1

    # Simulate broker failure; live check must not serve stale cached True.
    mock_kafka.client.fetch_all_metadata.side_effect = KafkaConnectionError(
        "broker down"
    )
    fail_response = test_client.get("/v1/health/kafka")
    assert fail_response.status_code == 503
    assert fail_response.json()["detail"]["kafka_producer"] == "unhealthy"
    mock_kafka.send_and_wait.assert_not_awaited()
    assert mock_kafka.client.fetch_all_metadata.await_count == 2
