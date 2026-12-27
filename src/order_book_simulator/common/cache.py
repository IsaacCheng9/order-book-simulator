import inspect
import logging
import os
from typing import Any
from uuid import UUID

import orjson
from redis.asyncio import Redis
from redis.exceptions import RedisError

from order_book_simulator.common.models import MAX_DELTA_HISTORY, Delta, DeltaType

logger = logging.getLogger(__name__)

MGET_CHUNK_SIZE = 500

# Atomically persist snapshot, unseen deltas, unseen trades, and sequence
# watermark in one Redis round trip, deduplicating by delta_seq watermark and
# optionally enforcing a monotonic Redis fencing token. Returns -1 when fenced
# out, otherwise returns the latest delta sequence watermark.
_STORE_ORDER_BOOK_AND_DELTAS_LUA = """
local book_key = KEYS[1]
local deltas_key = KEYS[2]
local seq_key = KEYS[3]
local trades_key = KEYS[4]
local fence_key = KEYS[5] or ''

local snapshot = ARGV[1]
local max_delta_history = tonumber(ARGV[2])
local max_trade_history = tonumber(ARGV[3])
local num_deltas = tonumber(ARGV[4])
local num_trades = tonumber(ARGV[5])

local fence_idx = 6 + (2 * num_deltas) + (2 * num_trades)
local fence_token = tonumber(ARGV[fence_idx]) or 0
if fence_token > 0 and fence_key ~= '' then
    local current_fence = tonumber(redis.call('GET', fence_key)) or 0
    if current_fence > fence_token then
        return -1
    end
    if current_fence < fence_token then
        redis.call('SET', fence_key, tostring(fence_token))
    end
end

local current_seq = tonumber(redis.call('GET', seq_key)) or 0
local latest_seq = current_seq

local new_deltas = {}
local idx = 6
for _ = 1, num_deltas do
    local d_seq = tonumber(ARGV[idx])
    local d_payload = ARGV[idx + 1]
    idx = idx + 2
    if d_seq > current_seq then
        new_deltas[#new_deltas + 1] = d_payload
        if d_seq > latest_seq then
            latest_seq = d_seq
        end
    end
end

local new_trades = {}
if max_trade_history > 0 then
    for _ = 1, num_trades do
        local t_seq = tonumber(ARGV[idx])
        local t_payload = ARGV[idx + 1]
        idx = idx + 2
        if t_seq > current_seq then
            new_trades[#new_trades + 1] = t_payload
        end
    end
end

redis.call('SET', book_key, snapshot)

local chunk_size = 500
if #new_deltas > 0 then
    for i = 1, #new_deltas, chunk_size do
        local j = math.min(i + chunk_size - 1, #new_deltas)
        redis.call('RPUSH', deltas_key, unpack(new_deltas, i, j))
    end
    redis.call('LTRIM', deltas_key, -max_delta_history, -1)
    redis.call('SET', seq_key, tostring(latest_seq))
end

if max_trade_history <= 0 then
    redis.call('DEL', trades_key)
elseif #new_trades > 0 then
    for i = 1, #new_trades, chunk_size do
        local j = math.min(i + chunk_size - 1, #new_trades)
        redis.call('RPUSH', trades_key, unpack(new_trades, i, j))
    end
    redis.call('LTRIM', trades_key, -max_trade_history, -1)
end

return latest_seq
"""

# Atomically replace snapshot, deltas, optional trades, and sequence watermark
# in one Redis round trip, guarded by an optional monotonic fencing token.
# Returns 1 when applied and 0 when rejected by a newer fencing token.
_REPLACE_ORDER_BOOK_AND_DELTAS_LUA = """
local book_key = KEYS[1]
local deltas_key = KEYS[2]
local seq_key = KEYS[3]
local trades_key = KEYS[4]
local fence_key = KEYS[5] or ''

local snapshot = ARGV[1]
local current_seq = ARGV[2]
local num_deltas = tonumber(ARGV[3])
local replace_trades = tonumber(ARGV[4])
local num_trades = tonumber(ARGV[5])
local fence_token = tonumber(ARGV[6]) or 0

if fence_token > 0 and fence_key ~= '' then
    local current_fence = tonumber(redis.call('GET', fence_key)) or 0
    if current_fence > fence_token then
        return 0
    end
    if current_fence < fence_token then
        redis.call('SET', fence_key, tostring(fence_token))
    end
end

local chunk_size = 500
redis.call('SET', book_key, snapshot)
redis.call('DEL', deltas_key)
if num_deltas > 0 then
    local delta_start = 7
    local delta_end = delta_start + num_deltas - 1
    for i = delta_start, delta_end, chunk_size do
        local j = math.min(i + chunk_size - 1, delta_end)
        redis.call('RPUSH', deltas_key, unpack(ARGV, i, j))
    end
end

if replace_trades == 1 then
    redis.call('DEL', trades_key)
    if num_trades > 0 then
        local trade_start = 7 + num_deltas
        local trade_end = trade_start + num_trades - 1
        for i = trade_start, trade_end, chunk_size do
            local j = math.min(i + chunk_size - 1, trade_end)
            redis.call('RPUSH', trades_key, unpack(ARGV, i, j))
        end
    end
end

redis.call('SET', seq_key, tostring(current_seq))
return 1
"""

