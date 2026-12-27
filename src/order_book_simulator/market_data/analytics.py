from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import polars as pl
from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from order_book_simulator.common.models import OrderBookState, PriceLevel

DEFAULT_TRADE_STREAM_RETENTION = timedelta(hours=1)


class MarketDataAnalytics:
    """
    Provides real-time market data analytics using Redis Streams and Polars.

    This class handles the storage and analysis of market data using Redis
    Streams for persistence and real-time access, with Polars for efficient
    analytics processing.

    Attributes:
        redis: Redis client instance for stream operations
        _window_size: Number of entries to maintain in each stream
    """

    def __init__(
        self,
        redis_client: Redis,
        *,
        trade_retention: timedelta = DEFAULT_TRADE_STREAM_RETENTION,
    ) -> None:
        """
        Creates a new analytics instance.

        Args:
            redis_client: Redis client for storing analytics data.
            trade_retention: Minimum age window retained in the trade stream
                for VWAP queries.
        """
        self.redis = redis_client
        self._window_size = 1000  # Keep last 1000 depth entries.
        self._trade_retention = trade_retention

    def _get_stream_key(self, stock_id: UUID) -> str:
        """
        Gets the Redis stream key for a stock.

        Args:
            stock_id: Unique identifier of the stock

        Returns:
            Redis key string for the stock's market data stream
        """
        return f"market_data:{stock_id}"

    def _get_trade_stream_key(self, stock_id: UUID) -> str:
        """Return the dedicated Redis stream key for a stock's trades.

        Args:
            stock_id: Unique identifier of the stock.

        Returns:
            Redis key string for the stock's trade stream.
        """
        return f"market_data_trades:{stock_id}"

    async def _get_latest_sequence_number(self, stream_key: str) -> int | None:
        """Return the latest recorded sequence number in a stream, if any."""
        latest = await self.redis.xrevrange(stream_key, max="+", min="-", count=1)
        if not latest:
            return None
        has_seq, raw_seq = self._read_stream_field(latest[0][1], "sequence_number")
        if not has_seq or raw_seq == "":
            return None
        return int(raw_seq)

    async def record_state(self, state: OrderBookState) -> None:
        """
        Records an order book state to Redis Stream for real-time analysis.

        This method calculates market metrics like mid price and spread, then
        stores them in a Redis Stream for later analysis.

        Args:
            state: Current state of the order book including bids, asks and
                   trades
        """
        best_bid = max(state.bids, key=lambda x: x.price).price if state.bids else None
        best_ask = min(state.asks, key=lambda x: x.price).price if state.asks else None

        market_data: dict[str, Any] = {
            "timestamp": state.last_update_time.isoformat(),
            "mid_price": str((best_bid + best_ask) / 2)
            if (best_bid and best_ask)
            else "",
            "spread": str(best_ask - best_bid) if (best_bid and best_ask) else "",
            "bid_depth": str(sum(level.quantity for level in state.bids)),
            "ask_depth": str(sum(level.quantity for level in state.asks)),
            "last_trade_price": str(state.last_trade_price)
            if state.last_trade_price
            else "",
            "last_trade_quantity": str(state.last_trade_quantity)
            if state.last_trade_quantity
            else "",
        }

        stream_key = self._get_stream_key(state.stock_id)
        await self.redis.xadd(
            stream_key,
            cast(dict[FieldT, EncodableT], market_data),
            maxlen=self._window_size,
            approximate=True,
        )

    async def record_state_from_order_book(
        self,
        stock_id: UUID,
        bid_levels: list[PriceLevel],
        ask_levels: list[PriceLevel],
        last_trade_price: Decimal | None,
        last_trade_quantity: Decimal | None,
        trades: list[dict[str, Any]] | None = None,
        sequence_number: int | None = None,
    ) -> None:
        """Record order book state to Redis Stream using actual PriceLevels.

        When sequence_number is supplied, skip appending if the latest stream
        entry already recorded that sequence number or a newer one so crash
        replay of an uncommitted Kafka offset does not duplicate entries.

        Args:
            stock_id: Unique identifier of the stock.
            bid_levels: List of bid price levels from the order book.
            ask_levels: List of ask price levels from the order book.
            last_trade_price: Price of the last trade, if any.
            last_trade_quantity: Quantity of the last trade, if any.
            trades: All fills executed during this book update, if any.
            sequence_number: Optional monotonic delta sequence watermark.
        """
        stream_key = self._get_stream_key(stock_id)
        if sequence_number is not None:
            latest_seq = await self._get_latest_sequence_number(stream_key)
            if latest_seq is not None and latest_seq >= sequence_number:
                return

        best_bid = max(bid_levels, key=lambda x: x.price).price if bid_levels else None
        best_ask = min(ask_levels, key=lambda x: x.price).price if ask_levels else None

        trade_notional = Decimal(0)
        trade_volume = Decimal(0)
        if trades is not None:
            for trade in trades:
                trade_price = Decimal(str(trade["price"]))
                trade_qty = Decimal(str(trade["quantity"]))
                trade_notional += trade_price * trade_qty
                trade_volume += trade_qty
            if trades:
                if last_trade_price is None:
                    last_trade_price = Decimal(str(trades[-1]["price"]))
                if last_trade_quantity is None:
                    last_trade_quantity = Decimal(str(trades[-1]["quantity"]))
        elif last_trade_price is not None and last_trade_quantity is not None:
            trade_notional = last_trade_price * last_trade_quantity
            trade_volume = last_trade_quantity

        now = datetime.now(UTC)
        market_data: dict[str, Any] = {
            "timestamp": now.isoformat(),
            "mid_price": str((best_bid + best_ask) / 2)
            if best_bid is not None and best_ask is not None
            else "",
            "spread": str(best_ask - best_bid)
            if best_bid is not None and best_ask is not None
            else "",
            "bid_depth": str(sum(level.quantity for level in bid_levels)),
            "ask_depth": str(sum(level.quantity for level in ask_levels)),
            "last_trade_price": str(last_trade_price)
            if last_trade_price is not None
            else "",
            "last_trade_quantity": str(last_trade_quantity)
            if last_trade_quantity is not None
            else "",
            "trade_notional": str(trade_notional) if trade_volume > 0 else "",
            "trade_volume": str(trade_volume) if trade_volume > 0 else "",
        }
        if sequence_number is not None:
            market_data["sequence_number"] = str(sequence_number)

        # Write trades to a dedicated age-trimmed stream so high-frequency
        # non-trade depth updates never evict trades needed by VWAP windows.
        if trade_volume > 0:
            trade_stream_key = self._get_trade_stream_key(stock_id)
            should_record_trade = True
            if sequence_number is not None:
                latest_trade_seq = await self._get_latest_sequence_number(
                    trade_stream_key
                )
                if latest_trade_seq is not None and latest_trade_seq >= sequence_number:
                    should_record_trade = False
            if should_record_trade:
                trade_data: dict[str, Any] = {
                    "timestamp": now.isoformat(),
                    "trade_notional": str(trade_notional),
                    "trade_volume": str(trade_volume),
                    "last_trade_price": str(last_trade_price)
                    if last_trade_price is not None
                    else "",
                    "last_trade_quantity": str(last_trade_quantity)
                    if last_trade_quantity is not None
                    else "",
                }
                if sequence_number is not None:
                    trade_data["sequence_number"] = str(sequence_number)
                min_trade_ms = max(
                    0, int((now - self._trade_retention).timestamp() * 1000)
                )
                await self.redis.xadd(
                    trade_stream_key,
                    cast(dict[FieldT, EncodableT], trade_data),
                    minid=f"{min_trade_ms}-0",
                    approximate=True,
                )

        await self.redis.xadd(
            stream_key,
            cast(dict[FieldT, EncodableT], market_data),
            maxlen=self._window_size,
            approximate=True,
        )

    async def get_vwap(self, stock_id: UUID, window: timedelta) -> Decimal | None:
        """
        Gets the volume-weighted average price (VWAP) for a stock over a time
        window.

        Args:
            stock_id: Unique identifier of the stock
            window: Time window for the VWAP calculation

        Returns:
            VWAP for the stock over the time window, or None if no trades
            occurred in the window.
        """
        # Calculate start time in milliseconds.
        now = datetime.now(UTC)
        start_time = int((now - window).timestamp() * 1000)

        # Use '+' as the upper bound so entries in the current millisecond
        # with sequence > 0 (or slight clock skew) are included.
        start_id = f"{start_time}-0"
        trade_entries = await self.redis.xrange(
            self._get_trade_stream_key(stock_id), min=start_id, max="+"
        )
        if not trade_entries:
            # Fall back to the combined market-data stream for pre-existing
            # entries or legacy record_state() callers.
            entries = await self.redis.xrange(
                self._get_stream_key(stock_id), min=start_id, max="+"
            )
        else:
            # During a rolling upgrade, include any pre-deploy legacy trades
            # in market_data:{stock_id} strictly older than the earliest
            # dedicated trade-stream entry without duplicating entries already
            # recorded in market_data_trades:{stock_id}.
            earliest_trade_id_str = self._decode_stream_id(trade_entries[0][0])
            earliest_trade_id = self._parse_stream_id(earliest_trade_id_str)
            start_id_tuple = (start_time, 0)
            earliest_trade_seq: int | None = None
            for _, fields in trade_entries:
                has_seq, raw_seq = self._read_stream_field(fields, "sequence_number")
                if has_seq and raw_seq != "":
                    seq = int(raw_seq)
                    if earliest_trade_seq is None or seq < earliest_trade_seq:
                        earliest_trade_seq = seq

            legacy_entries: list[tuple[Any, dict[Any, Any]]] = []
            if earliest_trade_id is not None and earliest_trade_id > start_id_tuple:
                raw_legacy = await self.redis.xrange(
                    self._get_stream_key(stock_id),
                    min=start_id,
                    max=f"({earliest_trade_id_str}",
                )
                for entry_id, fields in raw_legacy:
                    parsed_id = self._parse_stream_id(entry_id)
                    if parsed_id is not None and (
                        parsed_id < start_id_tuple or parsed_id >= earliest_trade_id
                    ):
                        continue
                    if earliest_trade_seq is not None:
                        has_seq, raw_seq = self._read_stream_field(
                            fields, "sequence_number"
                        )
                        if (
                            has_seq
                            and raw_seq != ""
                            and int(raw_seq) >= earliest_trade_seq
                        ):
                            continue
                    legacy_entries.append((entry_id, fields))
            entries = [*legacy_entries, *trade_entries]

        if not entries:
            return None

        total_notional = Decimal(0)
        total_volume = Decimal(0)
        for _, fields in entries:
            has_notional, notional_raw = self._read_stream_field(
                fields, "trade_notional"
            )
            has_volume, volume_raw = self._read_stream_field(fields, "trade_volume")
            if has_notional and has_volume:
                if notional_raw != "" and volume_raw != "":
                    total_notional += Decimal(notional_raw)
                    total_volume += Decimal(volume_raw)
                continue

            _, price_raw = self._read_stream_field(fields, "last_trade_price")
            _, qty_raw = self._read_stream_field(fields, "last_trade_quantity")
            if price_raw != "" and qty_raw != "":
                price = Decimal(price_raw)
                quantity = Decimal(qty_raw)
                total_notional += price * quantity
                total_volume += quantity

        if total_volume <= Decimal(0):
            return None

        return total_notional / total_volume

    @staticmethod
    def _decode_stream_id(entry_id: Any) -> str:
        """Decode a Redis stream entry ID to a string."""
        if isinstance(entry_id, (bytes, bytearray)):
            return entry_id.decode("utf-8")
        return str(entry_id)

    @classmethod
    def _parse_stream_id(cls, entry_id: Any) -> tuple[int, int] | None:
        """Parse a Redis stream ID ('<ms>-<seq>') into an ordered int pair."""
        raw = cls._decode_stream_id(entry_id)
        ms_part, sep, seq_part = raw.partition("-")
        if not sep:
            return None
        try:
            return int(ms_part), int(seq_part)
        except ValueError:
            return None

    @staticmethod
    def _read_stream_field(fields: dict[Any, Any], name: str) -> tuple[bool, str]:
        """Read a string or bytes Redis stream field safely."""
        if name in fields:
            raw = fields[name]
        else:
            encoded = name.encode("utf-8")
            if encoded not in fields:
                return False, ""
            raw = fields[encoded]
        if isinstance(raw, (bytes, bytearray)):
            return True, raw.decode("utf-8")
        return True, str(raw)

    async def get_market_depth(self, stock_id: UUID) -> dict:
        """
        Returns latest market depth statistics from Redis Stream.

        Args:
            stock_id: Unique identifier of the stock

        Returns:
            Dictionary containing the market depth statistics.
        """
        stream_key = self._get_stream_key(stock_id)

        # Get latest entry using proper Redis stream ID format
        latest = await self.redis.xrevrange(stream_key, max="+", min="-", count=1)
        if not latest:
            return {}

        entry = latest[0][1]
        _, bid_depth = self._read_stream_field(entry, "bid_depth")
        _, ask_depth = self._read_stream_field(entry, "ask_depth")
        _, spread = self._read_stream_field(entry, "spread")
        _, mid_price = self._read_stream_field(entry, "mid_price")
        return {
            "bid_depth": Decimal(bid_depth) if bid_depth else Decimal(0),
            "ask_depth": Decimal(ask_depth) if ask_depth else Decimal(0),
            "spread": Decimal(spread) if spread else None,
            "mid_price": Decimal(mid_price) if mid_price else None,
        }

    async def get_analytics_stream(
        self, stock_id: UUID, batch_size: int = 100
    ) -> AsyncGenerator[pl.DataFrame]:
        """
        Creates a real-time analytics stream using Redis Streams.

        Yields batches of market data as Polars DataFrames for real-time
        processing and analysis.

        Args:
            stock_id: Unique identifier of the stock
            batch_size: Number of entries to process in each batch

        Yields:
            Polars DataFrame containing a batch of market data entries
        """
        stream_key = self._get_stream_key(stock_id)
        last_id = "0"  # Start from beginning

        while True:
            # Get next batch of entries
            entries = await self.redis.xread(
                {stream_key: last_id}, count=batch_size, block=1000
            )

            if entries:
                stream_entries = entries[0][1]
                last_id = stream_entries[-1][0]

                # Process batch with Polars
                df = pl.DataFrame(
                    [{**entry[1], "stream_id": entry[0]} for entry in stream_entries]
                )

                yield df
