from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, TypedDict
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

MAX_DELTA_HISTORY = 2000
DEFAULT_ORDER_USER_ID = UUID("00000000-0000-0000-0000-000000000000")


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class TimeInForce(str, Enum):
    """Order time-in-force policy enforced by the matching engine.

    DAY is accepted for client compatibility and behaves identically to GTC
    because the simulator runs continuously without a market-close expiry.
    """

    GTC = "GTC"
    DAY = "DAY"
    IOC = "IOC"
    FOK = "FOK"


class OrderRequest(BaseModel):
    user_id: UUID
    ticker: str
    type: OrderType
    side: OrderSide
    price: Decimal | None = None
    quantity: Decimal
    time_in_force: TimeInForce = TimeInForce.GTC
    client_order_id: str | None = Field(default=None, max_length=100)

    @field_validator("time_in_force", mode="before")
    @classmethod
    def _default_null_time_in_force(cls, value: Any) -> Any:
        """Coerce explicit null time_in_force payloads to GTC."""
        if value is None:
            return TimeInForce.GTC
        return value

    @field_validator("ticker", "time_in_force", "client_order_id", mode="before")
    @classmethod
    def _reject_nul_bytes(cls, value: Any) -> Any:
        """Reject NUL bytes that Kafka consumers and PostgreSQL reject."""
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("must not contain NUL bytes")
        return value


class OrderResponse(BaseModel):
    id: UUID
    user_id: UUID
    ticker: str
    type: OrderType
    side: OrderSide
    status: OrderStatus
    price: Decimal | None
    quantity: Decimal
    filled_quantity: Decimal
    total_fee: Decimal
    time_in_force: TimeInForce | str | None
    client_order_id: str | None
    created_at: datetime
    updated_at: datetime


class OrderRecord(TypedDict):
    """Typed dict for order records sent to the producer."""

    id: UUID
    stock_id: UUID
    ticker: str
    user_id: UUID
    type: OrderType
    side: OrderSide
    price: Decimal | None
    quantity: Decimal
    time_in_force: TimeInForce | str | None
    client_order_id: str | None
    status: OrderStatus
    filled_quantity: Decimal
    total_fee: Decimal
    gateway_received_at: str


class Stock(BaseModel):
    id: UUID
    ticker: str
    company_name: str
    min_order_size: Decimal
    max_order_size: Decimal
    price_precision: int


@dataclass
class OrderBookEntry:
    """Represents an individual order in the order book."""

    id: UUID
    order_type: OrderType
    side: OrderSide
    quantity: Decimal
    price: Decimal | None
    # The time the order was added to the book in microseconds.
    entry_time: int
    original_quantity: Decimal | None = None
    filled_quantity: Decimal = Decimal(0)
    user_id: UUID = DEFAULT_ORDER_USER_ID
    time_in_force: str | None = None
    client_order_id: str | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.original_quantity is None:
            self.original_quantity = self.quantity


@dataclass
class FilledOrder:
    id: UUID
    stock_id: UUID
    price: Decimal
    quantity: Decimal
    buyer_order_id: UUID
    seller_order_id: UUID


@dataclass
class PriceLevel:
    """Represents a price level in the order book with its aggregated quantity."""

    price: Decimal
    orders: dict[UUID, OrderBookEntry] = field(default_factory=dict)
    total_quantity: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        if self.orders and self.total_quantity == Decimal(0):
            self.total_quantity = sum(
                (order.quantity for order in self.orders.values()),
                Decimal(0),
            )

    def add_order(self, order: OrderBookEntry) -> None:
        """Add an order to this level and update total_quantity."""
        existing = self.orders.get(order.id)
        if existing is not None:
            self.total_quantity -= existing.quantity
        self.orders[order.id] = order
        self.total_quantity += order.quantity

    def reduce_quantity(self, amount: Decimal) -> None:
        """Subtract matched quantity from total_quantity."""
        self.total_quantity -= amount

    def remove_order(self, order_id: UUID) -> OrderBookEntry | None:
        """Remove an order from this level and subtract its remaining qty."""
        order = self.orders.pop(order_id, None)
        if order is not None:
            self.total_quantity -= order.quantity
        return order

    @property
    def quantity(self) -> Decimal:
        """Return aggregated resting quantity at this price level in O(1)."""
        return self.total_quantity

    @property
    def order_count(self) -> int:
        return len(self.orders)


@dataclass
class OrderBookState:
    """Represents the current state of the order book."""

    stock_id: UUID
    ticker: str
    bids: list[PriceLevel]  # Sorted by price descending
    asks: list[PriceLevel]  # Sorted by price ascending
    last_trade_price: Decimal | None
    last_trade_quantity: Decimal | None
    last_update_time: datetime


class DeltaType(str, Enum):
    LEVEL_UPDATE = "LEVEL_UPDATE"
    LEVEL_REMOVE = "LEVEL_REMOVE"
    TRADE = "TRADE"


@dataclass
class Delta:
    sequence_number: int
    timestamp: float
    delta_type: DeltaType
    ticker: str
    side: OrderSide | None
    price: Decimal
    quantity: Decimal
    order_count: int | None = None
    # Only present for TRADE deltas.
    trade_id: UUID | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialise this delta directly into a JSON-ready dictionary."""
        return {
            "sequence_number": self.sequence_number,
            "timestamp": self.timestamp,
            "delta_type": self.delta_type.value,
            "ticker": self.ticker,
            "side": self.side.value if self.side is not None else None,
            "price": str(self.price),
            "quantity": str(self.quantity),
            "order_count": self.order_count,
            "trade_id": str(self.trade_id) if self.trade_id is not None else None,
        }
