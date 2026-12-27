from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from order_book_simulator.common.events import (
    EVENT_SCHEMA_VERSION,
    LEGACY_ORDER_EVENT_SCHEMA_VERSION,
    MARKET_DATA_EVENT_SCHEMA_VERSION,
    MAX_REJECTION_REASON_LENGTH,
    ORDER_EVENT_SCHEMA_VERSION,
    VALID_ORDER_STATUSES,
    EventValidationError,
    validate_market_data_event,
    validate_numeric_20_8,
    validate_order_event,
    validate_order_schema_version,
    validate_schema_version,
)
from order_book_simulator.common.models import OrderStatus, TimeInForce


def _valid_event(stock_id: str | None = None) -> dict[str, Any]:
    """Build a valid canonical v1 market-data event."""
    resolved_stock_id = stock_id or str(uuid4())
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat()
    order_id = str(uuid4())
    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "stock_id": resolved_stock_id,
        "ticker": "AAPL",
        "timestamp": now,
        "sequence_number": 1,
        "bids": [{"price": "100.00", "quantity": "10", "order_count": 1}],
        "asks": [],
        "trades": [],
        "order_updates": [
            {
                "id": order_id,
                "user_id": str(uuid4()),
                "stock_id": resolved_stock_id,
                "type": "LIMIT",
                "side": "BUY",
                "status": "PENDING",
                "price": "100.00",
                "quantity": "10",
                "filled_quantity": "0",
                "total_fee": "0",
                "time_in_force": "GTC",
                "client_order_id": "cid-1",
                "created_at": now,
                "updated_at": now,
            }
        ],
    }


def test_validate_schema_version_accepts_v1_and_omitted():
    """Accept schema_version=1 and legacy events omitting schema_version."""
    assert validate_schema_version({}) == 1
    assert validate_schema_version({"schema_version": 1}) == 1


@pytest.mark.parametrize("bad_version", [0, 2, "1", True, False, 1.0])
def test_validate_schema_version_rejects_invalid_values(bad_version: Any):
    """Reject unsupported or non-integer schema versions."""
    with pytest.raises(EventValidationError):
        validate_schema_version({"schema_version": bad_version})


def _valid_order_event(schema_version: int | None = 2) -> dict[str, Any]:
    """Build a valid order Kafka event payload for v1 or v2 testing."""
    payload: dict[str, Any] = {
        "type": "order",
        "id": str(uuid4()),
        "user_id": str(uuid4()),
        "stock_id": str(uuid4()),
        "ticker": "AAPL",
        "side": "BUY",
        "order_type": "LIMIT",
        "price": "100.00",
        "quantity": "10",
        "time_in_force": "GTC",
        "client_order_id": "cid-1",
        "gateway_received_at": datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat(),
    }
    if schema_version is not None:
        payload["schema_version"] = schema_version
    return payload


def test_schema_version_constants_split_order_and_market_data():
    """Expose v2 order schema and v1 market-data schema with compat alias."""
    assert ORDER_EVENT_SCHEMA_VERSION == 2
    assert LEGACY_ORDER_EVENT_SCHEMA_VERSION == 1
    assert MARKET_DATA_EVENT_SCHEMA_VERSION == 1
    assert EVENT_SCHEMA_VERSION == MARKET_DATA_EVENT_SCHEMA_VERSION


def test_validate_order_schema_version_accepts_omitted_v1_and_v2():
    """Accept omitted (legacy v1), v1, and v2 order schema versions."""
    assert validate_order_schema_version({}) == 1
    assert validate_order_schema_version({"schema_version": 1}) == 1
    assert validate_order_schema_version({"schema_version": 2}) == 2


@pytest.mark.parametrize("bad_version", [0, 3, "2", True, False, 2.0])
def test_validate_order_schema_version_rejects_invalid_values(bad_version: Any):
    """Reject unsupported or non-integer order schema versions."""
    with pytest.raises(EventValidationError):
        validate_order_schema_version({"schema_version": bad_version})


@pytest.mark.parametrize("tif", [None, "GTC", "DAY", "IOC", "FOK", "LEGACY_TIF"])
def test_validate_order_event_accepts_v1_legacy_time_in_force(tif: str | None):
    """Accept legacy v1 order events with optional or custom time_in_force."""
    for version in (None, 1):
        event = _valid_order_event(schema_version=version)
        event["time_in_force"] = tif
        assert validate_order_event(event) is event


@pytest.mark.parametrize("tif", ["GTC", "DAY", "IOC", "FOK", TimeInForce.IOC])
def test_validate_order_event_accepts_v2_valid_time_in_force(tif: Any):
    """Accept v2 order events carrying any valid TimeInForce member."""
    event = _valid_order_event(schema_version=2)
    event["time_in_force"] = tif
    assert validate_order_event(event) is event


