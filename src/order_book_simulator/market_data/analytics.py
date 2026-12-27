from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import polars as pl
from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from order_book_simulator.common.models import OrderBookState, PriceLevel

DEFAULT_TRADE_STREAM_RETENTION = timedelta(hours=1)
MAX_LEGACY_MIGRATION_BATCH_SIZE = 200

# Atomically enforce an optional monotonic fencing token, skip duplicate or
# regressing sequence numbers, and append trade/depth stream entries in one
# Redis round trip. Returns 0 when fenced out and 1 otherwise.
_RECORD_STATE_ANALYTICS_LUA = """
local stream_key = KEYS[1]
local trade_stream_key = KEYS[2]
local fence_key = KEYS[3] or ''

local fence_token = tonumber(ARGV[1]) or 0
local has_seq = tonumber(ARGV[2]) or 0
local seq_num = tonumber(ARGV[3]) or 0
local window_size = tonumber(ARGV[4])
local has_trade = tonumber(ARGV[5]) or 0
local min_trade_id = ARGV[6]
local num_depth_pairs = tonumber(ARGV[7]) or 0
local num_trade_pairs = tonumber(ARGV[8]) or 0

if fence_token > 0 and fence_key ~= '' then
    local current_fence = tonumber(redis.call('GET', fence_key)) or 0
    if current_fence > fence_token then
        return 0
    end
    if fence_token > current_fence then
        redis.call('SET', fence_key, tostring(fence_token))
    end
end

local function get_latest_seq(key)
    local latest = redis.call('XREVRANGE', key, '+', '-', 'COUNT', 1)
    if not latest or #latest == 0 then
        return nil
    end
    local fields = latest[1][2]
    if not fields then
        return nil
    end
    for i = 1, #fields, 2 do
        if fields[i] == 'sequence_number' and fields[i + 1] ~= '' then
            return tonumber(fields[i + 1])
        end
    end
    return nil
end

if has_seq == 1 then
    local latest_depth_seq = get_latest_seq(stream_key)
    if latest_depth_seq ~= nil and latest_depth_seq >= seq_num then
        return 1
    end
end

local depth_start = 9
local depth_end = depth_start + (2 * num_depth_pairs) - 1

if has_trade == 1 and num_trade_pairs > 0 then
    local should_record_trade = true
    if has_seq == 1 then
        local latest_trade_seq = get_latest_seq(trade_stream_key)
        if latest_trade_seq ~= nil and latest_trade_seq >= seq_num then
            should_record_trade = false
        end
    end
    if should_record_trade then
        local trade_start = depth_end + 1
        local trade_end = trade_start + (2 * num_trade_pairs) - 1
        redis.call(
            'XADD',
            trade_stream_key,
            'MINID',
            '~',
            min_trade_id,
            '*',
            unpack(ARGV, trade_start, trade_end)
        )
    end
end

if num_depth_pairs > 0 then
    redis.call(
        'XADD',
        stream_key,
        'MAXLEN',
        '~',
        window_size,
        '*',
        unpack(ARGV, depth_start, depth_end)
    )
end

return 1
"""

