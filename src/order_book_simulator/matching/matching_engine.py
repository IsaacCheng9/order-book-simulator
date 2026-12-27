import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import orjson
from aiokafka import AIOKafkaProducer

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.events import (
    LEGACY_ORDER_EVENT_SCHEMA_VERSION,
    MARKET_DATA_EVENT_SCHEMA_VERSION,
)
from order_book_simulator.common.models import Delta
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching.order_book import OrderBook
from order_book_simulator.multicast.multicast_publisher import MulticastPublisher

logger = logging.getLogger(__name__)

# Conservative per-message byte budget well below Kafka's 1 MiB default limit.
MAX_MARKET_DATA_MESSAGE_BYTES = 512 * 1024


class FencedWriteError(RuntimeError):
    """Raised when a Redis write is rejected by a newer fencing token."""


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
        "schema_version": MARKET_DATA_EVENT_SCHEMA_VERSION,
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
        self._ownership_epoch: int | None = None
        self.producer: AIOKafkaProducer = kafka_producer
        self.analytics: MarketDataAnalytics = analytics
        self.multicast_publisher: MulticastPublisher | None = multicast_publisher

    def set_ownership_epoch(self, epoch: int | None) -> None:
        """Set or clear the active Kafka assignment fencing epoch.

        Args:
            epoch: Positive monotonic epoch bound to the active Kafka
                assignment, or None when no partitions are owned.

        Raises:
            ValueError: If epoch is provided and is not a positive integer.
        """
        if epoch is not None and (isinstance(epoch, bool) or epoch <= 0):
            raise ValueError("ownership epoch must be a positive integer or None")
        self._ownership_epoch = epoch

    def clear_fence_tokens(self) -> None:
        """Clear the active Redis fencing epoch."""
        self.set_ownership_epoch(None)

    def _get_fence_args(self, stock_id: UUID) -> tuple[str | None, int | None]:
        """Return (fence_key, fence_token) when an ownership epoch is active."""
        if self._ownership_epoch is None:
            return None, None
        return order_book_cache.get_fence_key(stock_id), self._ownership_epoch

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

    @staticmethod
    def _serialise_trades(
        trades: list[dict[str, Any]],
        resolved_time: datetime,
    ) -> list[dict[str, Any]]:
        """Normalise trade fields to JSON-ready strings once for Kafka/Redis."""
        timestamp_iso = resolved_time.isoformat()
        serialised: list[dict[str, Any]] = []
        for trade in trades:
            normalised = dict(trade)
            if "id" in normalised:
                normalised["id"] = str(normalised["id"])
            if "timestamp" not in normalised:
                normalised["timestamp"] = timestamp_iso
            normalised["price"] = str(normalised["price"])
            normalised["quantity"] = str(normalised["quantity"])
            normalised["buyer_order_id"] = str(normalised["buyer_order_id"])
            normalised["seller_order_id"] = str(normalised["seller_order_id"])
            normalised["stock_id"] = str(normalised["stock_id"])
            serialised.append(normalised)
        return serialised

    async def _record_analytics_state(
        self,
        *,
        stock_id: UUID,
        order_book: OrderBook,
        serialised_trades: list[dict[str, Any]],
        fence_key: str | None = None,
        fence_token: int | None = None,
    ) -> bool:
        """Record book depth and trades to analytics under the active fence.

        Returns:
            True if applied or superseded under a valid fence, or False if
            rejected by a newer fencing token.
        """
        result = await self.analytics.record_state_from_order_book(
            stock_id=stock_id,
            last_trade_price=(
                Decimal(serialised_trades[-1]["price"]) if serialised_trades else None
            ),
            last_trade_quantity=(
                Decimal(serialised_trades[-1]["quantity"])
                if serialised_trades
                else None
            ),
            trades=serialised_trades,
            sequence_number=order_book.delta_buffer.current_sequence,
            best_bid=order_book.best_bid,
            best_ask=order_book.best_ask,
            bid_depth=order_book.total_bid_depth,
            ask_depth=order_book.total_ask_depth,
            fence_key=fence_key,
            fence_token=fence_token,
        )
        return result is not False

    async def _publish_market_data(
        self,
        stock_id: UUID,
        ticker: str,
        order_book: OrderBook,
        trades: list[dict[str, Any]],
        order_updates: list[dict[str, Any]] | None = None,
        event_time: datetime | None = None,
        *,
        trades_serialised: bool = False,
        should_continue: Callable[[], bool] | None = None,
    ) -> None:
        """
        Publishes market data updates for a stock to Kafka.

        Args:
            stock_id: The unique identifier for the stock.
            ticker: The ticker symbol for the stock.
            order_book: The order book for the stock.
            trades: The list of trades that triggered this update.
            order_updates: Canonical order state updates produced by the
                matching step.
            event_time: Deterministic UTC event timestamp.
            trades_serialised: True when ``trades`` has already been normalised
                to string fields for Redis/Kafka publishing.
            should_continue: Optional ownership check revalidated before each
                chunk send.
        """
        resolved_time = event_time if event_time is not None else datetime.now(UTC)
        serialised_trades = (
            trades
            if trades_serialised or not trades
            else self._serialise_trades(trades, resolved_time)
        )

        payloads = _build_market_data_payloads(
            stock_id=stock_id,
            ticker=ticker,
            timestamp=resolved_time.isoformat(),
            sequence_number=order_book.delta_buffer.current_sequence,
            order_updates=order_updates if order_updates is not None else [],
            trades=serialised_trades,
        )
        message_key = stock_id.bytes
        for encoded_payload in payloads:
            if not self._is_book_owned(stock_id, order_book, should_continue):
                raise FencedWriteError(
                    f"Partition ownership lost before publishing market data "
                    f"for stock {stock_id}"
                )
            await self.producer.send_and_wait(
                "market-data", encoded_payload, key=message_key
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

    def _is_book_owned(
        self,
        stock_id: UUID,
        order_book: OrderBook,
        should_continue: Callable[[], bool] | None,
    ) -> bool:
        """Return True while the partition and order_book remain owned."""
        return (should_continue is None or should_continue()) and self.order_books.get(
            stock_id
        ) is order_book

    async def sync_state_to_cache(
        self,
        should_continue: Callable[[], bool] | None = None,
    ) -> bool:
        """Sync rebuilt order books, deltas, trades, and depth to Redis.

        Called after each committed-offset Kafka replay (on startup and after
        rebalances) so Redis holds the current snapshot, bounded delta history,
        bounded recent trades, sequence watermark, and latest analytics depth
        snapshot for every recovered stock, even if Redis started empty. When a
        multicast publisher is configured, also seeds recovered per-symbol
        sequence numbers. Uses the assignment-bound ownership epoch so delayed
        writes from a revoked consumer cannot overwrite a newer owner's Redis
        state or advance the fence token.

        Args:
            should_continue: Optional callback checked before and after each
                Redis write to abort immediately on partition revocation.

        Returns:
            True if every owned stock synced without revocation or fencing
            rejection, or False if aborted or fenced out.
        """
        for stock_id, order_book in list(self.order_books.items()):
            if not self._is_book_owned(stock_id, order_book, should_continue):
                return False
            fence_key, fence_token = self._get_fence_args(stock_id)
            current_sequence = order_book.delta_buffer.current_sequence
            recent_trades = list(order_book.recent_trades)
            applied = await order_book_cache.replace_order_book_and_deltas(
                stock_id,
                order_book.get_full_snapshot(),
                order_book.delta_buffer.get_recent_deltas(),
                current_sequence,
                trades=recent_trades,
                fence_key=fence_key,
                fence_token=fence_token,
            )
            if applied is False or not self._is_book_owned(
                stock_id, order_book, should_continue
            ):
                return False
            if current_sequence > 0:
                last_trade = recent_trades[-1] if recent_trades else None
                analytics_applied = await self.analytics.record_state_from_order_book(
                    stock_id=stock_id,
                    last_trade_price=(
                        Decimal(last_trade["price"]) if last_trade is not None else None
                    ),
                    last_trade_quantity=(
                        Decimal(last_trade["quantity"])
                        if last_trade is not None
                        else None
                    ),
                    trades=[],
                    sequence_number=current_sequence,
                    best_bid=order_book.best_bid,
                    best_ask=order_book.best_ask,
                    bid_depth=order_book.total_bid_depth,
                    ask_depth=order_book.total_ask_depth,
                    fence_key=fence_key,
                    fence_token=fence_token,
                )
                if analytics_applied is False or not self._is_book_owned(
                    stock_id, order_book, should_continue
                ):
                    return False
            if self.multicast_publisher is not None and current_sequence > 0:
                self.multicast_publisher.seed_sequence(
                    order_book.ticker, current_sequence
                )
        return True

    async def cancel_order(
        self,
        cancel_message: dict[str, Any],
        *,
        publish: bool = True,
        should_continue: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Cancel an order from the order book.

        Args:
            cancel_message: Dictionary containing order_id and stock_id.
            publish: Whether to publish downstream Redis, Kafka, analytics,
                and multicast side effects. Set to False during startup replay.
            should_continue: Optional ownership check revalidated before and
                after awaited Redis writes before emitting downstream updates.

        Returns:
            Dictionary with cancellation result.
        """
        if publish and should_continue is not None and not should_continue():
            raise FencedWriteError("Partition ownership lost before cancelling order")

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

        if not self._is_book_owned(stock_id, order_book, should_continue):
            raise FencedWriteError(
                f"Partition ownership lost before writing cancel state "
                f"for stock {stock_id}"
            )

        # Update the order book cache atomically with its deltas and sequence
        # watermark so concurrent readers never observe a torn snapshot/seq.
        # Redis Pub/Sub and UDP multicast remain at-least-once on crash replay;
        # clients deduplicate by sequence number.
        deltas = order_book.last_deltas
        snapshot = order_book.get_full_snapshot()
        encoded_deltas = [orjson.dumps(delta.to_dict()) for delta in deltas]
        fence_key, fence_token = self._get_fence_args(stock_id)
        applied = await order_book_cache.store_order_book_and_deltas(
            stock_id,
            snapshot,
            deltas,
            encoded_deltas=encoded_deltas,
            fence_key=fence_key,
            fence_token=fence_token,
        )
        if applied is False or not self._is_book_owned(
            stock_id, order_book, should_continue
        ):
            raise FencedWriteError(
                f"Fenced out writing cancel state for stock {stock_id} "
                f"with stale token {fence_token}"
            )

        analytics_applied = await self._record_analytics_state(
            stock_id=stock_id,
            order_book=order_book,
            serialised_trades=[],
            fence_key=fence_key,
            fence_token=fence_token,
        )
        if analytics_applied is False or not self._is_book_owned(
            stock_id, order_book, should_continue
        ):
            raise FencedWriteError(
                f"Fenced out recording cancel analytics for stock {stock_id} "
                f"with stale token {fence_token}"
            )

        if deltas:
            await order_book_cache.publish_deltas(
                order_book.ticker,
                deltas,
                encoded_deltas=encoded_deltas,
            )
            if not self._is_book_owned(stock_id, order_book, should_continue):
                raise FencedWriteError(
                    f"Partition ownership lost after publishing cancel deltas "
                    f"for stock {stock_id}"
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
            should_continue=should_continue,
        )
        return {"success": True, "reason": "Order cancelled"}

    async def process_order(
        self,
        order_message: dict[str, Any],
        *,
        publish: bool = True,
        should_continue: Callable[[], bool] | None = None,
    ) -> None:
        """Process an incoming order message.

        Args:
            order_message: The deserialised order message from Kafka.
            publish: Whether to publish downstream Redis, Kafka, analytics,
                and multicast side effects. Set to False during startup replay.
            should_continue: Optional ownership check revalidated before and
                after awaited Redis writes before emitting downstream updates.
        """
        if publish and should_continue is not None and not should_continue():
            raise FencedWriteError("Partition ownership lost before processing order")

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
        # available so startup replay reproduces identical timestamps. Default
        # omitted schema_version to v1 so legacy Kafka history replays as GTC.
        event_time = self._parse_event_time(
            order_message.get("gateway_received_at") or order_message.get("created_at")
        )
        schema_version = order_message.get("schema_version")
        if schema_version is None:
            schema_version = LEGACY_ORDER_EVENT_SCHEMA_VERSION
        order_payload = {
            **order_message,
            "schema_version": schema_version,
            "created_at": event_time,
        }
        trades = order_book.add_order(order_payload)

        if not publish:
            return

        if not self._is_book_owned(stock_id, order_book, should_continue):
            raise FencedWriteError(
                f"Partition ownership lost before writing order state "
                f"for stock {stock_id}"
            )

        # Cache the order book state atomically with its deltas and sequence
        # watermark so concurrent readers never observe a torn snapshot/seq.
        # Redis Pub/Sub and UDP multicast remain at-least-once on crash replay;
        # clients deduplicate by sequence number.
        deltas = order_book.last_deltas
        snapshot = order_book.get_full_snapshot()
        encoded_deltas = [orjson.dumps(delta.to_dict()) for delta in deltas]
        serialised_trades = self._serialise_trades(trades, event_time) if trades else []
        fence_key, fence_token = self._get_fence_args(stock_id)
        applied = await order_book_cache.store_order_book_and_deltas(
            stock_id,
            snapshot,
            deltas,
            encoded_deltas=encoded_deltas,
            trades=serialised_trades or None,
            fence_key=fence_key,
            fence_token=fence_token,
        )
        if applied is False or not self._is_book_owned(
            stock_id, order_book, should_continue
        ):
            raise FencedWriteError(
                f"Fenced out writing order state for stock {stock_id} "
                f"with stale token {fence_token}"
            )

        analytics_applied = await self._record_analytics_state(
            stock_id=stock_id,
            order_book=order_book,
            serialised_trades=serialised_trades,
            fence_key=fence_key,
            fence_token=fence_token,
        )
        if analytics_applied is False or not self._is_book_owned(
            stock_id, order_book, should_continue
        ):
            raise FencedWriteError(
                f"Fenced out recording order analytics for stock {stock_id} "
                f"with stale token {fence_token}"
            )

        if deltas:
            await order_book_cache.publish_deltas(
                ticker,
                deltas,
                encoded_deltas=encoded_deltas,
            )
            if not self._is_book_owned(stock_id, order_book, should_continue):
                raise FencedWriteError(
                    f"Partition ownership lost after publishing order deltas "
                    f"for stock {stock_id}"
                )
            self._publish_deltas_to_multicast(deltas, encoded_deltas)

        # Always publish market data updates, even if no trades occurred.
        await self._publish_market_data(
            stock_id,
            ticker,
            order_book,
            serialised_trades,
            order_updates=order_book.last_order_updates,
            event_time=event_time,
            trades_serialised=True,
            should_continue=should_continue,
        )
