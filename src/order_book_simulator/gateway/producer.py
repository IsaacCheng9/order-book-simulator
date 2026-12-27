import asyncio
import datetime
import logging
import os
import time
from uuid import UUID

import orjson
from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError
from fastapi import HTTPException

from order_book_simulator.common.events import (
    EVENT_SCHEMA_VERSION,
    ORDER_EVENT_SCHEMA_VERSION,
)
from order_book_simulator.common.models import OrderRecord, TimeInForce

logger = logging.getLogger(__name__)


class OrderProducer:
    """Handles asynchronous production of order messages to Kafka."""

    def __init__(
        self,
        bootstrap_servers: str | None = None,
        topic: str = "orders",
        max_retries: int = 5,
        retry_delay: int = 5,
        max_batch_size: int = 8192,
        linger_ms: int = 0,
        health_check_timeout: float = 1.5,
        health_cache_ttl: float = 5.0,
    ):
        """
        Creates a new order producer.

        Args:
            bootstrap_servers: Kafka bootstrap servers string. Defaults to
                ``KAFKA_BOOTSTRAP_SERVERS`` or ``kafka:9092``.
            topic: Kafka topic to produce to.
            max_retries: Maximum number of connection attempts.
            retry_delay: Delay between connection attempts in seconds.
            max_batch_size: Maximum size of buffered records in bytes.
            linger_ms: Time to wait for more records before sending a batch.
            health_check_timeout: Timeout in seconds for Kafka metadata probes.
            health_cache_ttl: Cache lifetime in seconds for cached health checks.
        """
        self.producer: AIOKafkaProducer | None = None
        self.bootstrap_servers = bootstrap_servers or os.getenv(
            "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"
        )
        self.topic = topic
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.max_batch_size = max_batch_size
        self.linger_ms = linger_ms
        self.health_check_timeout = health_check_timeout
        self.health_cache_ttl = health_cache_ttl
        self._last_health_result: bool | None = None
        self._last_health_checked_at: float | None = None
        self._health_check_lock = asyncio.Lock()

    async def start(self) -> None:
        """
        Initialises the Kafka producer with retry logic.

        Raises:
            Exception: If connection to Kafka fails after max retries.
        """
        self.producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap_servers,
            linger_ms=self.linger_ms,
            max_batch_size=self.max_batch_size,
            compression_type=None,
            acks="all",
            enable_idempotence=True,
        )

        for attempt in range(self.max_retries):
            try:
                await self.producer.start()
                self._last_health_result = None
                self._last_health_checked_at = None
                logger.info(
                    f"Successfully connected to Kafka at {self.bootstrap_servers}"
                )
                return
            except Exception as e:
                if attempt == self.max_retries - 1:
                    logger.error(
                        f"Failed to connect to Kafka after {self.max_retries} "
                        f"attempts: {e}"
                    )
                    raise
                logger.warning(
                    "Failed to connect to Kafka (attempt "
                    f"{attempt + 1}/{self.max_retries}). "
                    f"Retrying in {self.retry_delay} seconds..."
                )
                await asyncio.sleep(self.retry_delay)

    async def stop(self) -> None:
        """Cleans up the Kafka producer."""
        producer = self.producer
        self.producer = None
        self._last_health_result = None
        self._last_health_checked_at = None
        if producer:
            await producer.stop()
            logger.info("Kafka producer stopped")

    async def cancel_order(self, order_id: UUID, stock_id: UUID, ticker: str) -> None:
        """
        Publishes an order cancellation to Kafka.

        Args:
            order_id: The ID of the order to cancel.
            stock_id: The ID of the stock to cancel the order for.
            ticker: The ticker symbol of the stock to cancel the order for.
        """
        if not self.producer:
            raise HTTPException(
                status_code=503,
                detail="Order processing service is unavailable",
            )

        cancel_record = {
            "schema_version": EVENT_SCHEMA_VERSION,
            "type": "cancel",
            "order_id": str(order_id),
            "stock_id": str(stock_id),
            "ticker": ticker,
            "cancelled_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        logger.info(f"Publishing cancellation for order: {order_id}")

        try:
            await self.producer.send_and_wait(
                self.topic,
                orjson.dumps(cancel_record),
            )
            logger.info(
                f"Order cancellation for {order_id} successfully published to Kafka"
            )
        except KafkaError as exc:
            logger.error(f"Failed to publish cancellation to Kafka: {exc}")
            raise HTTPException(
                status_code=500,
                detail="Failed to submit order cancellation",
            ) from exc

    async def send_order(self, order_record: OrderRecord) -> None:
        """
        Publishes an order to Kafka for processing by the matching engine.

        Args:
            order_record: The order record to send to Kafka.

        Raises:
            HTTPException: If the producer is not available.
        """
        if not self.producer:
            raise HTTPException(
                status_code=503,
                detail="Order processing service is unavailable",
            )

        raw_tif = order_record["time_in_force"]
        if isinstance(raw_tif, TimeInForce):
            tif_value = raw_tif.value
        elif raw_tif is None:
            tif_value = TimeInForce.GTC.value
        else:
            tif_value = TimeInForce(raw_tif).value

        # Convert types before serialising.
        kafka_record = {
            "schema_version": ORDER_EVENT_SCHEMA_VERSION,
            "type": "order",
            "id": str(order_record["id"]),
            "user_id": (
                str(order_record["user_id"])
                if order_record.get("user_id") is not None
                else None
            ),
            "stock_id": str(order_record["stock_id"]),
            "ticker": order_record["ticker"],
            "order_type": order_record["type"].value,
            "side": order_record["side"].value,
            "price": (
                str(order_record["price"])
                if order_record["price"] is not None
                else None
            ),
            "quantity": str(order_record["quantity"]),
            "time_in_force": tif_value,
            "client_order_id": order_record["client_order_id"],
            "gateway_received_at": order_record["gateway_received_at"],
        }

        logger.info(
            f"Publishing order: id={kafka_record['id']}, "
            f"order_type={kafka_record['order_type']}, side={kafka_record['side']}, "
            f"price={kafka_record['price']}, quantity={kafka_record['quantity']}"
        )

        try:
            await self.producer.send_and_wait(
                self.topic,
                orjson.dumps(kafka_record),
            )
            logger.info(f"Order {kafka_record['id']} successfully published to Kafka")
        except KafkaError as exc:
            logger.error(f"Failed to publish order to Kafka: {exc}")
            raise HTTPException(
                status_code=500,
                detail="Failed to submit order",
            ) from exc

    def _get_cached_health(self) -> bool | None:
        """Return the cached health probe result if still within TTL."""
        if (
            self._last_health_result is not None
            and self._last_health_checked_at is not None
            and (time.monotonic() - self._last_health_checked_at)
            < self.health_cache_ttl
        ):
            return self._last_health_result
        return None

    async def _probe_broker_metadata(self) -> bool:
        """Fetch Kafka broker metadata within ``health_check_timeout``."""
        probe_producer = self.producer
        if not probe_producer:
            self._last_health_result = None
            self._last_health_checked_at = None
            return False

        try:
            await asyncio.wait_for(
                probe_producer.client.fetch_all_metadata(),
                timeout=self.health_check_timeout,
            )
            healthy = True
        except (KafkaError, OSError, TimeoutError) as exc:
            logger.error(f"Kafka health check failed: {exc}")
            healthy = False

        if self.producer is probe_producer:
            self._last_health_result = healthy
            self._last_health_checked_at = time.monotonic()
        return healthy

    async def check_health(self, use_cache: bool = False) -> bool:
        """Check Kafka broker connectivity using a metadata probe.

        Fetches cluster metadata from Kafka brokers without writing records to
        the ``orders`` topic. When ``use_cache`` is True, returns the previous
        probe result while it is within ``health_cache_ttl`` seconds old and
        coalesces concurrent cache-miss probes behind a lock.

        Args:
            use_cache: Whether to reuse a recent cached probe result within
                ``health_cache_ttl``.

        Returns:
            True if Kafka broker metadata responds within the timeout, False
            otherwise.
        """
        if not self.producer:
            self._last_health_result = None
            self._last_health_checked_at = None
            return False

        if not use_cache:
            return await self._probe_broker_metadata()

        cached = self._get_cached_health()
        if cached is not None:
            return cached

        async with self._health_check_lock:
            if not self.producer:
                self._last_health_result = None
                self._last_health_checked_at = None
                return False
            cached = self._get_cached_health()
            if cached is not None:
                return cached
            return await self._probe_broker_metadata()