# Atomically inspect sequence watermark, list bounds, and bounded tail slice
# without scanning the entire delta list when only the last k deltas are needed.
_GET_DELTAS_TAIL_LUA = """
local deltas_key = KEYS[1]
local seq_key = KEYS[2]
local since_seq = tonumber(ARGV[1])

local function extract_seq(raw)
    if not raw then
        return nil
    end
    if cjson and cjson.decode then
        local ok, decoded = pcall(cjson.decode, raw)
        if ok and type(decoded) == 'table' then
            return tonumber(decoded['sequence_number'])
        end
    end
    local matched = string.match(raw, '"sequence_number"%s*:%s*(-?%d+)')
    return tonumber(matched)
end

local raw_seq = redis.call('GET', seq_key)
local current_seq = tonumber(raw_seq) or 0
local list_len = redis.call('LLEN', deltas_key)

if list_len == 0 then
    return {current_seq, 0, false, false, {}}
end

local raw_oldest = redis.call('LINDEX', deltas_key, 0)
local raw_latest = redis.call('LINDEX', deltas_key, -1)

if since_seq >= current_seq then
    return {current_seq, list_len, raw_oldest, raw_latest, {}}
end

local oldest_seq = extract_seq(raw_oldest)
local latest_seq = extract_seq(raw_latest)
if (oldest_seq and since_seq < oldest_seq - 1)
    or (latest_seq and latest_seq ~= current_seq)
then
    return {current_seq, list_len, raw_oldest, raw_latest, {}}
end

local needed = current_seq - since_seq + 1
if needed > list_len then
    needed = list_len
end
local tail = redis.call('LRANGE', deltas_key, -needed, -1)
return {current_seq, list_len, raw_oldest, raw_latest, tail}
"""


