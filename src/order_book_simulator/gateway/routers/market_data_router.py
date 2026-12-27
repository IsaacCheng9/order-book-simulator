from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.database.connection import get_db
from order_book_simulator.database.queries import (
    get_all_stocks,
    get_global_trade_analytics,
    get_recent_trades,
    get_stock_by_ticker,
    get_stock_id_ticker_mapping,
    get_trade_analytics_by_stock,
    get_trades_by_stock,
)
from order_book_simulator.gateway.app_state import app_state
from order_book_simulator.market_data.analytics import MarketDataAnalytics

market_data_router = APIRouter()


def get_analytics() -> MarketDataAnalytics:
    """Return the gateway analytics service or raise 503 if unavailable."""
    if app_state.analytics is None:
        raise HTTPException(
            status_code=503,
            detail="Market data analytics service is unavailable",
        )
    return app_state.analytics


@market_data_router.get("/global-trades-analytics")
async def get_global_trade_analytics_endpoint(
    db: Annotated[AsyncSession, Depends(get_db)],
    since_hours: Annotated[int, Query(ge=1, le=87600)] = 24,
) -> dict[str, Any]:
    """
    Returns trade analytics across all stocks.

    Args:
        since_hours: Number of hours to look back for analytics.
        db: The database session.

    Returns:
        A dictionary containing global trade analytics.
    """
    since_time = datetime.now(UTC) - timedelta(hours=since_hours)
    analytics_result = await get_global_trade_analytics(db, since=since_time)

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "period_hours": since_hours,
        "analytics": analytics_result,
    }


@market_data_router.get("/stocks-with-orders")
async def get_active_stocks(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """
    Returns a mapping of stock IDs to tickers for all stocks with active order books.

    Args:
        db: The database session.

    Returns:
        A dictionary containing the stock_id -> ticker mapping and sorted tickers list.
    """
    active_stock_ids = await order_book_cache.get_active_stock_ids()
    if not active_stock_ids:
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            "tickers": [],
            "stock_id_to_ticker": {},
        }

    stock_ids = [UUID(id_) for id_ in active_stock_ids]

    # Get proper stock_id -> ticker mapping from database
    stock_id_to_ticker = await get_stock_id_ticker_mapping(stock_ids, db)
    tickers = list(stock_id_to_ticker.values())

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "tickers": sorted(tickers),
        "stock_id_to_ticker": stock_id_to_ticker,
    }


@market_data_router.get("/stocks")
async def get_all_stocks_endpoint(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """
    Returns all stocks available in the database.

    Args:
        db: The database session.

    Returns:
        A dictionary containing all stocks with their tickers and company names.
    """
    stocks = await get_all_stocks(db)
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "stocks": stocks,
    }


@market_data_router.get("/trades")
async def get_all_recent_trades(
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """
    Returns recent trades across all stocks.

    Args:
        limit: Maximum number of trades to return.
        db: The database session.

    Returns:
        A dictionary containing recent trades data.
    """
    trades = await get_recent_trades(db, limit=limit)

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "trades": trades,
        "count": len(trades),
    }


@market_data_router.get("/trades/{ticker}")
async def get_stock_trades(
    ticker: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """
    Returns recent trades for a specific stock.

    Args:
        ticker: The ticker symbol of the stock.
        limit: Maximum number of trades to return.
        db: The database session.

    Returns:
        A dictionary containing trades data for the stock.
    """
    stock = await app_state.get_or_load_stock(ticker, db, loader=get_stock_by_ticker)
    if not stock:
        raise HTTPException(
            status_code=404, detail=f"Couldn't find stock with ticker {ticker}"
        )

    trades = await get_trades_by_stock(stock.id, db, limit=limit)

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "ticker": ticker,
        "trades": trades,
        "count": len(trades),
    }


@market_data_router.get("/trades/{ticker}/analytics")
async def get_stock_trade_analytics(
    ticker: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    since_hours: Annotated[int, Query(ge=1, le=87600)] = 24,
) -> dict[str, Any]:
    """
    Returns trade analytics for a specific stock.

    Args:
        ticker: The ticker symbol of the stock.
        since_hours: Number of hours to look back for analytics.
        db: The database session.

    Returns:
        A dictionary containing trade analytics.
    """
    stock = await app_state.get_or_load_stock(ticker, db, loader=get_stock_by_ticker)
    if not stock:
        raise HTTPException(
            status_code=404, detail=f"Couldn't find stock with ticker {ticker}"
        )

    since_time = datetime.now(UTC) - timedelta(hours=since_hours)
    try:
        analytics = await get_trade_analytics_by_stock(stock.id, db, since=since_time)
    except ValueError:
        raise HTTPException(
            status_code=404, detail=f"No trades found for stock {ticker}"
        )

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "ticker": ticker,
        "period_hours": since_hours,
        "analytics": analytics,
    }


@market_data_router.get("/{ticker}")
async def get_market_data(
    ticker: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    analytics: Annotated[MarketDataAnalytics, Depends(get_analytics)],
) -> dict[str, Any]:
    """
    Returns current market data for a stock including:
    - Order book depth
    - Bid/ask spread
    - Mid price
    - Last trade

    Args:
        ticker: The ticker symbol of the stock to get market data for.
        db: The database session.
        analytics: The market data analytics service.

    Returns:
        A dictionary containing the market data for the given stock.
    """
    stock = await app_state.get_or_load_stock(ticker, db, loader=get_stock_by_ticker)
    if not stock:
        raise HTTPException(
            status_code=404, detail=f"Couldn't find stock with ticker {ticker}"
        )
    stock_id = stock.id

    depth_stats = await analytics.get_market_depth(stock_id)
    if not depth_stats:
        raise HTTPException(
            status_code=404, detail=f"No market data found for {ticker}"
        )

    vwap = await analytics.get_vwap(stock_id, window=timedelta(minutes=1))

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "ticker": ticker,
        "bid_depth": (
            str(depth_stats["bid_depth"])
            if depth_stats["bid_depth"] is not None
            else None
        ),
        "ask_depth": (
            str(depth_stats["ask_depth"])
            if depth_stats["ask_depth"] is not None
            else None
        ),
        "spread": (
            str(depth_stats["spread"]) if depth_stats["spread"] is not None else None
        ),
        "mid_price": (
            str(depth_stats["mid_price"])
            if depth_stats["mid_price"] is not None
            else None
        ),
        "vwap_1min": str(vwap) if vwap is not None else None,
    }