@pytest.mark.parametrize(
    "mutator",
    [
        lambda e: e.update({"schema_version": 3}),
        lambda e: e.pop("time_in_force"),
        lambda e: e.update({"time_in_force": None}),
        lambda e: e.update({"time_in_force": "BOGUS"}),
        lambda e: e.update({"time_in_force": "GT\x00C"}),
        lambda e: e.update({"time_in_force": 123}),
        lambda e: e.update({"id": "not-a-uuid"}),
        lambda e: e.update({"stock_id": "not-a-uuid"}),
        lambda e: e.update({"ticker": "X" * 21}),
        lambda e: e.update({"side": "HOLD"}),
        lambda e: e.update({"order_type": "ICEBERG"}),
        lambda e: e.pop("price"),
        lambda e: e.update({"quantity": "not-a-number"}),
        lambda e: e.update({"gateway_received_at": "2026-07-26T12:00:00"}),
    ],
)
def test_validate_order_event_rejects_invalid_v2_payloads(mutator):
    """Reject v2 order payloads with invalid schema version or TIF."""
    event = _valid_order_event(schema_version=2)
    mutator(event)
    with pytest.raises(EventValidationError):
        validate_order_event(event)


def test_validate_market_data_event_accepts_valid_v1_and_market_order():
    """Accept valid limit and market order updates plus valid trades."""
    stock_id = str(uuid4())
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC).isoformat()
    event = _valid_event(stock_id)
    buyer_id = str(uuid4())
    seller_id = event["order_updates"][0]["id"]
    event["order_updates"][0]["status"] = "FILLED"
    event["order_updates"][0]["filled_quantity"] = "10"
    event["order_updates"].append(
        {
            "id": buyer_id,
            "user_id": str(uuid4()),
            "stock_id": stock_id,
            "type": "MARKET",
            "side": "BUY",
            "status": "FILLED",
            "price": None,
            "quantity": "10",
            "filled_quantity": "10",
            "total_fee": "0",
            "time_in_force": None,
            "client_order_id": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    event["trades"] = [
        {
            "id": str(uuid4()),
            "stock_id": stock_id,
            "price": "100.00",
            "quantity": "10",
            "buyer_order_id": buyer_id,
            "seller_order_id": seller_id,
            "timestamp": now,
        }
    ]
    assert validate_market_data_event(event) is event


def test_validate_market_data_event_accepts_omitted_bids_and_asks():
    """Accept compact events omitting bids and asks while validating when present."""
    event = _valid_event()
    event.pop("bids")
    event.pop("asks")
    assert validate_market_data_event(event) is event


@pytest.mark.parametrize(
    "raw_value",
    [
        "100.000000000",
        "100.1234567800",
        "0.000000010",
        "100." + "0" * 32,
        "10." + "0" * 66_000,
    ],
)
def test_validate_numeric_20_8_rejects_excess_trailing_fractional_zeros(
    raw_value: str,
):
    """Reject decimals whose raw scale exceeds NUMERIC(20, 8), including padded zeros."""
    with pytest.raises(EventValidationError):
        validate_numeric_20_8(raw_value, "price")


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("100.00000000", "100.00000000"),
        ("100.12345678", "100.12345678"),
        ("0.00000001", "0.00000001"),
    ],
)
def test_validate_numeric_20_8_accepts_up_to_eight_fractional_digits(
    raw_value: str, expected: str
):
    """Accept positive decimals within the NUMERIC(20, 8) scale limit."""
    assert validate_numeric_20_8(raw_value, "price") == Decimal(expected)


