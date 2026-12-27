import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import orjson
from aiokafka import AIOKafkaProducer

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.events import EVENT_SCHEMA_VERSION
from order_book_simulator.common.models import Delta
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching.order_book import OrderBook
from order_book_simulator.multicast.multicast_publisher import MulticastPublisher

logger = logging.getLogger(__name__)

# Conservative per-message byte budget well below Kafka's 1 MiB default limit.
MAX_MARKET_DATA_MESSAGE_BYTES = 512 * 1024


def _build_market_data_payloads(
    *,
    stock_id: UUID,
    ticker: str,
    timestamp: str,
    sequence_number: int,
    order_updates: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    max_message_bytes: int = MAX_MARKET_DATA_MESSAGE_BYTES,
) -> list[bytes]:
    """Pack order updates and trades into bounded market-data Kafka payloads.

    Omits full order book depth and emits all order_updates before any trades
    so PostgreSQL foreign keys on trade rows remain satisfied even when a large
    sweep spans multiple Kafka messages or database batches.

    Args:
        stock_id: The stock UUID.
        ticker: The stock ticker symbol.
        timestamp: Deterministic ISO-8601 UTC event timestamp.
        sequence_number: Current delta sequence number for the stock.
        order_updates: Canonical order state updates produced by matching.
        trades: Serialised trade records produced by matching.
        max_message_bytes: Conservative per-message byte budget.

    Returns:
        One or more JSON-encoded market-data payloads bounded by
        max_message_bytes when individual records fit the budget.
    """
    header = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "stock_id": str(stock_id),
        "ticker": ticker,
        "timestamp": timestamp,
        "sequence_number": sequence_number,
    }
    empty_payload = orjson.dumps({**header, "trades": [], "order_updates": []})
    if not order_updates and not trades:
        return [empty_payload]

    base_bytes = len(empty_payload)
    chunks: list[bytes] = []
    chunk_updates: list[dict[str, Any]] = []
    chunk_trades: list[dict[str, Any]] = []
    chunk_bytes = base_bytes

    def _flush_chunk() -> None:
        nonlocal chunk_updates, chunk_trades, chunk_bytes
        chunks.append(
            orjson.dumps(
                {
                    **header,
                    "trades": chunk_trades,
                    "order_updates": chunk_updates,
                }
            )
        )
        chunk_updates = []
        chunk_trades = []
        chunk_bytes = base_bytes

    for update in order_updates:
        item_size = len(orjson.dumps(update))
        sep = 1 if chunk_updates else 0
        if chunk_updates and chunk_bytes + sep + item_size >= max_message_bytes:
            _flush_chunk()
            sep = 0
        chunk_updates.append(update)
        chunk_bytes += sep + item_size

    for trade in trades:
        item_size = len(orjson.dumps(trade))
        sep = 1 if chunk_trades else 0
        if (
            chunk_updates or chunk_trades
        ) and chunk_bytes + sep + item_size >= max_message_bytes:
            _flush_chunk()
            sep = 0
        chunk_trades.append(trade)
        chunk_bytes += sep + item_size

    if chunk_updates or chunk_trades:
        _flush_chunk()

    return chunks