# Atomically enforce an optional monotonic fencing token, build the existing
# legacy_source_id set in a single XRANGE, and append a batch of migrated
# legacy trades using either their original stream IDs or fallback '*' IDs
# with event_time_ms. Returns 0 when fenced out and 1 otherwise.
_MIGRATE_LEGACY_TRADES_BATCH_LUA = """
local trade_stream_key = KEYS[1]
local fence_key = KEYS[2] or ''

local fence_token = tonumber(ARGV[1]) or 0
local min_trade_id = ARGV[2]
local num_entries = tonumber(ARGV[3]) or 0

if fence_key ~= '' and fence_token > 0 then
    local cur = tonumber(redis.call('GET', fence_key) or '0')
    if cur > fence_token then
        return 0
    end
    if fence_token > cur then
        redis.call('SET', fence_key, tostring(fence_token))
    end
end

if num_entries <= 0 then
    return 1
end

local seen_legacy_ids = {}
local existing = redis.call('XRANGE', trade_stream_key, min_trade_id, '+')
for _, entry in ipairs(existing) do
    local fields = entry[2]
    if fields then
        for i = 1, #fields, 2 do
            if fields[i] == 'legacy_source_id' and fields[i + 1] ~= '' then
                seen_legacy_ids[fields[i + 1]] = true
                break
            end
        end
    end
end

local function parse_stream_id(raw_id)
    local ms_str, seq_str = string.match(raw_id, '^(%d+)-(%d+)$')
    if ms_str ~= nil then
        return tonumber(ms_str), tonumber(seq_str)
    end
    return tonumber(raw_id) or 0, 0
end

local latest = redis.call('XREVRANGE', trade_stream_key, '+', '-', 'COUNT', 1)
local latest_ms = nil
local latest_seq_part = nil
local latest_trade_seq = nil
if latest and #latest > 0 then
    latest_ms, latest_seq_part = parse_stream_id(latest[1][1])
    local latest_fields = latest[1][2]
    if latest_fields then
        for i = 1, #latest_fields, 2 do
            if latest_fields[i] == 'sequence_number' and latest_fields[i + 1] ~= '' then
                latest_trade_seq = tonumber(latest_fields[i + 1])
                break
            end
        end
    end
end

local cursor = 4
for _ = 1, num_entries do
    local legacy_id = ARGV[cursor]
    local legacy_ms_raw = ARGV[cursor + 1]
    local legacy_ms = tonumber(legacy_ms_raw)
    local legacy_seq_part = tonumber(ARGV[cursor + 2]) or 0
    local has_legacy_seq = tonumber(ARGV[cursor + 3]) or 0
    local legacy_seq = tonumber(ARGV[cursor + 4]) or 0
    local num_base_pairs = tonumber(ARGV[cursor + 5]) or 0
    local base_start = cursor + 6
    local base_end = base_start + (2 * num_base_pairs) - 1
    cursor = base_end + 1

    if not seen_legacy_ids[legacy_id] then
        local can_use_legacy_id = true
        if latest_ms ~= nil then
            if (
                latest_ms > legacy_ms
                or (latest_ms == legacy_ms and latest_seq_part >= legacy_seq_part)
            ) then
                can_use_legacy_id = false
            end
        end

        local effective_seq = nil
        if has_legacy_seq == 1 then
            effective_seq = legacy_seq
        end
        if (
            latest_trade_seq ~= nil
            and (effective_seq == nil or effective_seq < latest_trade_seq)
        ) then
            effective_seq = latest_trade_seq
        end

        local xadd_args = {}
        for i = base_start, base_end do
            xadd_args[#xadd_args + 1] = ARGV[i]
        end

        if not can_use_legacy_id then
            xadd_args[#xadd_args + 1] = 'event_time_ms'
            xadd_args[#xadd_args + 1] = legacy_ms_raw
        end
        if effective_seq ~= nil then
            xadd_args[#xadd_args + 1] = 'sequence_number'
            xadd_args[#xadd_args + 1] = string.format('%.0f', effective_seq)
        end

        if can_use_legacy_id then
            redis.call(
                'XADD',
                trade_stream_key,
                'MINID',
                '~',
                min_trade_id,
                legacy_id,
                unpack(xadd_args)
            )
            latest_ms = legacy_ms
            latest_seq_part = legacy_seq_part
        else
            local appended_id = redis.call(
                'XADD',
                trade_stream_key,
                'MINID',
                '~',
                min_trade_id,
                '*',
                unpack(xadd_args)
            )
            latest_ms, latest_seq_part = parse_stream_id(appended_id)
        end

        latest_trade_seq = effective_seq
        seen_legacy_ids[legacy_id] = true
    end
end

return 1
"""