@pytest.mark.parametrize(
    "raw_value",
    [
        "0E-9",
        "0e-20000",
        "0E+999999999999",
        "1E+30",
        "1.00000000000000000000000000000001",
    ],
)
def test_validate_numeric_20_8_rejects_out_of_range_exponents_and_precision(
    raw_value: str,
):
    """Reject out-of-range exponents and sub-scale non-zero digits."""
    with pytest.raises(EventValidationError):
        validate_numeric_20_8(raw_value, "quantity", allow_zero=True)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda e: e.update({"schema_version": 99}),
        lambda e: e.update({"stock_id": "not-a-uuid"}),
        lambda e: e.update({"ticker": ""}),
        lambda e: e.update({"ticker": "X" * 21}),
        lambda e: e.update({"timestamp": "2026-07-26T12:00:00"}),
        lambda e: e.update({"sequence_number": True}),
        lambda e: e.update({"bids": "not-a-list"}),
        lambda e: e.update({"asks": "not-a-list"}),
        lambda e: e.update({"bids": [{"price": "NaN", "quantity": "1"}]}),
        lambda e: e.update({"bids": [{"price": "1E+30", "quantity": "1"}]}),
        lambda e: e.update({"bids": [{"price": "1000000000000", "quantity": "1"}]}),
        lambda e: e.update(
            {"bids": [{"price": "999999999999.999999995", "quantity": "1"}]}
        ),
        lambda e: e.update({"bids": [{"price": "0.000000001", "quantity": "1"}]}),
        lambda e: e.update({"bids": [{"price": "100", "quantity": "-0"}]}),
        lambda e: e.update({"bids": [{"price": "100", "quantity": "0e-20000"}]}),
        lambda e: e.update({"bids": [{"price": "100", "quantity": "0E+999999999999"}]}),
        lambda e: e.update({"ticker": "AA\x00PL"}),
        lambda e: e["order_updates"][0].update({"time_in_force": "GT\x00C"}),
        lambda e: e["order_updates"][0].update({"client_order_id": "cid\x001"}),
        lambda e: e["order_updates"][0].update(
            {"status": "CANCELLED", "filled_quantity": "10"}
        ),
        lambda e: e.update(
            {
                "trades": [
                    {
                        "id": str(uuid4()),
                        "price": "999999.99999999",
                        "quantity": "1000000.00000001",
                        "buyer_order_id": str(uuid4()),
                        "seller_order_id": str(uuid4()),
                        "timestamp": "2026-07-26T12:00:00+00:00",
                    }
                ]
            }
        ),
        lambda e: e.update(
            {
                "trades": [
                    {
                        "id": str(uuid4()),
                        "price": "1000000",
                        "quantity": "1000000",
                        "buyer_order_id": str(uuid4()),
                        "seller_order_id": str(uuid4()),
                        "timestamp": "2026-07-26T12:00:00+00:00",
                    }
                ]
            }
        ),
        lambda e: e.update(
            {
                "trades": [
                    {
                        "id": str(uuid4()),
                        "stock_id": str(uuid4()),
                        "price": "100",
                        "quantity": "1",
                        "buyer_order_id": str(uuid4()),
                        "seller_order_id": str(uuid4()),
                        "timestamp": "2026-07-26T12:00:00+00:00",
                    }
                ]
            }
        ),
        lambda e: e["order_updates"][0].update({"status": "BOGUS"}),
        lambda e: e["order_updates"][0].update({"filled_quantity": "11"}),
        lambda e: e["order_updates"][0].update(
            {"status": "PENDING", "filled_quantity": "1"}
        ),
        lambda e: e["order_updates"][0].update(
            {"status": "PARTIALLY_FILLED", "filled_quantity": "0"}
        ),
        lambda e: e["order_updates"][0].update(
            {"status": "PARTIALLY_FILLED", "filled_quantity": "10"}
        ),
        lambda e: e["order_updates"][0].update(
            {"status": "FILLED", "filled_quantity": "5"}
        ),
        lambda e: e["order_updates"][0].update({"type": "MARKET", "price": "100"}),
        lambda e: e["order_updates"][0].update({"type": "LIMIT", "price": None}),
        lambda e: e["order_updates"][0].update({"time_in_force": "T" * 21}),
        lambda e: e["order_updates"][0].update({"client_order_id": "C" * 101}),
        lambda e: e["order_updates"][0].update({"stock_id": str(uuid4())}),
        lambda e: e["order_updates"][0].update({"created_at": "2026-07-26T12:00:00"}),
    ],
)
def test_validate_market_data_event_rejects_invalid_payloads(mutator):
    """Reject malformed, overflowing, or semantically inconsistent payloads."""
    event = _valid_event()
    mutator(event)
    with pytest.raises(EventValidationError):
        validate_market_data_event(event)


def test_valid_order_statuses_includes_rejected():
    """Include REJECTED in OrderStatus and VALID_ORDER_STATUSES."""
    assert OrderStatus.REJECTED.value == "REJECTED"
    assert "REJECTED" in VALID_ORDER_STATUSES


@pytest.mark.parametrize(
    "overrides",
    [
        {"type": "STOP", "price": "100.00", "quantity": "10"},
        {"type": "MARKET", "price": "100.00", "quantity": "10"},
        {"type": "LIMIT", "price": None, "quantity": "10"},
        {"type": "LIMIT", "price": "0", "quantity": "0"},
        {"type": "LIMIT", "price": "-5.00", "quantity": "-1"},
    ],
)
def test_validate_market_data_event_accepts_rejected_order_updates(
    overrides: dict[str, Any],
):
    """Accept REJECTED order updates with rejection_reason and domain-bad fields."""
    event = _valid_event()
    event["order_updates"][0].update(
        {
            "status": "REJECTED",
            "filled_quantity": "0",
            "time_in_force": "IOC",
            "rejection_reason": "STOP orders are not supported.",
            **overrides,
        }
    )
    assert validate_market_data_event(event) is event


@pytest.mark.parametrize(
    "bad_update",
    [
        {"status": "REJECTED", "filled_quantity": "1"},
        {"status": "REJECTED", "rejection_reason": "bad\x00reason"},
        {
            "status": "REJECTED",
            "rejection_reason": "x" * (MAX_REJECTION_REASON_LENGTH + 1),
        },
        {"status": "REJECTED", "rejection_reason": 123},
        {"status": "REJECTED", "quantity": "1E+30"},
        {"status": "REJECTED", "price": "999999999999.999999995"},
    ],
)
def test_validate_market_data_event_rejects_invalid_rejected_updates(
    bad_update: dict[str, Any],
):
    """Reject REJECTED order updates with fills, bad reasons, or NUMERIC overflow."""
    event = _valid_event()
    event["order_updates"][0].update({"filled_quantity": "0", **bad_update})
    with pytest.raises(EventValidationError):
        validate_market_data_event(event)
