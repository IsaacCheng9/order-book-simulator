from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DECIMAL, DateTime, Uuid, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from order_book_simulator.common.events import DEFAULT_USER_ID
from order_book_simulator.common.models import OrderStatus, OrderType

# Strict monotonic order for status progression (never regress terminal state
# and never let a duplicate REJECTED overwrite an accepted/executed order).
_ORDER_STATUS_RANK: dict[str, int] = {
    OrderStatus.REJECTED.value: 0,
    OrderStatus.PENDING.value: 1,
    OrderStatus.PARTIALLY_FILLED.value: 2,
    OrderStatus.CANCELLED.value: 3,
    OrderStatus.FILLED.value: 4,
}
_ACCEPTED_STATUSES = frozenset(
    {
        OrderStatus.PENDING.value,
        OrderStatus.PARTIALLY_FILLED.value,
        OrderStatus.CANCELLED.value,
        OrderStatus.FILLED.value,
    }
)

# Portable ANSI SQL (compatible with both PostgreSQL and SQLite/aiosqlite)
# using typed bindparams so SQLAlchemy executemany adapts UUID/Decimal/datetime.
_UPSERT_ORDER_SQL = text("""
    INSERT INTO order_ (
        id, stock_id, side, price, quantity,
        filled_quantity, total_fee, status,
        time_in_force, client_order_id, rejection_reason,
        created_at, updated_at,
        type, user_id
    )
    VALUES (
        :order_id, :stock_id, :side, :price, :quantity,
        :filled_quantity, :total_fee, :status,
        :time_in_force, :client_order_id, :rejection_reason,
        :created_at, :updated_at,
        :type, :user_id
    )
    ON CONFLICT (id) DO UPDATE SET
        stock_id = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.stock_id
            ELSE EXCLUDED.stock_id
        END,
        user_id = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.user_id
            ELSE EXCLUDED.user_id
        END,
        type = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.type
            ELSE EXCLUDED.type
        END,
        side = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.side
            ELSE EXCLUDED.side
        END,
        price = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.price
            ELSE EXCLUDED.price
        END,
        quantity = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.quantity
            ELSE EXCLUDED.quantity
        END,
        time_in_force = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.time_in_force
            ELSE EXCLUDED.time_in_force
        END,
        client_order_id = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.client_order_id
            ELSE EXCLUDED.client_order_id
        END,
        created_at = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.created_at
            ELSE EXCLUDED.created_at
        END,
        filled_quantity = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.filled_quantity
            WHEN order_.status = 'REJECTED'
                AND EXCLUDED.status IN (
                    'PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED'
                )
                THEN EXCLUDED.filled_quantity
            WHEN order_.filled_quantity IS NULL
                OR EXCLUDED.filled_quantity > order_.filled_quantity
                THEN EXCLUDED.filled_quantity
            ELSE order_.filled_quantity
        END,
        total_fee = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.total_fee
            WHEN order_.status = 'REJECTED'
                AND EXCLUDED.status IN (
                    'PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED'
                )
                THEN EXCLUDED.total_fee
            WHEN order_.total_fee IS NULL
                OR EXCLUDED.total_fee > order_.total_fee
                THEN EXCLUDED.total_fee
            ELSE order_.total_fee
        END,
        status = CASE
            WHEN order_.status = 'FILLED' THEN order_.status
            WHEN EXCLUDED.status = 'FILLED' THEN EXCLUDED.status
            WHEN order_.status = 'CANCELLED' THEN order_.status
            WHEN EXCLUDED.status = 'CANCELLED' THEN EXCLUDED.status
            WHEN order_.status = 'PARTIALLY_FILLED' THEN order_.status
            WHEN EXCLUDED.status = 'PARTIALLY_FILLED' THEN EXCLUDED.status
            WHEN order_.status = 'PENDING' THEN order_.status
            WHEN EXCLUDED.status = 'PENDING' THEN EXCLUDED.status
            WHEN order_.status = 'REJECTED' THEN order_.status
            WHEN EXCLUDED.status = 'REJECTED' THEN EXCLUDED.status
            ELSE EXCLUDED.status
        END,
        rejection_reason = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                OR EXCLUDED.status IN (
                    'PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED'
                )
                THEN NULL
            WHEN EXCLUDED.rejection_reason IS NOT NULL
                THEN EXCLUDED.rejection_reason
            ELSE order_.rejection_reason
        END,
        updated_at = CASE
            WHEN order_.status IN ('PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED')
                AND EXCLUDED.status = 'REJECTED'
                THEN order_.updated_at
            WHEN order_.status = 'REJECTED'
                AND EXCLUDED.status IN (
                    'PENDING', 'PARTIALLY_FILLED', 'CANCELLED', 'FILLED'
                )
                THEN EXCLUDED.updated_at
            WHEN order_.updated_at IS NULL
                OR EXCLUDED.updated_at > order_.updated_at
                THEN EXCLUDED.updated_at
            ELSE order_.updated_at
        END
""").bindparams(
    bindparam("order_id", type_=Uuid),
    bindparam("stock_id", type_=Uuid),
    bindparam("user_id", type_=Uuid),
    bindparam("price", type_=DECIMAL(20, 8)),
    bindparam("quantity", type_=DECIMAL(20, 8)),
    bindparam("filled_quantity", type_=DECIMAL(20, 8)),
    bindparam("total_fee", type_=DECIMAL(20, 8)),
    bindparam("created_at", type_=DateTime(timezone=True)),
    bindparam("updated_at", type_=DateTime(timezone=True)),
)

