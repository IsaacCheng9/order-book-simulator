from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.models import (
    OrderRecord,
    OrderRequest,
    OrderResponse,
    OrderStatus,
)
from order_book_simulator.database.connection import get_db
from order_book_simulator.database.queries import (
    get_order_by_id,
    get_orders,
    get_stock_by_ticker,
)
from order_book_simulator.gateway.app_state import app_state
from order_book_simulator.gateway.validation import (
    canonicalize_price,
    canonicalize_quantity,
    validate_order,
)

order_book_router = APIRouter()


@order_book_router.get("/orders")
async def list_orders(
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    user_id: str | None = None,
    ticker: str | None = None,
    status: OrderStatus | None = None,
) -> dict[str, Any]:
    """List persisted orders newest-first with optional filters.

    Args:
        db: Database session.
        limit: Maximum number of orders to return (1..1000).
        user_id: Optional user UUID string filter.
        ticker: Optional stock ticker symbol filter (case-insensitive).
        status: Optional OrderStatus filter.

    Returns:
        A dictionary containing timestamp, orders, and count.
    """
    parsed_user_id: UUID | None = None
    if user_id is not None:
        try:
            parsed_user_id = UUID(user_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="user_id must be a valid UUID",
            ) from exc

    stock_id: UUID | None = None
    if ticker is not None:
        stock = await app_state.get_or_load_stock(
            ticker, db, loader=get_stock_by_ticker
        )
        if not stock:
            raise HTTPException(
                status_code=404,
                detail=f"Stock ticker {ticker} not found",
            )
        stock_id = stock.id

    orders = await get_orders(
        db,
        limit=limit,
        user_id=parsed_user_id,
        stock_id=stock_id,
        status=status,
    )
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "orders": orders,
        "count": len(orders),
    }


