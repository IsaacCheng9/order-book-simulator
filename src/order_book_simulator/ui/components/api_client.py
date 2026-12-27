import os
from typing import Any

import requests
import streamlit as st

from order_book_simulator.common.models import TimeInForce

# Get gateway URL from environment variable
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:8000")


def check_gateway_connection() -> bool:
    """
    Checks the connection to the gateway service.

    Returns:
        True if the connection is successful, otherwise False.
    """
    try:
        response = requests.get(f"{GATEWAY_URL}/v1/health", timeout=2)
        return response.status_code == 200
    except requests.RequestException as e:
        st.error(f"Error checking gateway connection: {e}")
        return False


def get_order_book_data(ticker: str) -> dict | None:
    """
    Fetches order book data for a specific ticker.

    Args:
        ticker: The stock ticker to fetch data for

    Returns:
        Order book data or None if unavailable
    """
    try:
        response = requests.get(f"{GATEWAY_URL}/v1/order-book/{ticker}", timeout=5)
        if response.status_code == 200:
            return response.json()
        elif response.status_code == 404:
            st.warning(f"No order book data found for {ticker}")
            return None
        else:
            st.error(f"Failed to fetch order book: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching order book: {e}")
        return None


def get_all_order_books() -> dict | None:
    """
    Fetches all order book data from the collections endpoint.

    Returns:
        Dictionary containing all order books or None if unavailable
    """
    try:
        response = requests.get(f"{GATEWAY_URL}/v1/order-book/collection", timeout=5)
        if response.status_code == 200:
            return response.json()
        else:
            st.error(f"Failed to fetch order book collection: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching order book collection: {e}")
        return None


def get_active_stock_tickers() -> dict | None:
    """
    Fetches active stock tickers from the market data endpoint.

    Returns:
        Dictionary containing active stock tickers or None if unavailable
    """
    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/market-data/stocks-with-orders", timeout=5
        )
        if response.status_code == 200:
            return response.json()
        else:
            st.error(f"Failed to fetch stock tickers: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching stock tickers: {e}")
        return None


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_all_stocks_cached(base_url: str) -> dict[str, Any]:
    """Fetch and cache the full stock directory keyed by gateway URL."""
    response = requests.get(f"{base_url}/v1/market-data/stocks", timeout=5)
    response.raise_for_status()
    return response.json()


def get_all_stocks() -> dict[str, Any] | None:
    """
    Fetches all stocks from the database with Streamlit TTL caching.

    Returns:
        Dictionary containing all stocks or None if unavailable.
    """
    try:
        return _fetch_all_stocks_cached(GATEWAY_URL)
    except requests.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "unknown"
        st.error(f"Failed to fetch stocks: {status_code}")
        return None
    except requests.RequestException as e:
        st.error(f"Error fetching stocks: {e}")
        return None


def submit_order(order_data: dict[str, Any]) -> dict[str, Any] | None:
    """
    Submits an order to the order book system.

    Args:
        order_data: Dictionary containing order information.

    Returns:
        Order response dictionary or None if submission failed.
    """
    payload = dict(order_data)
    raw_tif = payload.get("time_in_force")
    if isinstance(raw_tif, TimeInForce):
        payload["time_in_force"] = raw_tif.value
    elif raw_tif is None:
        payload["time_in_force"] = TimeInForce.GTC.value

    try:
        response = requests.post(
            f"{GATEWAY_URL}/v1/order-book", json=payload, timeout=10
        )
        if response.status_code == 200:
            return response.json()
        # Validation error
        elif response.status_code == 422:
            try:
                error_detail = response.json().get("detail", "Validation error")
            except ValueError:
                error_detail = f"Validation error (HTTP {response.status_code})"
            st.error(f"Order validation failed: {error_detail}")
            return None
        # Other non-200 status codes
        else:
            st.error(f"Failed to submit order: {response.status_code}")
            if response.content:
                try:
                    error_msg = response.json().get("detail", "Unknown error")
                    st.error(f"Error details: {error_msg}")
                except ValueError:
                    st.error(f"Error (HTTP {response.status_code})")
            return None
    except requests.RequestException as e:
        st.error(f"Error submitting order: {e}")
        return None


def get_orders(
    limit: int = 100,
    user_id: str | None = None,
    ticker: str | None = None,
    status: str | None = None,
) -> dict[str, Any] | None:
    """Fetch persisted orders from the gateway order blotter endpoint.

    Args:
        limit: Maximum number of orders to return (1..1000).
        user_id: Optional user UUID string filter.
        ticker: Optional stock ticker filter.
        status: Optional order status filter.

    Returns:
        Dictionary containing persisted orders, or None if unavailable.
    """
    params: dict[str, Any] = {"limit": limit}
    if user_id:
        params["user_id"] = user_id
    if ticker:
        params["ticker"] = ticker
    if status:
        params["status"] = status

    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/order-book/orders",
            params=params,
            timeout=5,
        )
        if response.status_code == 200:
            return response.json()
        if response.status_code == 404:
            st.warning("No matching stock or orders found")
            return None
        st.error(f"Failed to fetch orders: {response.status_code}")
        return None
    except requests.RequestException as e:
        st.error(f"Error fetching orders: {e}")
        return None