_INSERT_FALLBACK_ORDER_STUB_SQL = text("""
    INSERT INTO order_ (
        id, stock_id, side, price, quantity,
        filled_quantity, total_fee, status, created_at, updated_at,
        type, user_id
    )
    VALUES (
        :order_id, :stock_id, :side, :price, :quantity,
        :filled_quantity, :total_fee, :status, :created_at, :updated_at,
        :type, :user_id
    )
    ON CONFLICT (id) DO NOTHING
""").bindparams(
    bindparam("order_id", type_=Uuid),
    bindparam("stock_id", type_=Uuid),
    bindparam("user_id", type_=Uuid),
    bindparam("price", type_=DECIMAL(20, 8)),
    bindparam("quantity", type_=DECIMAL(20, 8)),
    bindparam("filled_quantity", type_=DECIMAL(20, 8)),
    bindparam("total_fee", type_=DECIMAL(20, 8)),
    bindparam("created_at", type_=DateTime(timezone=True)),
    bindparam("updated_at", type_=DateTime(timezone=True)),
)

_INSERT_TRADE_SQL = text("""
    INSERT INTO trade (
        id, stock_id, price, quantity, buyer_order_id,
        seller_order_id, trade_time, total_amount,
        buyer_fee, seller_fee
    )
    VALUES (
        :id, :stock_id, :price, :quantity, :buyer_id,
        :seller_id, :timestamp, :total_amount,
        :buyer_fee, :seller_fee
    )
    ON CONFLICT (id) DO NOTHING
""").bindparams(
    bindparam("id", type_=Uuid),
    bindparam("stock_id", type_=Uuid),
    bindparam("buyer_id", type_=Uuid),
    bindparam("seller_id", type_=Uuid),
    bindparam("price", type_=DECIMAL(20, 8)),
    bindparam("quantity", type_=DECIMAL(20, 8)),
    bindparam("total_amount", type_=DECIMAL(20, 8)),
    bindparam("buyer_fee", type_=DECIMAL(20, 8)),
    bindparam("seller_fee", type_=DECIMAL(20, 8)),
    bindparam("timestamp", type_=DateTime(timezone=True)),
)


def _parse_timestamp(raw_value: Any) -> datetime:
    """Resolve an ISO timestamp string or datetime into a UTC datetime."""
    if isinstance(raw_value, datetime):
        return (
            raw_value if raw_value.tzinfo is not None else raw_value.replace(tzinfo=UTC)
        )
    if isinstance(raw_value, str):
        parsed = datetime.fromisoformat(raw_value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC)


def _coerce_uuid(value: Any) -> UUID:
    """Coerce a UUID or string value to a UUID instance."""
    return value if isinstance(value, UUID) else UUID(str(value))


def _normalise_order_params(order: dict[str, Any]) -> dict[str, Any]:
    """Normalise one canonical order update dict into SQL bind parameters."""
    raw_price = order.get("price")
    created_at = _parse_timestamp(order.get("created_at"))
    updated_at = _parse_timestamp(order.get("updated_at") or created_at)
    raw_user_id = order.get("user_id")
    return {
        "order_id": _coerce_uuid(order["id"]),
        "stock_id": _coerce_uuid(order["stock_id"]),
        "side": order["side"],
        "price": Decimal(str(raw_price)) if raw_price is not None else None,
        "quantity": Decimal(str(order["quantity"])),
        "filled_quantity": Decimal(str(order.get("filled_quantity", 0))),
        "total_fee": Decimal(str(order.get("total_fee", 0))),
        "status": order.get("status", OrderStatus.PENDING.value),
        "time_in_force": order.get("time_in_force"),
        "client_order_id": order.get("client_order_id"),
        "rejection_reason": order.get("rejection_reason"),
        "created_at": created_at,
        "updated_at": updated_at,
        "type": order.get("type", OrderType.LIMIT.value),
        "user_id": (
            _coerce_uuid(raw_user_id) if raw_user_id is not None else DEFAULT_USER_ID
        ),
    }