@order_book_router.get("/orders/{order_id}")
async def get_order(
    order_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Fetch persisted details for a single order.

    Args:
        order_id: The order UUID to look up.
        db: Database session.

    Returns:
        The persisted order details dictionary.
    """
    order = await get_order_by_id(order_id, db)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    return order


@order_book_router.delete("/orders/{order_id}")
async def cancel_order(
    order_id: UUID,
    ticker: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    stock_id: UUID | None = None,
) -> dict[str, str]:
    """
    Cancels an existing order.

    Args:
        order_id: The ID of the order to cancel.
        ticker: The ticker symbol of the stock to cancel the order for.
        db: Database session.
        stock_id: Optional stock ID validated against the resolved stock.

    Returns:
        Confirmation of the cancelled order.
    """
    if app_state.producer is None:
        raise HTTPException(
            status_code=503, detail="Order processing service is unavailable"
        )
    try:
        stock = await app_state.get_or_load_stock(
            ticker, db, loader=get_stock_by_ticker
        )
    finally:
        # Release any DB connection back to the pool before Kafka network I/O.
        await db.close()
    if not stock:
        raise HTTPException(status_code=404, detail=f"Stock ticker {ticker} not found")
    if stock_id is not None and stock_id != stock.id:
        raise HTTPException(
            status_code=400,
            detail=f"stock_id does not match ticker {stock.ticker}",
        )
    await app_state.producer.cancel_order(order_id, stock.id, stock.ticker)
    return {
        "status": "accepted",
        "order_id": str(order_id),
        "reason": "Order cancellation request submitted",
        "timestamp": datetime.now(UTC).isoformat(),
    }


@order_book_router.post("", response_model=OrderResponse)
async def create_order(
    order_request: OrderRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> OrderResponse:
    """
    Creates a new order for a stock.

    Args:
        order_request: The order request to create.

    Returns:
        Confirmation of the created order including any filled quantity.
    """
    start_time = datetime.now(UTC)
    if app_state.producer is None:
        raise HTTPException(
            status_code=503, detail="Order processing service is unavailable"
        )

    try:
        stock = await validate_order(order_request, db)
    finally:
        # Release the PostgreSQL session before Kafka network I/O.
        await db.close()

    canonical_price = canonicalize_price(order_request.price, stock.price_precision)
    canonical_quantity = canonicalize_quantity(order_request.quantity)

    order_record: OrderRecord = {
        "id": uuid4(),
        "stock_id": stock.id,
        "ticker": stock.ticker,
        "user_id": order_request.user_id,
        "type": order_request.type,
        "side": order_request.side,
        "price": canonical_price,
        "quantity": canonical_quantity,
        "time_in_force": order_request.time_in_force,
        "client_order_id": order_request.client_order_id,
        "status": OrderStatus.PENDING,
        "filled_quantity": Decimal(0),
        "total_fee": Decimal(0),
        "gateway_received_at": start_time.isoformat(),
    }

    await app_state.producer.send_order(order_record)
    return OrderResponse(
        id=order_record["id"],
        user_id=order_record["user_id"],
        ticker=order_record["ticker"],
        type=order_record["type"],
        side=order_record["side"],
        status=order_record["status"],
        price=order_record["price"],
        quantity=order_record["quantity"],
        filled_quantity=order_record["filled_quantity"],
        total_fee=order_record["total_fee"],
        time_in_force=order_record["time_in_force"],
        client_order_id=order_record["client_order_id"],
        created_at=start_time,
        updated_at=start_time,
    )


@order_book_router.get("/collection")
async def get_order_books() -> dict[str, Any]:
    """
    Returns all order books in the system.

    Returns:
        A dictionary of order books keyed by stock ID.
    """
    order_books = await order_book_cache.get_all_order_books()
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "order_books": {
            stock_id: {
                "bids": book["bids"],
                "asks": book["asks"],
            }
            for stock_id, book in order_books.items()
        },
    }


@order_book_router.get("/{ticker}/deltas")
async def get_deltas(
    ticker: str,
    sequence_number: Annotated[int, Query(ge=0)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """
    Gets the deltas for the specified stock.

    Args:
        ticker: The ticker of the stock to get the deltas for.
        sequence_number: The last sequence number the client has seen.
        db: The database session.

    Returns:
        A dictionary containing the deltas and the current delta sequence
        number if deltas are available, or the snapshot and the current delta
        sequence number as a fallback.
    """
    stock = await app_state.get_or_load_stock(ticker, db, loader=get_stock_by_ticker)
    if not stock:
        raise HTTPException(
            status_code=404,
            detail=f"No stock found with ticker {ticker}",
        )

    (
        deltas,
        cur_delta_seq_number,
    ) = await order_book_cache.get_deltas_since_with_sequence(stock.id, sequence_number)

    # If deltas are available, return them, otherwise use an atomic snapshot
    # plus sequence cursor as a fallback.
    if deltas is not None:
        return {
            "deltas": deltas,
            "current_delta_sequence_number": cur_delta_seq_number,
        }
    snapshot, snapshot_seq = await order_book_cache.get_order_book_with_sequence(
        stock.id
    )
    return {
        "snapshot": snapshot,
        "current_delta_sequence_number": snapshot_seq,
    }


@order_book_router.get("/{ticker}")
async def get_order_book(
    ticker: str, db: Annotated[AsyncSession, Depends(get_db)]
) -> dict[str, Any]:
    """
    Returns the order book for the specified stock.

    Args:
        ticker: The ticker of the stock to get the order book for.
        db: The database session.

    Returns:
        The order book for the specified stock.
    """
    stock = await app_state.get_or_load_stock(ticker, db, loader=get_stock_by_ticker)
    if not stock:
        raise HTTPException(
            status_code=404,
            detail=f"No stock found with ticker {ticker}",
        )

    (
        snapshot,
        cur_delta_seq_number,
    ) = await order_book_cache.get_order_book_with_sequence(stock.id)

    if not snapshot:
        raise HTTPException(
            status_code=404,
            detail=f"No order book found for {ticker}",
        )

    trades = await order_book_cache.get_trades(stock.id)

    return {
        "ticker": ticker,
        "timestamp": datetime.now(UTC).isoformat(),
        "book": snapshot,
        "trades": trades,
        "current_delta_sequence_number": cur_delta_seq_number,
    }