def get_order(order_id: str) -> dict[str, Any] | None:
    """Fetch persisted details for a single order by UUID.

    Args:
        order_id: The order UUID string.

    Returns:
        Order details dictionary, or None if not found or unavailable.
    """
    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/order-book/orders/{order_id}",
            timeout=5,
        )
        if response.status_code == 200:
            return response.json()
        if response.status_code == 404:
            st.warning(f"Order {order_id} not found")
            return None
        st.error(f"Failed to fetch order {order_id}: {response.status_code}")
        return None
    except requests.RequestException as e:
        st.error(f"Error fetching order {order_id}: {e}")
        return None


def cancel_order(
    order_id: str,
    ticker: str,
    stock_id: str | None = None,
) -> dict[str, Any] | None:
    """Submit a cancellation request for an active order.

    Args:
        order_id: The order UUID string to cancel.
        ticker: The stock ticker symbol for the order.
        stock_id: Optional stock UUID validated against the ticker.

    Returns:
        Cancellation acknowledgement dictionary, or None if submission failed.
    """
    params: dict[str, Any] = {"ticker": ticker}
    if stock_id:
        params["stock_id"] = stock_id

    try:
        response = requests.delete(
            f"{GATEWAY_URL}/v1/order-book/orders/{order_id}",
            params=params,
            timeout=5,
        )
        if response.status_code == 200:
            return response.json()
        st.error(f"Failed to cancel order {order_id}: {response.status_code}")
        return None
    except requests.RequestException as e:
        st.error(f"Error cancelling order {order_id}: {e}")
        return None


def get_all_trades(limit: int = 100) -> dict | None:
    """
    Fetches recent trades across all stocks.

    Args:
        limit: Maximum number of trades to return

    Returns:
        Dictionary containing trade data or None if unavailable
    """
    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/market-data/trades", params={"limit": limit}, timeout=5
        )
        if response.status_code == 200:
            return response.json()
        else:
            st.error(f"Failed to fetch trades: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching trades: {e}")
        return None


def get_trades_for_stock(ticker: str, limit: int = 100) -> dict | None:
    """
    Fetches recent trades for a specific stock.

    Args:
        ticker: Stock ticker symbol
        limit: Maximum number of trades to return

    Returns:
        Dictionary containing trade data or None if unavailable
    """
    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/market-data/trades/{ticker}",
            params={"limit": limit},
            timeout=5,
        )
        if response.status_code == 200:
            return response.json()
        elif response.status_code == 404:
            st.warning(f"No trades found for {ticker}")
            return None
        else:
            st.error(f"Failed to fetch trades for {ticker}: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching trades for {ticker}: {e}")
        return None


def get_trade_analytics(ticker: str, since_hours: int = 24) -> dict | None:
    """
    Fetches trade analytics for a specific stock.

    Args:
        ticker: Stock ticker symbol
        since_hours: Number of hours to look back for analytics

    Returns:
        Dictionary containing trade analytics or None if unavailable
    """
    try:
        response = requests.get(
            f"{GATEWAY_URL}/v1/market-data/trades/{ticker}/analytics",
            params={"since_hours": since_hours},
            timeout=5,
        )
        if response.status_code == 200:
            return response.json()
        elif response.status_code == 404:
            st.warning(f"No analytics found for {ticker}")
            return None
        else:
            st.error(f"Failed to fetch analytics for {ticker}: {response.status_code}")
            return None
    except requests.RequestException as e:
        st.error(f"Error fetching analytics for {ticker}: {e}")
        return None


@st.cache_data(ttl=15, show_spinner=False)
def _fetch_global_trade_analytics_cached(
    base_url: str, since_hours: int
) -> dict[str, Any]:
    """Fetch and cache global trade analytics keyed by gateway URL and window."""
    response = requests.get(
        f"{base_url}/v1/market-data/global-trades-analytics",
        params={"since_hours": since_hours},
        timeout=5,
    )
    response.raise_for_status()
    return response.json()


def get_global_trade_analytics(since_hours: int = 24) -> dict[str, Any] | None:
    """
    Fetches global trade analytics across all stocks with TTL caching.

    Args:
        since_hours: Number of hours to look back for analytics.

    Returns:
        Dictionary containing global trade analytics or None if unavailable.
    """
    try:
        return _fetch_global_trade_analytics_cached(GATEWAY_URL, since_hours)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            st.warning("No global analytics found")
            return None
        status_code = e.response.status_code if e.response is not None else "unknown"
        st.error(f"Failed to fetch global analytics: {status_code}")
        return None
    except requests.RequestException as e:
        st.error(f"Error fetching global analytics: {e}")
        return None