def _merge_order_status(current_status: str, incoming_status: str) -> str:
    """Select the monotonically more advanced order status."""
    current_rank = _ORDER_STATUS_RANK.get(current_status, -1)
    incoming_rank = _ORDER_STATUS_RANK.get(incoming_status, -1)
    if current_rank > incoming_rank:
        return current_status
    return incoming_status


def coalesce_order_updates(
    orders: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Coalesce duplicate order_id updates in a batch monotonically.

    Preserves ``PENDING`` -> ``PARTIALLY_FILLED`` -> ``CANCELLED`` /
    ``FILLED`` precedence, monotonic ``filled_quantity``, ``total_fee``, and
    ``updated_at``, and never regresses terminal statuses.

    Args:
        orders: Sequence of canonical order update dictionaries.

    Returns:
        Deduplicated list of normalised SQL parameter dictionaries in
        first-seen order.
    """
    coalesced: dict[UUID, dict[str, Any]] = {}
    for order in orders:
        params = _normalise_order_params(order)
        if params["status"] in _ACCEPTED_STATUSES:
            params["rejection_reason"] = None
        order_id: UUID = params["order_id"]
        existing = coalesced.get(order_id)
        if existing is None:
            coalesced[order_id] = params
            continue

        if (
            existing["status"] in _ACCEPTED_STATUSES
            and params["status"] == OrderStatus.REJECTED.value
        ):
            continue

        if (
            existing["status"] == OrderStatus.REJECTED.value
            and params["status"] in _ACCEPTED_STATUSES
        ):
            # Replace rejected metadata cleanly so no hybrid row is emitted.
            coalesced[order_id] = params
            continue

        existing["stock_id"] = params["stock_id"]
        existing["user_id"] = params["user_id"]
        existing["type"] = params["type"]
        existing["side"] = params["side"]
        existing["price"] = params["price"]
        existing["quantity"] = params["quantity"]
        existing["time_in_force"] = params["time_in_force"]
        existing["client_order_id"] = params["client_order_id"]
        existing["created_at"] = params["created_at"]
        existing["filled_quantity"] = max(
            existing["filled_quantity"], params["filled_quantity"]
        )
        existing["total_fee"] = max(existing["total_fee"], params["total_fee"])
        merged_status = _merge_order_status(existing["status"], params["status"])
        existing["status"] = merged_status
        if merged_status in _ACCEPTED_STATUSES:
            existing["rejection_reason"] = None
        elif params["rejection_reason"] is not None:
            existing["rejection_reason"] = params["rejection_reason"]
        existing["updated_at"] = max(existing["updated_at"], params["updated_at"])

    return list(coalesced.values())


async def persist_market_snapshot(
    stock_id: UUID, snapshot: dict[str, Any], db: AsyncSession
) -> None:
    """Persist a market snapshot to PostgreSQL.

    Args:
        stock_id: The stock ID.
        snapshot: The order book snapshot containing bids and asks.
        db: Database session.
    """
    query = text("""
        INSERT INTO market_snapshot (stock_id, timestamp, bids, asks)
        VALUES (:stock_id, :timestamp, :bids, :asks)
    """).bindparams(
        bindparam("bids", type_=JSONB),
        bindparam("asks", type_=JSONB),
    )

    await db.execute(
        query,
        {
            "stock_id": stock_id,
            "timestamp": _parse_timestamp(snapshot.get("timestamp")),
            "bids": snapshot["bids"],
            "asks": snapshot["asks"],
        },
    )


async def persist_orders(
    orders: Sequence[dict[str, Any]], db: AsyncSession
) -> set[UUID]:
    """Batch-upsert canonical order rows with monotonic progression.

    Coalesces multiple updates for the same ``order_id`` within the batch and
    executes a single SQLAlchemy ``executemany`` upsert.

    Args:
        orders: Canonical order state update dictionaries.
        db: Database session.

    Returns:
        Set of order UUIDs upserted in this batch.
    """
    if not orders:
        return set()

    coalesced_rows = coalesce_order_updates(orders)
    await db.execute(_UPSERT_ORDER_SQL, coalesced_rows)
    return {row["order_id"] for row in coalesced_rows}


async def persist_order(order: dict[str, Any], db: AsyncSession) -> None:
    """Upsert a single canonical order row with monotonic progression.

    Preserves immutable order metadata and never regresses filled_quantity or
    terminal order statuses on at-least-once Kafka redelivery.

    Args:
        order: Canonical order state update dictionary.
        db: Database session.
    """
    await persist_orders([order], db)


async def persist_trades_batch(
    trades_with_stock_ids: Sequence[tuple[UUID, dict[str, Any]]],
    db: AsyncSession,
    *,
    known_order_ids: set[UUID] | None = None,
) -> None:
    """Batch-persist trades across one or more events idempotently.

    Inserts any missing legacy fallback order stubs first via ``executemany``
    (``ON CONFLICT DO NOTHING``), then inserts all trades in a single
    ``executemany`` statement (``ON CONFLICT DO NOTHING``) so foreign-key
    constraints always hold.

    Args:
        trades_with_stock_ids: Sequence of ``(stock_id, trade_dict)`` pairs.
        db: Database session.
        known_order_ids: Order IDs already upserted in the current transaction.
    """
    if not trades_with_stock_ids:
        return

    covered = set(known_order_ids) if known_order_ids else set()
    stub_rows: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []
    seen_trade_ids: set[UUID] = set()

    for stock_id, trade in trades_with_stock_ids:
        timestamp = _parse_timestamp(trade.get("timestamp"))
        price = Decimal(str(trade["price"]))
        quantity = Decimal(str(trade["quantity"]))
        buyer_id = _coerce_uuid(trade["buyer_order_id"])
        seller_id = _coerce_uuid(trade["seller_order_id"])

        if buyer_id not in covered:
            stub_rows.append(
                {
                    "order_id": buyer_id,
                    "stock_id": stock_id,
                    "side": "BUY",
                    "price": price,
                    "quantity": quantity,
                    "filled_quantity": Decimal(0),
                    "total_fee": Decimal(0),
                    "status": OrderStatus.PENDING.value,
                    "created_at": timestamp,
                    "updated_at": timestamp,
                    "type": OrderType.LIMIT.value,
                    "user_id": DEFAULT_USER_ID,
                }
            )
            covered.add(buyer_id)

        if seller_id not in covered:
            stub_rows.append(
                {
                    "order_id": seller_id,
                    "stock_id": stock_id,
                    "side": "SELL",
                    "price": price,
                    "quantity": quantity,
                    "filled_quantity": Decimal(0),
                    "total_fee": Decimal(0),
                    "status": OrderStatus.PENDING.value,
                    "created_at": timestamp,
                    "updated_at": timestamp,
                    "type": OrderType.LIMIT.value,
                    "user_id": DEFAULT_USER_ID,
                }
            )
            covered.add(seller_id)

        # Preserve the matcher's fill ID so redelivered batches are idempotent.
        trade_id = _coerce_uuid(trade["id"]) if trade.get("id") is not None else uuid4()
        if trade_id in seen_trade_ids:
            continue
        seen_trade_ids.add(trade_id)
        trade_rows.append(
            {
                "id": trade_id,
                "stock_id": stock_id,
                "price": price,
                "quantity": quantity,
                "buyer_id": buyer_id,
                "seller_id": seller_id,
                "timestamp": timestamp,
                "total_amount": price * quantity,
                "buyer_fee": Decimal(str(trade.get("buyer_fee", 0))),
                "seller_fee": Decimal(str(trade.get("seller_fee", 0))),
            }
        )

    if stub_rows:
        await db.execute(_INSERT_FALLBACK_ORDER_STUB_SQL, stub_rows)

    if trade_rows:
        await db.execute(_INSERT_TRADE_SQL, trade_rows)


async def persist_trades(
    stock_id: UUID,
    trades: list[dict[str, Any]],
    db: AsyncSession,
    *,
    known_order_ids: set[UUID] | None = None,
) -> None:
    """Persist trades for a single stock to PostgreSQL idempotently.

    When canonical order_updates have already been persisted in the same
    transaction, pass their IDs in known_order_ids so no stub rows are needed.
    For legacy events without order_updates, missing order rows are created
    with ON CONFLICT DO NOTHING so real order rows are never overwritten.

    Args:
        stock_id: The stock ID.
        trades: List of trade records.
        db: Database session.
        known_order_ids: Order IDs already upserted in the current transaction.
    """
    await persist_trades_batch(
        [(stock_id, trade) for trade in trades],
        db,
        known_order_ids=known_order_ids,
    )