class MatchingEngine:
    """
    Coordinates order processing across multiple stocks.
    """

    def __init__(
        self,
        kafka_producer: AIOKafkaProducer,
        analytics: MarketDataAnalytics,
        multicast_publisher: MulticastPublisher | None = None,
    ):
        """
        Creates a new matching engine to coordinate between order books and
        market data.

        Args:
            kafka_producer: The Kafka producer to use for publishing market
                            data.
            analytics: The analytics service to record market data.
            multicast_publisher: The multicast publisher to use for publishing
                delta messages.
        """
        self.order_books: dict[UUID, OrderBook] = {}
        self.producer: AIOKafkaProducer = kafka_producer
        self.analytics: MarketDataAnalytics = analytics
        self.multicast_publisher: MulticastPublisher | None = multicast_publisher

    def _publish_deltas_to_multicast(
        self,
        deltas: list[Delta],
        encoded_deltas: list[bytes] | None = None,
    ) -> None:
        """Publish deltas to the multicast group without failing order matching.

        Args:
            deltas: The list of deltas to publish.
            encoded_deltas: Optional pre-encoded JSON bytes aligned 1:1 with
                ``deltas``.
        """
        if not self.multicast_publisher:
            return
        payloads = (
            encoded_deltas
            if encoded_deltas is not None and len(encoded_deltas) == len(deltas)
            else [orjson.dumps(delta.to_dict()) for delta in deltas]
        )
        for delta, encoded_delta in zip(deltas, payloads, strict=True):
            try:
                self.multicast_publisher.send(
                    delta.ticker,
                    delta.sequence_number,
                    encoded_delta,
                )
            except OSError as exc:
                logger.warning(
                    "Multicast delta send failed for "
                    f"{delta.ticker} seq={delta.sequence_number}: {exc}"
                )
                if delta.sequence_number > 0:
                    self.multicast_publisher.seed_sequence(
                        delta.ticker, delta.sequence_number
                    )

    async def _publish_market_data(
        self,
        stock_id: UUID,
        ticker: str,
        order_book: OrderBook,
        trades: list[dict[str, Any]],
        order_updates: list[dict[str, Any]] | None = None,
        event_time: datetime | None = None,
    ) -> None:
        """
        Publishes market data updates for a stock.

        Args:
            stock_id: The unique identifier for the stock.
            ticker: The ticker symbol for the stock.
            order_book: The order book for the stock.
            trades: The list of trades that triggered this update.
            order_updates: Canonical order state updates produced by the
                matching step.
            event_time: Deterministic UTC event timestamp.
        """
        resolved_time = event_time if event_time is not None else datetime.now(UTC)
        # Serialise trades for Kafka and Redis.
        if trades:
            for trade in trades:
                if "id" in trade:
                    trade["id"] = str(trade["id"])
                if "timestamp" not in trade:
                    trade["timestamp"] = resolved_time.isoformat()
                trade["price"] = str(trade["price"])
                trade["quantity"] = str(trade["quantity"])
                trade["buyer_order_id"] = str(trade["buyer_order_id"])
                trade["seller_order_id"] = str(trade["seller_order_id"])
                trade["stock_id"] = str(trade["stock_id"])
            await order_book_cache.append_trades(stock_id, trades)

        payloads = _build_market_data_payloads(
            stock_id=stock_id,
            ticker=ticker,
            timestamp=resolved_time.isoformat(),
            sequence_number=order_book.delta_buffer.current_sequence,
            order_updates=order_updates if order_updates is not None else [],
            trades=trades,
        )
        for encoded_payload in payloads:
            await self.producer.send_and_wait("market-data", encoded_payload)

        # Record analytics using the order book's O(1) top-of-book prices and
        # incrementally maintained bid/ask depths.
        await self.analytics.record_state_from_order_book(
            stock_id=stock_id,
            last_trade_price=Decimal(trades[-1]["price"]) if trades else None,
            last_trade_quantity=Decimal(trades[-1]["quantity"]) if trades else None,
            trades=trades,
            sequence_number=order_book.delta_buffer.current_sequence,
            best_bid=order_book.best_bid,
            best_ask=order_book.best_ask,
            bid_depth=order_book.total_bid_depth,
            ask_depth=order_book.total_ask_depth,
        )

    @staticmethod
    def _parse_event_time(raw_value: Any) -> datetime:
        """Resolve a deterministic UTC event timestamp from a Kafka message."""
        if isinstance(raw_value, datetime):
            return (
                raw_value
                if raw_value.tzinfo is not None
                else raw_value.replace(tzinfo=UTC)
            )
        if isinstance(raw_value, str):
            parsed = datetime.fromisoformat(raw_value)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return datetime.now(UTC)

    async def sync_state_to_cache(
        self,
        should_continue: Callable[[], bool] | None = None,
    ) -> None:
        """Sync rebuilt in-memory order books and delta buffers to Redis.

        Called after each committed-offset Kafka replay (on startup and after
        rebalances) so Redis holds the current snapshot, bounded delta history,
        and sequence watermark for every recovered stock, even if Redis started
        empty. When a multicast publisher is configured, also seeds recovered
        per-symbol sequence numbers.

        Args:
            should_continue: Optional callback checked before each Redis write
                and multicast seed to abort immediately on partition
                revocation.
        """
        for stock_id, order_book in list(self.order_books.items()):
            if (
                should_continue is not None and not should_continue()
            ) or self.order_books.get(stock_id) is not order_book:
                break
            current_sequence = order_book.delta_buffer.current_sequence
            await order_book_cache.replace_order_book_and_deltas(
                stock_id,
                order_book.get_full_snapshot(),
                order_book.delta_buffer.get_recent_deltas(),
                current_sequence,
            )
            if (
                should_continue is not None and not should_continue()
            ) or self.order_books.get(stock_id) is not order_book:
                break
            if self.multicast_publisher is not None and current_sequence > 0:
                self.multicast_publisher.seed_sequence(
                    order_book.ticker, current_sequence
                )

    async def cancel_order(
        self,
        cancel_message: dict[str, Any],
        *,
        publish: bool = True,
    ) -> dict[str, Any]:
        """Cancel an order from the order book.

        Args:
            cancel_message: Dictionary containing order_id and stock_id.
            publish: Whether to publish downstream Redis, Kafka, analytics,
                and multicast side effects. Set to False during startup replay.

        Returns:
            Dictionary with cancellation result.
        """
        order_id = cancel_message["order_id"]
        stock_id = UUID(cancel_message["stock_id"])
        order_book = self.order_books.get(stock_id)
        if not order_book:
            return {"success": False, "reason": "Order book not found"}

        cancel_time = self._parse_event_time(cancel_message.get("cancelled_at"))
        is_success = order_book.cancel_order(
            order_id,
            timestamp=cancel_time.timestamp(),
            cancelled_at=cancel_time,
        )
        if not is_success:
            return {"success": False, "reason": "Order not found"}

        if not publish:
            return {"success": True, "reason": "Order cancelled"}

        # Update the order book cache atomically with its deltas and sequence
        # watermark so concurrent readers never observe a torn snapshot/seq.
        # Redis Pub/Sub and UDP multicast remain at-least-once on crash replay;
        # clients deduplicate by sequence number.
        deltas = order_book.last_deltas
        snapshot = order_book.get_full_snapshot()
        encoded_deltas = [orjson.dumps(delta.to_dict()) for delta in deltas]
        await order_book_cache.store_order_book_and_deltas(
            stock_id,
            snapshot,
            deltas,
            encoded_deltas=encoded_deltas,
        )
        if deltas:
            await order_book_cache.publish_deltas(
                order_book.ticker,
                deltas,
                encoded_deltas=encoded_deltas,
            )
            self._publish_deltas_to_multicast(deltas, encoded_deltas)

        # Publish market data update.
        await self._publish_market_data(
            stock_id,
            order_book.ticker,
            order_book,
            [],  # No trades from the cancellation.
            order_updates=order_book.last_order_updates,
            event_time=cancel_time,
        )
        return {"success": True, "reason": "Order cancelled"}

    async def process_order(
        self,
        order_message: dict[str, Any],
        *,
        publish: bool = True,
    ) -> None:
        """Process an incoming order message.

        Args:
            order_message: The deserialised order message from Kafka.
            publish: Whether to publish downstream Redis, Kafka, analytics,
                and multicast side effects. Set to False during startup replay.
        """
        stock_id = UUID(order_message["stock_id"])
        ticker = order_message["ticker"]
        order_book = self.order_books.get(stock_id)
        if not order_book:
            order_book = OrderBook(stock_id, ticker)
            self.order_books[stock_id] = order_book

        order_id = order_message["id"]
        normalised_id = order_id if isinstance(order_id, UUID) else UUID(str(order_id))
        if normalised_id in order_book.processed_order_ids:
            return

        # Derive deterministic processing time from the source record when
        # available so startup replay reproduces identical timestamps.
        event_time = self._parse_event_time(
            order_message.get("gateway_received_at") or order_message.get("created_at")
        )
        order_payload = {**order_message, "created_at": event_time}
        trades = order_book.add_order(order_payload)

        if not publish:
            return

        # Cache the order book state atomically with its deltas and sequence
        # watermark so concurrent readers never observe a torn snapshot/seq.
        # Redis Pub/Sub and UDP multicast remain at-least-once on crash replay;
        # clients deduplicate by sequence number.
        deltas = order_book.last_deltas
        snapshot = order_book.get_full_snapshot()
        encoded_deltas = [orjson.dumps(delta.to_dict()) for delta in deltas]
        await order_book_cache.store_order_book_and_deltas(
            stock_id,
            snapshot,
            deltas,
            encoded_deltas=encoded_deltas,
        )
        if deltas:
            await order_book_cache.publish_deltas(
                ticker,
                deltas,
                encoded_deltas=encoded_deltas,
            )
            self._publish_deltas_to_multicast(deltas, encoded_deltas)

        # Always publish market data updates, even if no trades occurred.
        await self._publish_market_data(
            stock_id,
            ticker,
            order_book,
            trades or [],
            order_updates=order_book.last_order_updates,
            event_time=event_time,
        )
