from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from order_book_simulator.common.events import MAX_NUMERIC_20_8_SCALE
from order_book_simulator.common.models import OrderRequest, OrderType
from order_book_simulator.database.db_models import Stock
from order_book_simulator.database.queries import get_stock_by_ticker
from order_book_simulator.gateway.app_state import CachedStock, app_state

SUPPORTED_ORDER_TYPES = frozenset({OrderType.LIMIT, OrderType.MARKET})
# Keep price * max_order_size (1,000,000) and total_amount below the
# NUMERIC(20, 8) 10^12 upper bound in PostgreSQL.
MAX_ORDER_PRICE = Decimal(100_000)
MAX_ORDER_NOTIONAL = Decimal(10**12)


def _effective_price_precision(price_precision: int) -> int:
    """Clamp configured price precision to PostgreSQL NUMERIC(20, 8) scale."""
    return max(0, min(price_precision, MAX_NUMERIC_20_8_SCALE))


def _has_valid_price_precision(price: Decimal, price_precision: int) -> bool:
    """Return whether a price is on the stock's configured tick size."""
    tick_size = Decimal(1).scaleb(-_effective_price_precision(price_precision))
    try:
        return price == price.quantize(tick_size)
    except InvalidOperation:
        return False


def canonicalize_quantity(quantity: Decimal) -> Decimal:
    """Return a validated whole-share quantity with zero fractional scale.

    Args:
        quantity: A validated finite integral share quantity.

    Returns:
        The canonical integral Decimal without excess trailing zeros or
        scientific-notation exponents.
    """
    return quantity.quantize(Decimal(1))


def canonicalize_price(price: Decimal | None, price_precision: int) -> Decimal | None:
    """Return a validated limit price quantised to the stock's tick scale.

    Args:
        price: A validated limit price, or None for market orders.
        price_precision: Number of fractional decimal places for the stock.

    Returns:
        The canonical Decimal quantised to the stock's precision (capped at
        NUMERIC(20, 8) scale), or None when ``price`` is None.
    """
    if price is None:
        return None
    tick_size = Decimal(1).scaleb(-_effective_price_precision(price_precision))
    return price.quantize(tick_size)


async def validate_order(
    order_request: OrderRequest, db: AsyncSession
) -> Stock | CachedStock:
    """
    Validates an equity order request against business rules and current market
    conditions.

    Args:
        order_request: The order request to validate.
        db: Database session.

    Raises:
        HTTPException if validation fails.

    Returns:
        The validated Stock or CachedStock object.
    """
    # Look up stock by ticker (using in-memory cache on hit).
    stock = await app_state.get_or_load_stock(
        order_request.ticker, db, loader=get_stock_by_ticker
    )
    if not stock:
        raise HTTPException(
            status_code=404, detail=f"Stock ticker {order_request.ticker} not found"
        )

    if order_request.type not in SUPPORTED_ORDER_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"{order_request.type.value} orders are not supported",
        )

    # Validate order size. US equity share quantities must be positive whole
    # numbers in this simulator.
    if not order_request.quantity.is_finite() or order_request.quantity <= Decimal(0):
        raise HTTPException(
            status_code=400,
            detail="Order quantity must be positive",
        )

    if order_request.quantity != order_request.quantity.to_integral_value():
        raise HTTPException(
            status_code=400,
            detail="Order quantity must be a whole number of shares",
        )

    if (
        order_request.quantity < stock.min_order_size
        or order_request.quantity > stock.max_order_size
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Order quantity must be between {stock.min_order_size} and "
                f"{stock.max_order_size} shares"
            ),
        )

    if order_request.type == OrderType.MARKET:
        if order_request.price is not None:
            raise HTTPException(
                status_code=400,
                detail="Market orders must not specify a price",
            )
        return stock

    # Validate price for limit orders.
    if order_request.price is None:
        raise HTTPException(status_code=400, detail="Limit orders must specify a price")

    if not order_request.price.is_finite() or order_request.price <= Decimal(0):
        raise HTTPException(
            status_code=400,
            detail="Limit order price must be positive",
        )

    if order_request.price > MAX_ORDER_PRICE:
        raise HTTPException(
            status_code=400,
            detail=f"Limit order price must not exceed {MAX_ORDER_PRICE}",
        )

    if order_request.price * order_request.quantity >= MAX_ORDER_NOTIONAL:
        raise HTTPException(
            status_code=400,
            detail=f"Order notional value must be less than {MAX_ORDER_NOTIONAL}",
        )

    effective_precision = _effective_price_precision(stock.price_precision)
    if not _has_valid_price_precision(order_request.price, effective_precision):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Limit order price must use at most {effective_precision} "
                "decimal places"
            ),
        )

    return stock
