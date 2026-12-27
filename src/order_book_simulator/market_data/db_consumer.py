import asyncio
import logging
import os
import time
from typing import Any
from uuid import UUID

import orjson
from aiokafka import AIOKafkaConsumer, ConsumerRecord, TopicPartition

from order_book_simulator.common.events import (
    EventValidationError,
    validate_market_data_event,
)
from order_book_simulator.database.connection import AsyncSessionLocal
from order_book_simulator.market_data.persistence import (
    persist_orders,
    persist_trades_batch,
)

logger = logging.getLogger(__name__)

# Permanent payload/schema errors are skipped and acknowledged behind earlier
# buffered offsets; transient persistence errors still retry and propagate.
MALFORMED_MESSAGE_ERRORS = (
    orjson.JSONDecodeError,
    EventValidationError,
    TypeError,
)


class MarketDataDBConsumer:
    """Consume market data events from Kafka and persist them to PostgreSQL."""

    def __init__(
        self,
        bootstrap_servers: str | None = None,
        topic: str = "market-data",
        group_id: str = "market-data",
        batch_size: int = 50,
        batch_timeout_ms: int = 100,
        max_flush_retries: int = 3,
        retry_backoff_ms: int = 100,
        max_retries: int = 5,
        retry_delay: int = 5,
    ):
        """
        Creates a new market data DB consumer.

        Args:
            bootstrap_servers: Kafka bootstrap servers string. Defaults to
                ``KAFKA_BOOTSTRAP_SERVERS`` or ``kafka:9092``.
            topic: Kafka topic to consume from.
            group_id: Consumer group ID.
            batch_size: Number of entries to process in each batch.
            batch_timeout_ms: Timeout for batch processing in milliseconds.
            max_flush_retries: Maximum attempts to persist a failed batch.
            retry_backoff_ms: Delay between failed persistence attempts.
            max_retries: Maximum Kafka startup connection attempts.
            retry_delay: Delay between Kafka startup connection retries in seconds.
        """
        self.consumer: AIOKafkaConsumer | None = None
        self.bootstrap_servers: str = bootstrap_servers or os.getenv(
            "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"
        )
        self.topic: str = topic
        self.group_id: str = group_id
        self.batch: list[dict[str, Any]] = []
        self.pending_offsets: dict[TopicPartition, int] = {}
        self.batch_size: int = batch_size
        self.batch_timeout: float = batch_timeout_ms / 1000.0
        self.max_flush_retries: int = max_flush_retries
        self.retry_backoff: float = retry_backoff_ms / 1000.0
        self.max_retries: int = max_retries
        self.retry_delay: int = retry_delay
        self.last_flush: float = time.time()

    async def _flush_batch(self) -> None:
        if not self.batch:
            return

        batch = list(self.batch)
        offsets = dict(self.pending_offsets)
        for attempt in range(1, self.max_flush_retries + 1):
            try:
                await self._persist_batch(batch)
                break
            except Exception as exc:
                if attempt >= self.max_flush_retries:
                    logger.exception(
                        "Failed to flush market data batch after "
                        f"{self.max_flush_retries} attempts"
                    )
                    raise
                logger.warning(
                    "Failed to flush market data batch "
                    f"(attempt {attempt}/{self.max_flush_retries}): {exc}. "
                    f"Retrying in {self.retry_backoff:.3f} seconds..."
                )
                await asyncio.sleep(self.retry_backoff)

        await self._commit_offsets(offsets)
        self.batch.clear()
        self.pending_offsets.clear()
        self.last_flush = time.time()
        logger.debug(f"Flushed batch of {len(batch)} market data entries to Postgres")

    async def _persist_batch(self, batch: list[dict[str, Any]]) -> None:
        all_order_updates: list[dict[str, Any]] = []
        all_trades: list[tuple[UUID, dict[str, Any]]] = []
        for data in batch:
            raw_stock_id = data["stock_id"]
            stock_id = (
                raw_stock_id
                if isinstance(raw_stock_id, UUID)
                else UUID(str(raw_stock_id))
            )
            order_updates = data.get("order_updates")
            if order_updates:
                all_order_updates.extend(order_updates)
            trades = data.get("trades")
            if trades:
                for trade in trades:
                    all_trades.append((stock_id, trade))

        if not all_order_updates and not all_trades:
            return

        async with AsyncSessionLocal() as session, session.begin():
            # Upsert all canonical orders strictly before inserting trades so
            # foreign-key constraints hold across single and chunked sweeps.
            persisted_order_ids = (
                await persist_orders(all_order_updates, session)
                if all_order_updates
                else set()
            )
            if all_trades:
                await persist_trades_batch(
                    all_trades,
                    session,
                    known_order_ids=persisted_order_ids,
                )

    async def _commit_offsets(self, offsets: dict[TopicPartition, int]) -> None:
        if not offsets or self.consumer is None:
            return

        await self.consumer.commit(offsets)

    async def _commit_message_offset(self, message: ConsumerRecord) -> None:
        topic_partition = TopicPartition(message.topic, message.partition)
        await self._commit_offsets({topic_partition: message.offset + 1})

    async def _acknowledge_skipped_message(self, message: ConsumerRecord) -> None:
        """Acknowledge a skipped record without committing past buffered data."""
        topic_partition = TopicPartition(message.topic, message.partition)
        if topic_partition in self.pending_offsets:
            self._track_pending_offset(message)
            return

        await self._commit_message_offset(message)

    def _track_pending_offset(self, message: ConsumerRecord) -> None:
        topic_partition = TopicPartition(message.topic, message.partition)
        next_offset = message.offset + 1
        self.pending_offsets[topic_partition] = max(
            next_offset,
            self.pending_offsets.get(topic_partition, 0),
        )

    def _add_to_batch(
        self,
        data: dict[str, Any],
        message: ConsumerRecord,
    ) -> None:
        self.batch.append(data)
        self._track_pending_offset(message)

    def _should_flush(self) -> bool:
        return bool(self.batch) and (
            len(self.batch) >= self.batch_size
            or time.time() - self.last_flush >= self.batch_timeout
        )

    def _decode_message(self, message: ConsumerRecord) -> dict[str, Any] | None:
        if not message.value:
            return None

        data = orjson.loads(message.value)
        if not isinstance(data, dict):
            raise TypeError("Market data message payload must be a JSON object")
        return validate_market_data_event(data)

    def _log_skipped_message(
        self,
        message: ConsumerRecord,
        error: Exception,
    ) -> None:
        payload_repr = (
            message.value[:500].decode("utf-8", errors="replace")
            if message.value
            else None
        )
        logger.error(
            "Skipping malformed market data Kafka message: "
            f"error_type={type(error).__name__}, "
            f"error={error!s}, "
            f"topic={message.topic}, "
            f"partition={message.partition}, "
            f"offset={message.offset}, "
            f"payload={payload_repr!r}"
        )

    async def start(self) -> None:
        """
        Starts consuming market data from the Kafka topic and processes it in
        batches.
        """
        self.consumer = AIOKafkaConsumer(
            self.topic,
            bootstrap_servers=self.bootstrap_servers,
            group_id=self.group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        for attempt in range(self.max_retries):
            try:
                await self.consumer.start()
                logger.info(
                    f"Started consuming from {self.topic} on {self.bootstrap_servers}"
                )
                break
            except Exception as exc:
                if attempt == self.max_retries - 1:
                    logger.error(
                        f"Failed to connect to Kafka after {self.max_retries} "
                        f"attempts: {exc!s}"
                    )
                    await self.stop()
                    raise
                logger.warning(
                    "Failed to connect to Kafka (attempt "
                    f"{attempt + 1}/{self.max_retries}). "
                    f"Retrying in {self.retry_delay} seconds..."
                )
                await asyncio.sleep(self.retry_delay)

        flush_failed = False
        try:
            while True:
                records = await self.consumer.getmany(
                    timeout_ms=max(1, int(self.batch_timeout * 1000)),
                    max_records=self.batch_size,
                )

                for messages in records.values():
                    for message in messages:
                        try:
                            data = self._decode_message(message)
                        except MALFORMED_MESSAGE_ERRORS as exc:
                            self._log_skipped_message(message, exc)
                            await self._acknowledge_skipped_message(message)
                            continue

                        if data is None:
                            await self._acknowledge_skipped_message(message)
                            continue

                        self._add_to_batch(data, message)
                        if self._should_flush():
                            try:
                                await self._flush_batch()
                            except Exception:
                                flush_failed = True
                                raise

                if self._should_flush():
                    try:
                        await self._flush_batch()
                    except Exception:
                        flush_failed = True
                        raise
        finally:
            try:
                if not flush_failed:
                    await self._flush_batch()
            finally:
                await self.stop()
                logger.info(
                    f"Stopped consuming from {self.topic} on {self.bootstrap_servers}"
                )

    async def stop(self) -> None:
        """
        Stops the Kafka consumer.
        """
        if self.consumer:
            await self.consumer.stop()
            self.consumer = None


async def main():
    """Main entry point for the market data DB consumer."""
    logging.basicConfig(level=logging.INFO)
    consumer = MarketDataDBConsumer()

    try:
        await consumer.start()
    except KeyboardInterrupt:
        logger.info("Shutting down Market Data DB Consumer...")
    finally:
        await consumer.stop()


if __name__ == "__main__":
    asyncio.run(main())