class OrderBookCache:
    """Manages order book data in Redis."""

    def __init__(
        self,
        redis_url: str | None = None,
        max_trade_history: int = 1_000,
    ):
        """
        Creates a new order book cache.

        Uses lazy initialization for the Redis connection to allow importing
        this module without requiring a Redis server to be available.

        Args:
            redis_url: The Redis connection URL. Defaults to the ``REDIS_URL``
                environment variable or ``redis://redis:6379/0``.
            max_trade_history: The maximum number of trades to keep in cache.
                Must be non-negative; ``0`` disables trade history retention.

        Raises:
            ValueError: If ``max_trade_history`` is negative.
        """
        if max_trade_history < 0:
            raise ValueError("max_trade_history must be non-negative")
        self._redis_url = redis_url
        self._redis: Redis | None = None
        self.max_trade_history = max_trade_history

    @property
    def redis(self) -> Redis:
        """Returns the Redis client, connecting lazily on first access."""
        if self._redis is None:
            redis_url = self._redis_url or os.getenv(
                "REDIS_URL", "redis://redis:6379/0"
            )
            self._redis = Redis.from_url(redis_url)
        return self._redis

    @redis.setter
    def redis(self, value: Redis) -> None:
        """Allows setting a mock Redis client for testing."""
        self._redis = value

    async def close(self) -> None:
        """Close the underlying Redis client if one has been created."""
        if self._redis is None:
            return
        redis_client = self._redis
        self._redis = None
        close_method = getattr(redis_client, "aclose", None) or getattr(
            redis_client, "close", None
        )
        if callable(close_method):
            try:
                result = close_method()
                if inspect.isawaitable(result):
                    await result
            except (RedisError, OSError, RuntimeError) as exc:
                logger.warning(f"Error closing order book cache Redis client: {exc}")

    def _get_deltas_key(self, stock_id: UUID) -> str:
        """Gets the Redis key for delta history."""
        return f"deltas:{stock_id}"

    def _get_delta_seq_key(self, stock_id: UUID) -> str:
        """Gets the Redis key for the current delta sequence number."""
        return f"delta_seq:{stock_id}"

    def get_fence_key(self, stock_id: UUID) -> str:
        """Return the Redis fencing token key for a stock."""
        return f"matcher:fence:{stock_id}"

    async def acquire_fence_token(self, fence_key: str) -> int:
        """Atomically increment and return a monotonic Redis fencing token.

        Args:
            fence_key: Redis key storing the monotonic fence counter.

        Returns:
            The newly acquired positive integer fencing token.
        """
        if hasattr(self.redis, "incr"):
            return int(await self.redis.incr(fence_key))  # pyrefly: ignore[not-async]
        raw = await self.redis.get(fence_key)
        next_token = (int(raw) if raw else 0) + 1
        await self.redis.set(fence_key, next_token)
        return next_token

    def _resolve_fence(
        self,
        stock_id: UUID,
        fence_key: str | None,
        fence_token: int | None,
    ) -> tuple[str | None, int | None]:
        """Validate and normalise optional fencing arguments for cache writes.

        Args:
            stock_id: The stock UUID used to derive a default fence key when
                only ``fence_token`` is supplied.
            fence_key: Optional explicit Redis fencing key.
            fence_token: Optional positive monotonic fencing token.

        Returns:
            A ``(fence_key, fence_token)`` pair, or ``(None, None)`` when
            unfenced.

        Raises:
            ValueError: If ``fence_key`` is given without ``fence_token`` or if
                ``fence_token`` is not positive.
        """
        if fence_key is None and fence_token is None:
            return None, None
        if fence_token is None:
            raise ValueError("fence_token is required when fence_key is provided")
        if fence_token <= 0:
            raise ValueError("fence_token must be positive")
        resolved_key = fence_key or self.get_fence_key(stock_id)
        return resolved_key, fence_token

    def _get_order_book_key(self, stock_id: UUID) -> str:
        """
        Gets the Redis key for an order book.

        Args:
            stock_id: The stock ID.

        Returns:
            The Redis key for the order book.
        """
        return f"order_book:{stock_id}"

    async def set_order_book(self, stock_id: UUID, snapshot: dict[str, Any]) -> None:
        """
        Stores an order book snapshot in Redis.

        Args:
            stock_id: The stock ID.
            snapshot: The order book snapshot.
        """
        key = self._get_order_book_key(stock_id)
        await self.redis.set(
            key,
            orjson.dumps(snapshot, default=str),
        )

    async def get_order_book(self, stock_id: UUID) -> dict[str, Any] | None:
        """
        Gets an order book snapshot from Redis.

        Args:
            stock_id: The stock ID.

        Returns:
            The order book snapshot if it exists, None otherwise.
        """
        key = self._get_order_book_key(stock_id)
        raw_data = await self.redis.get(key)
        if not raw_data:
            return None
        data = (
            raw_data.decode()
            if isinstance(raw_data, (bytes, bytearray))
            else str(raw_data)
        )
        return orjson.loads(data)

    async def get_order_book_with_sequence(
        self, stock_id: UUID
    ) -> tuple[dict[str, Any] | None, int]:
        """Fetch an order book snapshot and its delta sequence atomically."""
        book_key = self._get_order_book_key(stock_id)
        seq_key = self._get_delta_seq_key(stock_id)
        if hasattr(self.redis, "mget"):
            raw_book, raw_seq = await self.redis.mget([book_key, seq_key])
        else:
            raw_book = await self.redis.get(book_key)
            raw_seq = await self.redis.get(seq_key)

        snapshot: dict[str, Any] | None = None
        if raw_book:
            data = (
                raw_book.decode()
                if isinstance(raw_book, (bytes, bytearray))
                else str(raw_book)
            )
            snapshot = orjson.loads(data)
        sequence = int(raw_seq) if raw_seq else 0
        return snapshot, sequence

    async def _iter_order_book_keys(self) -> list[str | bytes]:
        """Return all cached order_book:* keys using SCAN when available."""
        if hasattr(self.redis, "scan_iter"):
            return [key async for key in self.redis.scan_iter(match="order_book:*")]
        return await self.redis.keys("order_book:*")

    @staticmethod
    def _extract_stock_id_from_key(key: str | bytes) -> str:
        """Extract the trailing stock ID from an order_book:<stock_id> key."""
        return (
            key.split(":")[-1] if isinstance(key, str) else key.decode().split(":")[-1]
        )

    async def get_active_stock_ids(self) -> list[str]:
        """Return sorted stock IDs that have cached order books without MGET.

        Scans only Redis keys so callers listing active stocks do not fetch or
        JSON-decode every order book snapshot.

        Returns:
            Sorted list of active stock ID strings.
        """
        keys = await self._iter_order_book_keys()
        stock_ids = {self._extract_stock_id_from_key(key) for key in keys}
        return sorted(stock_ids)

    async def get_all_order_books(self) -> dict[str, dict[str, Any]]:
        """
        Gets all order book snapshots from Redis using batched MGET.

        Returns:
            A dictionary of order book snapshots keyed by stock ID.
        """
        keys = await self._iter_order_book_keys()
        if not keys:
            return {}

        key_by_stock_id: dict[str, str | bytes] = {
            self._extract_stock_id_from_key(key): key for key in keys
        }
        sorted_items = sorted(key_by_stock_id.items())
        result: dict[str, dict[str, Any]] = {}

        if hasattr(self.redis, "mget"):
            for start in range(0, len(sorted_items), MGET_CHUNK_SIZE):
                chunk = sorted_items[start : start + MGET_CHUNK_SIZE]
                raw_values = await self.redis.mget([key for _, key in chunk])
                for (stock_id, _), raw_data in zip(chunk, raw_values, strict=True):
                    if raw_data:
                        data = (
                            raw_data
                            if isinstance(raw_data, (bytes, bytearray, str))
                            else str(raw_data)
                        )
                        result[stock_id] = orjson.loads(data)
        else:
            for stock_id, key in sorted_items:
                raw_data = await self.redis.get(key)
                if raw_data:
                    data = (
                        raw_data
                        if isinstance(raw_data, (bytes, bytearray, str))
                        else str(raw_data)
                    )
                    result[stock_id] = orjson.loads(data)
        return result

    def _get_trades_key(self, stock_id: UUID) -> str:
        """Gets the Redis key for trade history."""
        return f"trades:{stock_id}"

    async def get_trades(self, stock_id: UUID, limit: int = 100) -> list[dict]:
        """
        Gets the latest trades for a stock.

        Args:
            stock_id: The stock ID.
            limit: The maximum number of trades to return.

        Returns:
            The trade history for the stock.
        """
        key = self._get_trades_key(stock_id)
        # redis-py types async commands as sync-or-async return unions.
        raw_data = await self.redis.lrange(key, -limit, -1)  # pyrefly: ignore[not-async]
        return [orjson.loads(data) for data in reversed(raw_data)]

    async def append_trades(
        self,
        stock_id: UUID,
        trades: list[dict[str, Any]],
        *,
        sequence_number: int | None = None,
    ) -> None:
        """Append new trades to the stock's trade history without full scans.

        When ``sequence_number`` is provided, skips the batch in O(1) if the
        stock's cached ``delta_seq`` watermark is already at or beyond that
        sequence. Otherwise checks only the bounded tail window (``LINDEX -1``
        for a single trade or ``LRANGE -k -1`` for ``k`` trades) rather than
        scanning the entire list with ``LRANGE 0 -1``.

        Args:
            stock_id: The stock ID.
            trades: The list of trades to append.
            sequence_number: Optional monotonic sequence watermark for O(1)
                idempotency checks.
        """
        if not trades:
            return

        if self.max_trade_history == 0:
            await self.redis.delete(self._get_trades_key(stock_id))
            return

        if sequence_number is not None:
            current_seq = await self.get_current_delta_sequence_number(stock_id)
            if current_seq >= sequence_number:
                return

        key = self._get_trades_key(stock_id)
        existing_ids: set[str] = set()
        if len(trades) == 1 and hasattr(self.redis, "lindex"):
            tail_item = await self.redis.lindex(key, -1)  # pyrefly: ignore[not-async]
            tail_raw = [tail_item] if tail_item is not None else []
        else:
            tail_raw = await self.redis.lrange(  # pyrefly: ignore[not-async]
                key, -len(trades), -1
            )
        for raw_trade in tail_raw:
            parsed = orjson.loads(raw_trade)
            trade_id = parsed.get("id")
            if trade_id is not None:
                existing_ids.add(str(trade_id))

        new_trades: list[dict[str, Any]] = []
        for trade in trades:
            trade_id = trade.get("id")
            if trade_id is not None:
                trade_id_str = str(trade_id)
                if trade_id_str in existing_ids:
                    continue
                existing_ids.add(trade_id_str)
            new_trades.append(trade)

        if not new_trades:
            return

        serialised_trades = [orjson.dumps(trade, default=str) for trade in new_trades]
        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.rpush(key, *serialised_trades)
                pipe.ltrim(key, -self.max_trade_history, -1)
                await pipe.execute()
        else:
            await self.redis.rpush(key, *serialised_trades)  # pyrefly: ignore[not-async]
            # Enforce the maximum trade history.
            await self.redis.ltrim(key, -self.max_trade_history, -1)  # pyrefly: ignore[not-async]

    async def store_deltas(self, stock_id: UUID, deltas: list[Delta]) -> None:
        """Append unseen deltas to Redis and advance the sequence watermark.

        Filters out deltas at or below the current cached sequence number so
        reprocessing an uncommitted Kafka offset is idempotent, and commits the
        list append, trim, and sequence update atomically in a Redis
        transaction.

        Args:
            stock_id: The stock ID.
            deltas: The list of deltas to store.
        """
        if not deltas:
            return

        current_seq = await self.get_current_delta_sequence_number(stock_id)
        new_deltas = [delta for delta in deltas if delta.sequence_number > current_seq]
        if not new_deltas:
            return

        # Convert each unseen Delta to JSON bytes once.
        serialised_deltas: list[bytes] = [
            orjson.dumps(delta.to_dict()) for delta in new_deltas
        ]
        # Store the deltas and sequence watermark atomically in Redis.
        deltas_key = self._get_deltas_key(stock_id)
        last_delta_seq_number = self._get_delta_seq_key(stock_id)
        latest_seq = new_deltas[-1].sequence_number
        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.rpush(deltas_key, *serialised_deltas)
                pipe.ltrim(deltas_key, -MAX_DELTA_HISTORY, -1)
                pipe.set(last_delta_seq_number, latest_seq)
                await pipe.execute()
        else:
            await self.redis.rpush(deltas_key, *serialised_deltas)  # pyrefly: ignore[not-async]
            await self.redis.ltrim(deltas_key, -MAX_DELTA_HISTORY, -1)  # pyrefly: ignore[not-async]
            await self.redis.set(last_delta_seq_number, latest_seq)

    @staticmethod
    def _pair_trades_with_sequences(
        deltas: list[Delta],
        trades: list[dict[str, Any]],
    ) -> list[tuple[int, dict[str, Any]]]:
        """Associate each trade with its matching TRADE delta sequence number."""
        trade_seq_by_id: dict[str, int] = {
            str(delta.trade_id): delta.sequence_number
            for delta in deltas
            if delta.delta_type == DeltaType.TRADE and delta.trade_id is not None
        }
        fallback_seq = deltas[-1].sequence_number if deltas else 0
        paired: list[tuple[int, dict[str, Any]]] = []
        for trade in trades:
            trade_id = trade.get("id")
            seq = (
                trade_seq_by_id.get(str(trade_id), fallback_seq)
                if trade_id is not None
                else fallback_seq
            )
            paired.append((seq, trade))
        return paired

    async def store_order_book_and_deltas(
        self,
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Delta],
        *,
        encoded_deltas: list[bytes] | None = None,
        trades: list[dict[str, Any]] | None = None,
        fence_key: str | None = None,
        fence_token: int | None = None,
    ) -> bool:
        """Atomically persist snapshot, unseen deltas, unseen trades, and seq.

        Writing the snapshot, delta list, trade list, and sequence watermark
        atomically prevents concurrent readers of
        ``get_order_book_with_sequence`` from observing a new snapshot paired
        with a stale sequence number and deduplicates trades in O(1) via the
        ``delta_seq`` watermark without scanning ``trades:{stock_id}``.

        Args:
            stock_id: The stock ID.
            snapshot: The order book snapshot to store.
            deltas: Deltas emitted by the matching step.
            encoded_deltas: Optional pre-encoded JSON bytes aligned 1:1 with
                ``deltas``.
            trades: Optional trade records emitted by the matching step.
            fence_key: Optional Redis key storing the active fencing token.
            fence_token: Optional monotonic fencing token required to be at
                least the current value stored at ``fence_key``.

        Returns:
            True if the write was applied, or False if rejected by a newer
            fencing token.
        """
        resolved_fence_key, resolved_fence_token = self._resolve_fence(
            stock_id, fence_key, fence_token
        )
        book_key = self._get_order_book_key(stock_id)
        deltas_key = self._get_deltas_key(stock_id)
        seq_key = self._get_delta_seq_key(stock_id)
        trades_key = self._get_trades_key(stock_id)
        serialised_snapshot = orjson.dumps(snapshot, default=str)

        trade_list = trades if (trades and self.max_trade_history > 0) else []
        paired_trades = (
            self._pair_trades_with_sequences(deltas, trade_list) if trade_list else []
        )

        # Real Redis: execute fence/watermark checks and all writes in one Lua
        # call.
        if isinstance(self.redis, Redis):
            raw_deltas = (
                encoded_deltas
                if encoded_deltas is not None and len(encoded_deltas) == len(deltas)
                else [orjson.dumps(delta.to_dict()) for delta in deltas]
            )
            args: list[Any] = [
                serialised_snapshot,
                MAX_DELTA_HISTORY,
                self.max_trade_history,
                len(deltas),
                len(paired_trades),
            ]
            for delta, raw_delta in zip(deltas, raw_deltas, strict=True):
                args.append(delta.sequence_number)
                args.append(raw_delta)
            for trade_seq, trade in paired_trades:
                args.append(trade_seq)
                args.append(orjson.dumps(trade, default=str))
            keys: list[str] = [book_key, deltas_key, seq_key, trades_key]
            if resolved_fence_key is not None and resolved_fence_token is not None:
                keys.append(resolved_fence_key)
                args.append(resolved_fence_token)
            result = await self.redis.eval(  # pyrefly: ignore[not-async]
                _STORE_ORDER_BOOK_AND_DELTAS_LUA,
                len(keys),
                *keys,
                *args,
            )
            return int(result) != -1

        new_deltas: list[Delta] = []
        serialised_deltas: list[bytes] = []
        serialised_trades: list[bytes] = []
        if deltas or paired_trades:
            current_seq = await self.get_current_delta_sequence_number(stock_id)
            if deltas:
                if encoded_deltas is not None and len(encoded_deltas) == len(deltas):
                    for delta, raw_delta in zip(deltas, encoded_deltas, strict=True):
                        if delta.sequence_number > current_seq:
                            new_deltas.append(delta)
                            serialised_deltas.append(raw_delta)
                else:
                    new_deltas = [
                        delta for delta in deltas if delta.sequence_number > current_seq
                    ]
                    serialised_deltas = [
                        orjson.dumps(delta.to_dict()) for delta in new_deltas
                    ]
            if paired_trades:
                serialised_trades = [
                    orjson.dumps(trade, default=str)
                    for trade_seq, trade in paired_trades
                    if trade_seq > current_seq
                ]

        clear_trades = self.max_trade_history == 0
        if not new_deltas and not serialised_trades and not clear_trades:
            if resolved_fence_key is not None and resolved_fence_token is not None:
                raw_fence = await self.redis.get(resolved_fence_key)
                current_fence = int(raw_fence) if raw_fence else 0
                if current_fence > resolved_fence_token:
                    return False
                if current_fence < resolved_fence_token:
                    await self.redis.set(resolved_fence_key, resolved_fence_token)
            await self.redis.set(book_key, serialised_snapshot)
            return True

        latest_seq = new_deltas[-1].sequence_number if new_deltas else None
        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                if resolved_fence_key is not None and resolved_fence_token is not None:
                    raw_fence = await self.redis.get(resolved_fence_key)
                    current_fence = int(raw_fence) if raw_fence else 0
                    if current_fence > resolved_fence_token:
                        return False
                    if current_fence < resolved_fence_token:
                        pipe.set(resolved_fence_key, resolved_fence_token)
                pipe.set(book_key, serialised_snapshot)
                if serialised_deltas:
                    pipe.rpush(deltas_key, *serialised_deltas)
                    pipe.ltrim(deltas_key, -MAX_DELTA_HISTORY, -1)
                if clear_trades:
                    pipe.delete(trades_key)
                elif serialised_trades:
                    pipe.rpush(trades_key, *serialised_trades)
                    pipe.ltrim(trades_key, -self.max_trade_history, -1)
                if latest_seq is not None:
                    pipe.set(seq_key, latest_seq)
                await pipe.execute()
        else:
            if resolved_fence_key is not None and resolved_fence_token is not None:
                raw_fence = await self.redis.get(resolved_fence_key)
                current_fence = int(raw_fence) if raw_fence else 0
                if current_fence > resolved_fence_token:
                    return False
                if current_fence < resolved_fence_token:
                    await self.redis.set(resolved_fence_key, resolved_fence_token)
            await self.redis.set(book_key, serialised_snapshot)
            if serialised_deltas:
                await self.redis.rpush(deltas_key, *serialised_deltas)  # pyrefly: ignore[not-async]
                await self.redis.ltrim(deltas_key, -MAX_DELTA_HISTORY, -1)  # pyrefly: ignore[not-async]
            if clear_trades:
                await self.redis.delete(trades_key)
            elif serialised_trades:
                await self.redis.rpush(trades_key, *serialised_trades)  # pyrefly: ignore[not-async]
                await self.redis.ltrim(trades_key, -self.max_trade_history, -1)  # pyrefly: ignore[not-async]
            if latest_seq is not None:
                await self.redis.set(seq_key, latest_seq)
        return True

    async def replace_order_book_and_deltas(
        self,
        stock_id: UUID,
        snapshot: dict[str, Any],
        deltas: list[Delta],
        current_sequence: int,
        *,
        trades: list[dict[str, Any]] | None = None,
        fence_key: str | None = None,
        fence_token: int | None = None,
    ) -> bool:
        """Atomically replace snapshot, deltas, optional trades, and seq.

        Args:
            stock_id: The stock ID.
            snapshot: The rebuilt order book snapshot.
            deltas: Recent deltas retained in memory for the stock.
            current_sequence: Current monotonic sequence number for the stock.
            trades: Optional bounded recent trades to restore atomically.
                When ``None``, the existing trade key is left untouched.
            fence_key: Optional Redis key storing the active fencing token.
            fence_token: Optional monotonic fencing token required to be at
                least the current value stored at ``fence_key``.

        Returns:
            True if the replacement was applied, or False if rejected by a
            newer fencing token.
        """
        resolved_fence_key, resolved_fence_token = self._resolve_fence(
            stock_id, fence_key, fence_token
        )
        book_key = self._get_order_book_key(stock_id)
        deltas_key = self._get_deltas_key(stock_id)
        seq_key = self._get_delta_seq_key(stock_id)
        trades_key = self._get_trades_key(stock_id)
        serialised_snapshot = orjson.dumps(snapshot, default=str)
        bounded_deltas = deltas[-MAX_DELTA_HISTORY:] if MAX_DELTA_HISTORY > 0 else []
        serialised_deltas = [orjson.dumps(delta.to_dict()) for delta in bounded_deltas]
        serialised_trades: list[bytes] | None = None
        if trades is not None:
            bounded_trades = (
                trades[-self.max_trade_history :] if self.max_trade_history > 0 else []
            )
            serialised_trades = [
                orjson.dumps(trade, default=str) for trade in bounded_trades
            ]

        if isinstance(self.redis, Redis):
            keys: list[str] = [book_key, deltas_key, seq_key, trades_key]
            token_arg = 0
            if resolved_fence_key is not None and resolved_fence_token is not None:
                keys.append(resolved_fence_key)
                token_arg = resolved_fence_token
            replace_trades_flag = 1 if serialised_trades is not None else 0
            trade_payloads = serialised_trades if serialised_trades is not None else []
            args: list[Any] = [
                serialised_snapshot,
                current_sequence,
                len(serialised_deltas),
                replace_trades_flag,
                len(trade_payloads),
                token_arg,
                *serialised_deltas,
                *trade_payloads,
            ]
            applied = await self.redis.eval(  # pyrefly: ignore[not-async]
                _REPLACE_ORDER_BOOK_AND_DELTAS_LUA,
                len(keys),
                *keys,
                *args,
            )
            return bool(applied)

        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                if resolved_fence_key is not None and resolved_fence_token is not None:
                    raw_fence = await self.redis.get(resolved_fence_key)
                    current_fence = int(raw_fence) if raw_fence else 0
                    if current_fence > resolved_fence_token:
                        return False
                    if current_fence < resolved_fence_token:
                        pipe.set(resolved_fence_key, resolved_fence_token)
                pipe.set(book_key, serialised_snapshot)
                pipe.delete(deltas_key)
                if serialised_deltas:
                    pipe.rpush(deltas_key, *serialised_deltas)
                if serialised_trades is not None:
                    pipe.delete(trades_key)
                    if serialised_trades:
                        pipe.rpush(trades_key, *serialised_trades)
                pipe.set(seq_key, current_sequence)
                await pipe.execute()
        else:
            if resolved_fence_key is not None and resolved_fence_token is not None:
                raw_fence = await self.redis.get(resolved_fence_key)
                current_fence = int(raw_fence) if raw_fence else 0
                if current_fence > resolved_fence_token:
                    return False
                if current_fence < resolved_fence_token:
                    await self.redis.set(resolved_fence_key, resolved_fence_token)
            await self.redis.set(book_key, serialised_snapshot)
            await self.redis.delete(deltas_key)
            if serialised_deltas:
                await self.redis.rpush(deltas_key, *serialised_deltas)  # pyrefly: ignore[not-async]
            if serialised_trades is not None:
                await self.redis.delete(trades_key)
                if serialised_trades:
                    await self.redis.rpush(trades_key, *serialised_trades)  # pyrefly: ignore[not-async]
            await self.redis.set(seq_key, current_sequence)
        return True

    async def replace_deltas(
        self,
        stock_id: UUID,
        deltas: list[Delta],
        current_sequence: int,
    ) -> None:
        """Atomically replace cached deltas and sequence number after replay.

        Args:
            stock_id: The stock ID.
            deltas: Recent deltas retained in memory for the stock.
            current_sequence: Current monotonic sequence number for the stock.
        """
        deltas_key = self._get_deltas_key(stock_id)
        seq_key = self._get_delta_seq_key(stock_id)
        bounded_deltas = deltas[-MAX_DELTA_HISTORY:] if MAX_DELTA_HISTORY > 0 else []
        serialised_deltas = [orjson.dumps(delta.to_dict()) for delta in bounded_deltas]
        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.delete(deltas_key)
                if serialised_deltas:
                    pipe.rpush(deltas_key, *serialised_deltas)
                pipe.set(seq_key, current_sequence)
                await pipe.execute()
        else:
            await self.redis.delete(deltas_key)
            if serialised_deltas:
                await self.redis.rpush(deltas_key, *serialised_deltas)  # pyrefly: ignore[not-async]
            await self.redis.set(seq_key, current_sequence)

    async def publish_deltas(
        self,
        ticker: str,
        deltas: list[Delta],
        *,
        encoded_deltas: list[bytes] | None = None,
    ) -> None:
        """
        Publishes deltas to the WebSocket channel for the given ticker.

        Args:
            ticker: The ticker to publish the deltas to.
            deltas: The list of deltas to publish.
            encoded_deltas: Optional pre-encoded JSON bytes aligned 1:1 with
                ``deltas``.
        """
        channel = f"ws:deltas:{ticker}"
        if encoded_deltas is not None and len(encoded_deltas) == len(deltas):
            payload = b"[" + b",".join(encoded_deltas) + b"]"
        else:
            payload = orjson.dumps([delta.to_dict() for delta in deltas])
        await self.redis.publish(channel, payload)

    async def get_deltas_since(
        self, stock_id: UUID, sequence_number: int
    ) -> list[dict[str, Any]] | None:
        """
        Retrieves deltas newer than the given sequence number from Redis.

        Args:
            stock_id: The stock ID.
            sequence_number: The last sequence number the client has seen.

        Returns:
            A list of delta dicts if recoverable, an empty list if up to date,
            or None if the requested sequence has been evicted and the client
            needs a full snapshot.
        """
        deltas_key = self._get_deltas_key(stock_id)
        all_deltas: list[bytes] = await self.redis.lrange(  # pyrefly: ignore[not-async]
            deltas_key, 0, -1
        )
        if not all_deltas:
            return []

        deserialised_deltas: list[dict[str, Any]] = [
            orjson.loads(delta) for delta in all_deltas
        ]
        if sequence_number >= deserialised_deltas[-1]["sequence_number"]:
            return []
        elif sequence_number < deserialised_deltas[0]["sequence_number"] - 1:
            return None
        return [
            delta
            for delta in deserialised_deltas
            if delta["sequence_number"] > sequence_number
        ]

    async def _get_deltas_since_with_sequence_full(
        self, deltas_key: str, seq_key: str, sequence_number: int
    ) -> tuple[list[dict[str, Any]] | None, int]:
        """Fallback atomic full-list read when tail slicing cannot prove bounds."""
        if hasattr(self.redis, "pipeline"):
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.lrange(deltas_key, 0, -1)
                pipe.get(seq_key)
                all_deltas, raw_seq = await pipe.execute()
        else:
            all_deltas = await self.redis.lrange(  # pyrefly: ignore[not-async]
                deltas_key, 0, -1
            )
            raw_seq = await self.redis.get(seq_key)

        current_seq = int(raw_seq) if raw_seq else 0
        if not all_deltas:
            if sequence_number == current_seq:
                return [], current_seq
            return None, current_seq

        deserialised_deltas: list[dict[str, Any]] = [
            orjson.loads(delta) for delta in all_deltas
        ]
        oldest_seq = deserialised_deltas[0]["sequence_number"]
        latest_seq = deserialised_deltas[-1]["sequence_number"]

        if (
            sequence_number > current_seq
            or latest_seq != current_seq
            or sequence_number < oldest_seq - 1
        ):
            return None, current_seq
        if sequence_number == latest_seq:
            return [], current_seq
        return (
            [
                delta
                for delta in deserialised_deltas
                if delta["sequence_number"] > sequence_number
            ],
            current_seq,
        )

    @staticmethod
    def _validate_tail_window(
        *,
        sequence_number: int,
        current_seq: int,
        list_len: int,
        raw_oldest: Any,
        raw_latest: Any,
        raw_tail: list[Any],
    ) -> tuple[bool, list[dict[str, Any]] | None]:
        """Validate a tail-sliced delta response and return (resolved, deltas).

        Returns ``(True, deltas_or_none)`` when the result is definitive, or
        ``(False, None)`` when a fallback full-list read is required to prove
        continuity across gaps or concurrent writes.
        """
        if list_len == 0 or not raw_oldest or not raw_latest:
            if sequence_number == current_seq:
                return True, []
            return True, None

        oldest_seq = orjson.loads(raw_oldest)["sequence_number"]
        latest_seq = orjson.loads(raw_latest)["sequence_number"]

        if (
            sequence_number > current_seq
            or latest_seq != current_seq
            or sequence_number < oldest_seq - 1
        ):
            return True, None
        if sequence_number == latest_seq:
            return True, []

        if not raw_tail:
            return False, None

        tail_deltas: list[dict[str, Any]] = [orjson.loads(item) for item in raw_tail]
        if tail_deltas[-1]["sequence_number"] != current_seq:
            return False, None

        # Tail slice is proven complete when it covers the entire list or
        # reaches a delta at or below sequence_number.
        if (
            len(tail_deltas) < list_len
            and tail_deltas[0]["sequence_number"] > sequence_number
        ):
            return False, None

        return (
            True,
            [
                delta
                for delta in tail_deltas
                if delta["sequence_number"] > sequence_number
            ],
        )

    async def get_deltas_since_with_sequence(
        self, stock_id: UUID, sequence_number: int
    ) -> tuple[list[dict[str, Any]] | None, int]:
        """Fetch deltas after sequence_number and current sequence atomically.

        Uses ``LINDEX`` and a bounded tail ``LRANGE`` sized from
        ``current_seq - sequence_number`` (in a single Lua script on real Redis,
        or atomic pipelines on test doubles) instead of fetching the entire list
        with ``LRANGE 0 -1``. Falls back safely if list length or sequence gaps
        prevent proving tail coverage, preserving exact snapshot-fallback
        semantics.
        """
        deltas_key = self._get_deltas_key(stock_id)
        seq_key = self._get_delta_seq_key(stock_id)

        if isinstance(self.redis, Redis):
            (
                raw_current_seq,
                raw_list_len,
                raw_oldest,
                raw_latest,
                raw_tail,
            ) = await self.redis.eval(  # pyrefly: ignore[not-async]
                _GET_DELTAS_TAIL_LUA,
                2,
                deltas_key,
                seq_key,
                sequence_number,
            )
            current_seq = int(raw_current_seq) if raw_current_seq else 0
            list_len = int(raw_list_len) if raw_list_len else 0
            resolved, deltas = self._validate_tail_window(
                sequence_number=sequence_number,
                current_seq=current_seq,
                list_len=list_len,
                raw_oldest=raw_oldest,
                raw_latest=raw_latest,
                raw_tail=list(raw_tail or []),
            )
            if resolved:
                return deltas, current_seq
            return await self._get_deltas_since_with_sequence_full(
                deltas_key, seq_key, sequence_number
            )

        if not (
            hasattr(self.redis, "lindex")
            and hasattr(self.redis, "llen")
            and hasattr(self.redis, "pipeline")
        ):
            return await self._get_deltas_since_with_sequence_full(
                deltas_key, seq_key, sequence_number
            )

        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.get(seq_key)
            pipe.llen(deltas_key)
            pipe.lindex(deltas_key, 0)
            pipe.lindex(deltas_key, -1)
            raw_seq, list_len, raw_oldest, raw_latest = await pipe.execute()

        current_seq = int(raw_seq) if raw_seq else 0
        if not list_len or raw_oldest is None or raw_latest is None:
            if sequence_number == current_seq:
                return [], current_seq
            return None, current_seq

        oldest_seq = orjson.loads(raw_oldest)["sequence_number"]
        latest_seq = orjson.loads(raw_latest)["sequence_number"]
        if (
            sequence_number > current_seq
            or latest_seq != current_seq
            or sequence_number < oldest_seq - 1
        ):
            return None, current_seq
        if sequence_number == latest_seq:
            return [], current_seq

        needed = min(int(list_len), current_seq - sequence_number + 1)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.lrange(deltas_key, -needed, -1)
            pipe.get(seq_key)
            pipe.llen(deltas_key)
            pipe.lindex(deltas_key, 0)
            raw_tail, raw_seq_2, list_len_2, raw_oldest_2 = await pipe.execute()

        current_seq_2 = int(raw_seq_2) if raw_seq_2 else 0
        raw_latest_2 = raw_tail[-1] if raw_tail else None
        resolved, deltas = self._validate_tail_window(
            sequence_number=sequence_number,
            current_seq=current_seq_2,
            list_len=int(list_len_2) if list_len_2 else 0,
            raw_oldest=raw_oldest_2,
            raw_latest=raw_latest_2,
            raw_tail=list(raw_tail or []),
        )
        if resolved:
            return deltas, current_seq_2
        return await self._get_deltas_since_with_sequence_full(
            deltas_key, seq_key, sequence_number
        )

    async def get_current_delta_sequence_number(self, stock_id: UUID) -> int:
        """
        Get the latest delta sequence number for a stock.

        Args:
            stock_id: The stock ID.

        Returns:
            The current sequence number, or 0 if no deltas exist.
        """
        raw_data = await self.redis.get(self._get_delta_seq_key(stock_id))
        return int(raw_data) if raw_data else 0


# Global cache instance
order_book_cache = OrderBookCache()