class MarketDataAnalytics:
    """
    Provides real-time market data analytics using Redis Streams and Polars.

    This class handles the storage and analysis of market data using Redis
    Streams for persistence and real-time access, with Polars for efficient
    analytics processing.

    Attributes:
        redis: Redis client instance for stream operations.
        _window_size: Approximate maximum number of entries retained in each
            depth stream (``market_data:{stock_id}``).
        _trade_retention: Minimum age window retained in each trade stream
            (``market_data_trades:{stock_id}``) for VWAP queries.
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
        self._migrated_legacy_stocks: set[UUID] = set()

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

    @staticmethod
    def _resolve_fence(
        stock_id: UUID,
        fence_key: str | None,
        fence_token: int | None,
    ) -> tuple[str | None, int | None]:
        """Validate and normalise optional fencing arguments for analytics.

        Args:
            stock_id: Unique identifier of the stock used to derive a default
                fence key when only ``fence_token`` is supplied.
            fence_key: Optional explicit Redis fencing key.
            fence_token: Optional positive monotonic fencing token.

        Returns:
            A ``(fence_key, fence_token)`` pair, or ``(None, None)`` when
            unfenced.

        Raises:
            ValueError: If ``fence_key`` is given without ``fence_token`` or if
                ``fence_token`` is not a positive integer.
        """
        if fence_key is None and fence_token is None:
            return None, None
        if fence_token is None:
            raise ValueError("fence_token is required when fence_key is provided")
        if isinstance(fence_token, bool) or fence_token <= 0:
            raise ValueError("fence_token must be positive")
        resolved_key = fence_key or f"matcher:fence:{stock_id}"
        return resolved_key, fence_token

    async def _get_current_fence(self, fence_key: str) -> int:
        """Read the current numeric fencing token stored at fence_key."""
        raw_fence = await self.redis.get(fence_key)
        return int(raw_fence) if raw_fence else 0

    async def record_state_from_order_book(
        self,
        stock_id: UUID,
        bid_levels: Sequence[PriceLevel] | None = None,
        ask_levels: Sequence[PriceLevel] | None = None,
        last_trade_price: Decimal | None = None,
        last_trade_quantity: Decimal | None = None,
        trades: list[dict[str, Any]] | None = None,
        sequence_number: int | None = None,
        *,
        best_bid: Decimal | None = None,
        best_ask: Decimal | None = None,
        bid_depth: Decimal | None = None,
        ask_depth: Decimal | None = None,
        fence_key: str | None = None,
        fence_token: int | None = None,
    ) -> bool:
        """Record order book state to Redis Stream using actual PriceLevels.

        When sequence_number is supplied, skip appending if the latest stream
        entry already recorded that sequence number or a newer one so crash
        replay of an uncommitted Kafka offset does not duplicate entries or
        regress depth. When fence_key/fence_token are supplied, enforce the
        monotonic fencing token atomically with the stream write.

        Callers that track running depths and top-of-book prices on OrderBook
        can pass ``best_bid``, ``best_ask``, ``bid_depth``, and ``ask_depth``
        directly to avoid O(L) level scans.

        Args:
            stock_id: Unique identifier of the stock.
            bid_levels: Optional sequence of bid price levels.
            ask_levels: Optional sequence of ask price levels.
            last_trade_price: Price of the last trade, if any.
            last_trade_quantity: Quantity of the last trade, if any.
            trades: All fills executed during this book update, if any.
            sequence_number: Optional monotonic delta sequence watermark.
            best_bid: Optional precomputed best bid price.
            best_ask: Optional precomputed best ask price.
            bid_depth: Optional precomputed total bid depth.
            ask_depth: Optional precomputed total ask depth.
            fence_key: Optional Redis key storing the active fencing token.
            fence_token: Optional positive monotonic fencing token required to
                be at least the value stored at ``fence_key``.

        Returns:
            True if the update was applied or already superseded under a valid
            fence, or False if rejected by a newer fencing token.
        """
        resolved_fence_key, resolved_fence_token = self._resolve_fence(
            stock_id, fence_key, fence_token
        )
        stream_key = self._get_stream_key(stock_id)
        trade_stream_key = self._get_trade_stream_key(stock_id)

        if bid_depth is not None:
            resolved_bid_depth = bid_depth
            resolved_best_bid = best_bid
        else:
            bids = bid_levels or ()
            resolved_best_bid = (
                best_bid
                if best_bid is not None
                else (max(bids, key=lambda x: x.price).price if bids else None)
            )
            resolved_bid_depth = sum((level.quantity for level in bids), Decimal(0))

        if ask_depth is not None:
            resolved_ask_depth = ask_depth
            resolved_best_ask = best_ask
        else:
            asks = ask_levels or ()
            resolved_best_ask = (
                best_ask
                if best_ask is not None
                else (min(asks, key=lambda x: x.price).price if asks else None)
            )
            resolved_ask_depth = sum((level.quantity for level in asks), Decimal(0))

        trade_notional = Decimal(0)
        trade_volume = Decimal(0)
        if trades is not None:
            for trade in trades:
                raw_price = trade["price"]
                raw_qty = trade["quantity"]
                trade_price = (
                    raw_price
                    if isinstance(raw_price, Decimal)
                    else Decimal(str(raw_price))
                )
                trade_qty = (
                    raw_qty if isinstance(raw_qty, Decimal) else Decimal(str(raw_qty))
                )
                trade_notional += trade_price * trade_qty
                trade_volume += trade_qty
            if trades:
                if last_trade_price is None:
                    raw_last_price = trades[-1]["price"]
                    last_trade_price = (
                        raw_last_price
                        if isinstance(raw_last_price, Decimal)
                        else Decimal(str(raw_last_price))
                    )
                if last_trade_quantity is None:
                    raw_last_qty = trades[-1]["quantity"]
                    last_trade_quantity = (
                        raw_last_qty
                        if isinstance(raw_last_qty, Decimal)
                        else Decimal(str(raw_last_qty))
                    )
        elif last_trade_price is not None and last_trade_quantity is not None:
            trade_notional = last_trade_price * last_trade_quantity
            trade_volume = last_trade_quantity

        now = datetime.now(UTC)
        if stock_id not in self._migrated_legacy_stocks:
            migrated = await self._migrate_legacy_trades(
                stock_id,
                now,
                fence_key=resolved_fence_key,
                fence_token=resolved_fence_token,
            )
            if not migrated:
                return False

        market_data: dict[str, Any] = {
            "timestamp": now.isoformat(),
            "mid_price": str((resolved_best_bid + resolved_best_ask) / 2)
            if resolved_best_bid is not None and resolved_best_ask is not None
            else "",
            "spread": str(resolved_best_ask - resolved_best_bid)
            if resolved_best_bid is not None and resolved_best_ask is not None
            else "",
            "bid_depth": str(resolved_bid_depth),
            "ask_depth": str(resolved_ask_depth),
            "last_trade_price": str(last_trade_price)
            if last_trade_price is not None
            else "",
            "last_trade_quantity": str(last_trade_quantity)
            if last_trade_quantity is not None
            else "",
            "trade_notional": str(trade_notional) if trade_volume > 0 else "",
            "trade_volume": str(trade_volume) if trade_volume > 0 else "",
        }
        if trade_volume > 0:
            # Mark depth entries whose trades live in market_data_trades even
            # on crash replay so get_vwap() never double-counts or resurrects
            # expired trades from the depth stream.
            market_data["trade_stream_mirrored"] = "1"
        if sequence_number is not None:
            market_data["sequence_number"] = str(sequence_number)

        trade_data: dict[str, Any] | None = None
        min_trade_id = ""
        if trade_volume > 0:
            trade_data = {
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
            min_trade_ms = max(0, int((now - self._trade_retention).timestamp() * 1000))
            min_trade_id = f"{min_trade_ms}-0"

        # Real Redis: enforce fencing, sequence monotonicity, and stream XADDs
        # atomically in a single server-side Lua script.
        if isinstance(self.redis, Redis):
            keys: list[str] = [stream_key, trade_stream_key]
            token_arg = 0
            if resolved_fence_key is not None and resolved_fence_token is not None:
                keys.append(resolved_fence_key)
                token_arg = resolved_fence_token
            args: list[Any] = [
                token_arg,
                1 if sequence_number is not None else 0,
                sequence_number if sequence_number is not None else 0,
                self._window_size,
                1 if trade_data is not None else 0,
                min_trade_id,
                len(market_data),
                len(trade_data) if trade_data is not None else 0,
            ]
            for field, value in market_data.items():
                args.append(field)
                args.append(value)
            if trade_data is not None:
                for field, value in trade_data.items():
                    args.append(field)
                    args.append(value)
            applied = await self.redis.eval(  # pyrefly: ignore[not-async]
                _RECORD_STATE_ANALYTICS_LUA,
                len(keys),
                *keys,
                *args,
            )
            return bool(applied)

        # Non-Redis test double path: enforce fence and sequence guards right
        # before each stream append so suspended coroutines cannot regress
        # state after a successor advances the fence or sequence watermark.
        latest_depth_seq = (
            await self._get_latest_sequence_number(stream_key)
            if sequence_number is not None
            else None
        )
        if resolved_fence_key is not None and resolved_fence_token is not None:
            current_fence = await self._get_current_fence(resolved_fence_key)
            if current_fence > resolved_fence_token:
                return False
            if resolved_fence_token > current_fence:
                await self.redis.set(resolved_fence_key, resolved_fence_token)

        if (
            sequence_number is not None
            and latest_depth_seq is not None
            and latest_depth_seq >= sequence_number
        ):
            return True

        # Write trades to a dedicated age-trimmed stream so high-frequency
        # non-trade depth updates never evict trades needed by VWAP windows.
        if trade_data is not None:
            should_record_trade = True
            if sequence_number is not None:
                latest_trade_seq = await self._get_latest_sequence_number(
                    trade_stream_key
                )
                if latest_trade_seq is not None and latest_trade_seq >= sequence_number:
                    should_record_trade = False
            if should_record_trade:
                if resolved_fence_key is not None and resolved_fence_token is not None:
                    current_fence = await self._get_current_fence(resolved_fence_key)
                    if current_fence > resolved_fence_token:
                        return False
                await self.redis.xadd(
                    trade_stream_key,
                    cast(dict[FieldT, EncodableT], trade_data),
                    minid=min_trade_id,
                    approximate=True,
                )
            if sequence_number is not None:
                latest_depth_seq = await self._get_latest_sequence_number(stream_key)
            if resolved_fence_key is not None and resolved_fence_token is not None:
                current_fence = await self._get_current_fence(resolved_fence_key)
                if current_fence > resolved_fence_token:
                    return False
            if (
                sequence_number is not None
                and latest_depth_seq is not None
                and latest_depth_seq >= sequence_number
            ):
                return True

        await self.redis.xadd(
            stream_key,
            cast(dict[FieldT, EncodableT], market_data),
            maxlen=self._window_size,
            approximate=True,
        )
        return True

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
        depth_entries = await self.redis.xrange(
            self._get_stream_key(stock_id), min=start_id, max="+"
        )

        # Combine dedicated trade-stream entries with unmirrored legacy entries
        # from market_data:{stock_id} (e.g. record_state() or pre-upgrade
        # writers), skipping depth entries already mirrored or migrated to the
        # trade stream.
        seen_legacy_source_ids: set[str] = set()
        entries: list[tuple[Any, dict[Any, Any]]] = []
        for entry_id, fields in trade_entries:
            has_legacy_src, legacy_src_id = self._read_stream_field(
                fields, "legacy_source_id"
            )
            if has_legacy_src and legacy_src_id != "":
                if legacy_src_id in seen_legacy_source_ids:
                    continue
                seen_legacy_source_ids.add(legacy_src_id)

            has_event_time, event_time_raw = self._read_stream_field(
                fields, "event_time_ms"
            )
            if (
                has_event_time
                and event_time_raw != ""
                and int(event_time_raw) < start_time
            ):
                continue
            entries.append((entry_id, fields))

        for entry_id, fields in depth_entries:
            if self._read_stream_field(fields, "trade_stream_mirrored") == (
                True,
                "1",
            ):
                continue
            if self._decode_stream_id(entry_id) in seen_legacy_source_ids:
                continue
            entries.append((entry_id, fields))

        if not entries:
            return None

        total_notional = Decimal(0)
        total_volume = Decimal(0)
        for _, fields in entries:
            totals = self._extract_trade_totals(fields)
            if totals is not None:
                total_notional += totals[0]
                total_volume += totals[1]

        if total_volume <= Decimal(0):
            return None

        return total_notional / total_volume

    async def _migrate_legacy_trades_batch(
        self,
        *,
        trade_stream_key: str,
        min_trade_id: str,
        entries: Sequence[tuple[str, tuple[int, int], dict[str, str], int | None]],
        fence_key: str | None,
        fence_token: int | None,
    ) -> bool:
        """Atomically fence, deduplicate, and append a batch of legacy trades.

        Uses ``_MIGRATE_LEGACY_TRADES_BATCH_LUA`` on real Redis instances so
        fencing, single-scan ``legacy_source_id`` deduplication, monotonic ID
        tracking, and ``XADD`` calls run atomically on the server. On
        non-Redis test doubles, performs the same single-scan batched check
        while re-checking the fence before the batch and before each append.

        Args:
            trade_stream_key: Target trade stream Redis key.
            min_trade_id: Retention lower bound stream ID.
            entries: Ordered batch of ``(legacy_id, parsed_id, base_fields,
                legacy_seq)`` tuples to migrate.
            fence_key: Optional Redis key storing the active fencing token.
            fence_token: Optional positive monotonic fencing token.

        Returns:
            True if all entries in the batch were migrated or already present
            under a valid fence, or False if rejected by a newer fencing token.
        """
        if not entries:
            return True

        if isinstance(self.redis, Redis):
            keys: list[str] = [trade_stream_key]
            token_arg = 0
            if fence_key is not None and fence_token is not None:
                keys.append(fence_key)
                token_arg = fence_token
            args: list[Any] = [token_arg, min_trade_id, len(entries)]
            for legacy_id, parsed_id, base_fields, legacy_seq in entries:
                args.extend(
                    (
                        legacy_id,
                        str(parsed_id[0]),
                        str(parsed_id[1]),
                        1 if legacy_seq is not None else 0,
                        legacy_seq if legacy_seq is not None else 0,
                        len(base_fields),
                    )
                )
                for field, value in base_fields.items():
                    args.append(field)
                    args.append(value)
            applied = await self.redis.eval(  # pyrefly: ignore[not-async]
                _MIGRATE_LEGACY_TRADES_BATCH_LUA,
                len(keys),
                *keys,
                *args,
            )
            return bool(applied)

        # Non-Redis test double path: scan existing entries and latest ID once
        # per batch, then re-check fence before writing and before each XADD.
        if fence_key is not None and fence_token is not None:
            current_fence = await self._get_current_fence(fence_key)
            if current_fence > fence_token:
                return False

        existing_trade_entries = await self.redis.xrange(
            trade_stream_key, min=min_trade_id, max="+"
        )
        seen_legacy_ids: set[str] = set()
        for _, existing_fields in existing_trade_entries:
            has_src, src_id = self._read_stream_field(
                existing_fields, "legacy_source_id"
            )
            if has_src and src_id != "":
                seen_legacy_ids.add(src_id)

        latest_trade = (
            [existing_trade_entries[-1]]
            if existing_trade_entries
            else await self.redis.xrevrange(trade_stream_key, max="+", min="-", count=1)
        )

        if fence_key is not None and fence_token is not None:
            current_fence = await self._get_current_fence(fence_key)
            if current_fence > fence_token:
                return False
            if fence_token > current_fence:
                await self.redis.set(fence_key, fence_token)

        latest_trade_parsed: tuple[int, int] | None = None
        latest_trade_seq: int | None = None
        if latest_trade:
            latest_trade_parsed = self._parse_stream_id(latest_trade[0][0])
            has_latest_seq, raw_latest_seq = self._read_stream_field(
                latest_trade[0][1], "sequence_number"
            )
            if has_latest_seq and raw_latest_seq != "":
                latest_trade_seq = int(raw_latest_seq)

        for legacy_id, parsed_id, base_fields, legacy_seq in entries:
            if legacy_id in seen_legacy_ids:
                continue

            if fence_key is not None and fence_token is not None:
                current_fence = await self._get_current_fence(fence_key)
                if current_fence > fence_token:
                    return False

            trade_data: dict[str, Any] = dict(base_fields)
            effective_seq = legacy_seq
            if latest_trade_seq is not None and (
                effective_seq is None or effective_seq < latest_trade_seq
            ):
                effective_seq = latest_trade_seq
            if effective_seq is not None:
                trade_data["sequence_number"] = str(effective_seq)

            if latest_trade_parsed is None or latest_trade_parsed < parsed_id:
                await self.redis.xadd(
                    trade_stream_key,
                    cast(dict[FieldT, EncodableT], trade_data),
                    id=legacy_id,
                    minid=min_trade_id,
                    approximate=True,
                )
                latest_trade_parsed = parsed_id
            else:
                # Preserve the original timestamp when market_data_trades
                # already holds a newer entry ID and cannot accept legacy_id.
                trade_data["event_time_ms"] = str(parsed_id[0])
                appended_id = await self.redis.xadd(
                    trade_stream_key,
                    cast(dict[FieldT, EncodableT], trade_data),
                    id="*",
                    minid=min_trade_id,
                    approximate=True,
                )
                if appended_id is not None:
                    latest_trade_parsed = self._parse_stream_id(appended_id)
                else:
                    latest_after = await self.redis.xrevrange(
                        trade_stream_key, max="+", min="-", count=1
                    )
                    if latest_after:
                        latest_trade_parsed = self._parse_stream_id(latest_after[0][0])

            latest_trade_seq = effective_seq
            seen_legacy_ids.add(legacy_id)

        return True

    async def _migrate_legacy_trades(
        self,
        stock_id: UUID,
        now: datetime,
        *,
        fence_key: str | None = None,
        fence_token: int | None = None,
    ) -> bool:
        """Copy unmirrored in-retention legacy trades into the trade stream.

        Runs once per stock per analytics instance before new depth writes trim
        market_data:{stock_id}, preserving original timestamps idempotently.

        Args:
            stock_id: Unique identifier of the stock.
            now: Current UTC timestamp used to bound trade retention.
            fence_key: Optional Redis key storing the active fencing token.
            fence_token: Optional positive monotonic fencing token.

        Returns:
            True if migration completed or was unnecessary, or False if fenced
            out before writing migrated entries.
        """
        if stock_id in self._migrated_legacy_stocks:
            return True

        if fence_key is not None and fence_token is not None:
            current_fence = await self._get_current_fence(fence_key)
            if current_fence > fence_token:
                return False

        stream_key = self._get_stream_key(stock_id)
        min_trade_ms = max(0, int((now - self._trade_retention).timestamp() * 1000))
        min_trade_id = f"{min_trade_ms}-0"
        depth_entries = await self.redis.xrange(stream_key, min=min_trade_id, max="+")

        legacy_trades: list[
            tuple[str, tuple[int, int], dict[Any, Any], Decimal, Decimal]
        ] = []
        for raw_id, fields in depth_entries:
            if self._read_stream_field(fields, "trade_stream_mirrored") == (
                True,
                "1",
            ):
                continue
            totals = self._extract_trade_totals(fields)
            if totals is None:
                continue
            legacy_id = self._decode_stream_id(raw_id)
            parsed_id = self._parse_stream_id(legacy_id)
            if parsed_id[0] < min_trade_ms:
                continue
            legacy_trades.append((legacy_id, parsed_id, fields, totals[0], totals[1]))

        if not legacy_trades:
            self._migrated_legacy_stocks.add(stock_id)
            return True

        legacy_trades.sort(key=lambda item: item[1])
        trade_stream_key = self._get_trade_stream_key(stock_id)

        prepared_entries: list[
            tuple[str, tuple[int, int], dict[str, str], int | None]
        ] = []
        for legacy_id, parsed_id, fields, trade_notional, trade_volume in legacy_trades:
            _, ts_raw = self._read_stream_field(fields, "timestamp")
            _, last_price_raw = self._read_stream_field(fields, "last_trade_price")
            _, last_qty_raw = self._read_stream_field(fields, "last_trade_quantity")
            has_seq, seq_raw = self._read_stream_field(fields, "sequence_number")
            legacy_seq = int(seq_raw) if has_seq and seq_raw != "" else None

            base_fields: dict[str, str] = {
                "timestamp": ts_raw
                if ts_raw != ""
                else datetime.fromtimestamp(parsed_id[0] / 1000, tz=UTC).isoformat(),
                "trade_notional": str(trade_notional),
                "trade_volume": str(trade_volume),
                "last_trade_price": last_price_raw,
                "last_trade_quantity": last_qty_raw,
                "legacy_source_id": legacy_id,
            }
            prepared_entries.append((legacy_id, parsed_id, base_fields, legacy_seq))

        batch_size = max(1, MAX_LEGACY_MIGRATION_BATCH_SIZE)
        for start in range(0, len(prepared_entries), batch_size):
            batch = prepared_entries[start : start + batch_size]
            migrated = await self._migrate_legacy_trades_batch(
                trade_stream_key=trade_stream_key,
                min_trade_id=min_trade_id,
                entries=batch,
                fence_key=fence_key,
                fence_token=fence_token,
            )
            if not migrated:
                return False

        self._migrated_legacy_stocks.add(stock_id)
        return True

    @staticmethod
    def _decode_stream_id(entry_id: Any) -> str:
        """Decode a string or bytes Redis stream ID safely."""
        if isinstance(entry_id, (bytes, bytearray)):
            return entry_id.decode("utf-8")
        return str(entry_id)

    @classmethod
    def _parse_stream_id(cls, entry_id: Any) -> tuple[int, int]:
        """Parse a '<ms>-<seq>' Redis stream ID into an integer tuple."""
        decoded = cls._decode_stream_id(entry_id)
        ms_part, _, seq_part = decoded.partition("-")
        return int(ms_part), int(seq_part or "0")

    @classmethod
    def _extract_trade_totals(
        cls, fields: dict[Any, Any]
    ) -> tuple[Decimal, Decimal] | None:
        """Extract positive (notional, volume) trade totals from stream fields."""
        has_notional, notional_raw = cls._read_stream_field(fields, "trade_notional")
        has_volume, volume_raw = cls._read_stream_field(fields, "trade_volume")
        if has_notional and has_volume:
            if notional_raw != "" and volume_raw != "":
                notional = Decimal(notional_raw)
                volume = Decimal(volume_raw)
                if volume > Decimal(0):
                    return notional, volume
            return None

        _, price_raw = cls._read_stream_field(fields, "last_trade_price")
        _, qty_raw = cls._read_stream_field(fields, "last_trade_quantity")
        if price_raw != "" and qty_raw != "":
            price = Decimal(price_raw)
            quantity = Decimal(qty_raw)
            if quantity > Decimal(0):
                return price * quantity, quantity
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
