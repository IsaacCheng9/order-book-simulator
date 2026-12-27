import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from order_book_simulator.database.db_models import Stock as DbStock
from order_book_simulator.database.queries import get_stock_by_ticker
from order_book_simulator.gateway.producer import OrderProducer
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching.matching_engine import MatchingEngine
from order_book_simulator.matching.order_consumer import OrderConsumer


@dataclass(frozen=True, slots=True)
class CachedStock:
    """Detached, immutable stock metadata cached in gateway memory."""

    id: UUID
    ticker: str
    company_name: str
    min_order_size: Decimal
    max_order_size: Decimal
    price_precision: int


class AppState:
    def __init__(self) -> None:
        self.producer: OrderProducer | None = None
        self.consumer: OrderConsumer | None = None
        self.matching_engine: MatchingEngine | None = None
        self.analytics_redis: Redis | None = None
        self.analytics: MarketDataAnalytics | None = None
        self.redis_subscriber_task: asyncio.Task[Any] | None = None
        self.redis_pubsub_healthy: bool = False
        self.redis_pubsub_error: str | None = None
        self.stock_cache: dict[str, Any] = {}

    def get_cached_stock(self, ticker: str) -> Any | None:
        """Return cached stock metadata for ``ticker``, if present."""
        return self.stock_cache.get(ticker.upper())

    def cache_stock(self, stock: Any) -> Any:
        """Store detached stock metadata keyed by uppercase ticker."""
        entry: Any = (
            CachedStock(
                id=stock.id,
                ticker=stock.ticker,
                company_name=stock.company_name,
                min_order_size=stock.min_order_size,
                max_order_size=stock.max_order_size,
                price_precision=stock.price_precision,
            )
            if isinstance(stock, DbStock)
            else stock
        )
        self.stock_cache[str(entry.ticker).upper()] = entry
        return entry

    def invalidate_stock_cache(self, ticker: str | None = None) -> None:
        """Invalidate one cached ticker or clear the entire stock lookup cache."""
        if ticker is None:
            self.stock_cache.clear()
        else:
            self.stock_cache.pop(ticker.upper(), None)

    async def get_or_load_stock(
        self,
        ticker: str,
        db: AsyncSession,
        loader: Callable[[str, AsyncSession], Awaitable[Any]] = get_stock_by_ticker,
    ) -> Any | None:
        """Return cached stock metadata or populate lazily from PostgreSQL.

        Args:
            ticker: Stock ticker symbol (case-insensitive).
            db: Database session used only on a cache miss.
            loader: Async lookup callable taking ``(ticker, db)``.

        Returns:
            Cached or loaded stock metadata, or None if no stock exists.
        """
        cached = self.get_cached_stock(ticker)
        if cached is not None:
            return cached
        stock = await loader(ticker, db)
        if stock is None:
            return None
        return self.cache_stock(stock)


app_state = AppState()
