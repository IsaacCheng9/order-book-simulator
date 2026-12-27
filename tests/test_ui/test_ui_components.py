from contextlib import nullcontext
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import requests

from order_book_simulator.common.models import OrderStatus, TimeInForce
from order_book_simulator.ui.components import (
    api_client,
    order_blotter,
    order_form,
    trade_history,
)


class _FakeResponse:
    """Minimal requests.Response stub for API client unit tests."""

    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b"{}" if payload is not None else b""

    def json(self) -> dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"HTTP {self.status_code}",
                response=self,  # pyrefly: ignore[bad-argument-type]
            )


def test_submit_order_forwards_and_defaults_time_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward string or enum time_in_force and default omitted values to GTC."""
    captured: list[dict[str, Any]] = []

    def fake_post(url: str, json: dict[str, Any], timeout: int) -> _FakeResponse:
        del url, timeout
        captured.append(json)
        return _FakeResponse(200, {"id": str(uuid4()), **json})

    monkeypatch.setattr(api_client.requests, "post", fake_post)
    monkeypatch.setattr(api_client.st, "error", MagicMock())

    base = {
        "user_id": str(uuid4()),
        "ticker": "AAPL",
        "type": "LIMIT",
        "side": "BUY",
        "price": "100.00",
        "quantity": "10",
    }

    assert api_client.submit_order(base) is not None
    assert api_client.submit_order({**base, "time_in_force": "IOC"}) is not None
    assert (
        api_client.submit_order({**base, "time_in_force": TimeInForce.FOK}) is not None
    )

    assert [c["time_in_force"] for c in captured] == ["GTC", "IOC", "FOK"]


def test_blotter_client_helpers_get_orders_get_order_and_cancel_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise get_orders, get_order, and cancel_order HTTP paths and errors."""
    get_calls: list[tuple[str, dict[str, Any] | None]] = []
    delete_calls: list[tuple[str, dict[str, Any] | None]] = []

    order_id = str(uuid4())
    user_id = str(uuid4())
    stock_id = str(uuid4())

    def fake_get(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        del timeout
        get_calls.append((url, params))
        if url.endswith("/v1/order-book/orders"):
            return _FakeResponse(200, {"orders": [{"order_id": order_id}], "count": 1})
        if url.endswith(f"/v1/order-book/orders/{order_id}"):
            return _FakeResponse(200, {"order_id": order_id, "status": "PENDING"})
        return _FakeResponse(404, {"detail": "Not found"})

    def fake_delete(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        del timeout
        delete_calls.append((url, params))
        return _FakeResponse(200, {"status": "accepted", "order_id": order_id})

    monkeypatch.setattr(api_client.requests, "get", fake_get)
    monkeypatch.setattr(api_client.requests, "delete", fake_delete)
    warning_mock = MagicMock()
    monkeypatch.setattr(api_client.st, "warning", warning_mock)
    monkeypatch.setattr(api_client.st, "error", MagicMock())

    orders_resp = api_client.get_orders(
        limit=50, user_id=user_id, ticker="AAPL", status="PENDING"
    )
    assert orders_resp is not None
    assert orders_resp["count"] == 1
    assert get_calls[0][0].endswith("/v1/order-book/orders")
    assert get_calls[0][1] == {
        "limit": 50,
        "user_id": user_id,
        "ticker": "AAPL",
        "status": "PENDING",
    }

    order_resp = api_client.get_order(order_id)
    assert order_resp == {"order_id": order_id, "status": "PENDING"}

    missing_resp = api_client.get_order(str(uuid4()))
    assert missing_resp is None
    warning_mock.assert_called_once()

    cancel_resp = api_client.cancel_order(order_id, "AAPL", stock_id=stock_id)
    assert cancel_resp == {"status": "accepted", "order_id": order_id}
    assert delete_calls[0][0].endswith(f"/v1/order-book/orders/{order_id}")
    assert delete_calls[0][1] == {"ticker": "AAPL", "stock_id": stock_id}


def test_blotter_client_helpers_handle_error_responses_and_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handle 404, non-200, and RequestException outcomes for blotter helpers."""
    order_id = str(uuid4())
    warning_mock = MagicMock()
    error_mock = MagicMock()
    monkeypatch.setattr(api_client.st, "warning", warning_mock)
    monkeypatch.setattr(api_client.st, "error", error_mock)

    get_outcomes: list[_FakeResponse | Exception] = [
        _FakeResponse(404),
        _FakeResponse(503),
        requests.RequestException("orders timeout"),
        _FakeResponse(500),
        requests.RequestException("order timeout"),
    ]
    delete_outcomes: list[_FakeResponse | Exception] = [
        _FakeResponse(502),
        requests.RequestException("cancel timeout"),
    ]

    def fake_get(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        del url, params, timeout
        outcome = get_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def fake_delete(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        del url, params, timeout
        outcome = delete_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(api_client.requests, "get", fake_get)
    monkeypatch.setattr(api_client.requests, "delete", fake_delete)

    assert api_client.get_orders(ticker="UNKNOWN") is None
    warning_mock.assert_called_once_with("No matching stock or orders found")
    assert api_client.get_orders() is None
    assert api_client.get_orders() is None
    assert api_client.get_order(order_id) is None
    assert api_client.get_order(order_id) is None
    assert api_client.cancel_order(order_id, "AAPL") is None
    assert api_client.cancel_order(order_id, "AAPL") is None

    error_messages = [call.args[0] for call in error_mock.call_args_list]
    assert error_messages == [
        "Failed to fetch orders: 503",
        "Error fetching orders: orders timeout",
        f"Failed to fetch order {order_id}: 500",
        f"Error fetching order {order_id}: order timeout",
        f"Failed to cancel order {order_id}: 502",
        f"Error cancelling order {order_id}: cancel timeout",
    ]


def test_get_all_stocks_and_global_analytics_use_cache_and_do_not_cache_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache successful responses via @st.cache_data without caching failures."""
    api_client._fetch_all_stocks_cached.clear()
    api_client._fetch_global_trade_analytics_cached.clear()
    monkeypatch.setattr(api_client, "GATEWAY_URL", "http://test-gateway:8000")
    monkeypatch.setattr(api_client.st, "error", MagicMock())
    monkeypatch.setattr(api_client.st, "warning", MagicMock())

    calls = {"stocks": 0, "analytics": 0}
    fail_first = {"stocks": True}

    def fake_get(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        del params, timeout
        if url.endswith("/v1/market-data/stocks"):
            calls["stocks"] += 1
            if fail_first["stocks"]:
                fail_first["stocks"] = False
                return _FakeResponse(503)
            return _FakeResponse(200, {"stocks": [{"ticker": "AAPL"}]})
        if url.endswith("/v1/market-data/global-trades-analytics"):
            calls["analytics"] += 1
            return _FakeResponse(200, {"analytics": {"trade_count": 42}})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(api_client.requests, "get", fake_get)

    # First stocks call fails (503) and must NOT be cached.
    assert api_client.get_all_stocks() is None
    assert calls["stocks"] == 1

    # Second call succeeds and populates cache; third hits cache.
    first_ok = api_client.get_all_stocks()
    second_ok = api_client.get_all_stocks()
    assert first_ok == {"stocks": [{"ticker": "AAPL"}]}
    assert second_ok == first_ok
    assert calls["stocks"] == 2

    # Global analytics caches by (base_url, since_hours).
    a1 = api_client.get_global_trade_analytics(since_hours=24)
    a2 = api_client.get_global_trade_analytics(since_hours=24)
    a3 = api_client.get_global_trade_analytics(since_hours=8760)
    assert a1 == {"analytics": {"trade_count": 42}}
    assert a2 == a1
    assert a3 == a1
    assert calls["analytics"] == 2

    api_client._fetch_all_stocks_cached.clear()
    api_client._fetch_global_trade_analytics_cached.clear()


def test_get_global_trade_analytics_handles_errors_without_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return None, emit warning/error, and skip caching on analytics errors."""
    api_client._fetch_global_trade_analytics_cached.clear()
    monkeypatch.setattr(api_client, "GATEWAY_URL", "http://test-gateway:8000")
    warning_mock = MagicMock()
    error_mock = MagicMock()
    monkeypatch.setattr(api_client.st, "warning", warning_mock)
    monkeypatch.setattr(api_client.st, "error", error_mock)

    scripted: list[_FakeResponse | Exception] = [
        _FakeResponse(404),
        _FakeResponse(503),
        requests.RequestException("network timeout"),
        _FakeResponse(200, {"analytics": {"trade_count": 7}}),
    ]
    calls = 0

    def fake_get(
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 5,
    ) -> _FakeResponse:
        nonlocal calls
        del params, timeout
        assert url.endswith("/v1/market-data/global-trades-analytics")
        calls += 1
        outcome = scripted.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(api_client.requests, "get", fake_get)

    try:
        # 404 warns and is not cached.
        assert api_client.get_global_trade_analytics(since_hours=24) is None
        warning_mock.assert_called_once_with("No global analytics found")
        error_mock.assert_not_called()
        assert calls == 1

        # Non-404 HTTPError emits st.error and is not cached.
        assert api_client.get_global_trade_analytics(since_hours=24) is None
        error_mock.assert_called_once_with("Failed to fetch global analytics: 503")
        assert calls == 2

        # RequestException emits st.error and is not cached.
        assert api_client.get_global_trade_analytics(since_hours=24) is None
        assert error_mock.call_count == 2
        assert "Error fetching global analytics:" in error_mock.call_args.args[0]
        assert calls == 3

        # Subsequent retry succeeds and populates cache.
        first_ok = api_client.get_global_trade_analytics(since_hours=24)
        cached_ok = api_client.get_global_trade_analytics(since_hours=24)
        assert first_ok == {"analytics": {"trade_count": 7}}
        assert cached_ok == first_ok
        assert calls == 4
    finally:
        api_client._fetch_global_trade_analytics_cached.clear()


def test_trade_history_caps_number_input_max_value_at_1000(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce max_value=1000 on trade history limit input matching gateway."""
    number_input_kwargs: dict[str, Any] = {}

    class FakeStreamlit:
        def __init__(self) -> None:
            self.session_state: dict[str, Any] = {"available_stocks": ["AAPL"]}

        def header(self, *args: Any, **kwargs: Any) -> None:
            pass

        def columns(self, count: int) -> list[Any]:
            return [nullcontext() for _ in range(count)]

        def selectbox(self, label: str, options: list[Any], **kwargs: Any) -> Any:
            del label, kwargs
            return options[0]

        def number_input(self, label: str, **kwargs: Any) -> int:
            del label
            number_input_kwargs.update(kwargs)
            return int(kwargs["value"])

        def info(self, *args: Any, **kwargs: Any) -> None:
            pass

        def error(self, *args: Any, **kwargs: Any) -> None:
            pass

    monkeypatch.setattr(trade_history, "st", FakeStreamlit())
    monkeypatch.setattr(
        trade_history, "get_all_trades", lambda limit=100: {"trades": []}
    )

    trade_history.display_trade_history()

    assert number_input_kwargs["max_value"] == 1000
    assert number_input_kwargs["min_value"] == 10


def test_order_form_exposes_time_in_force_selector_and_submits_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose GTC/DAY/IOC/FOK selector in order_form and forward time_in_force."""
    selectbox_options: dict[str, list[Any]] = {}
    submitted_payloads: list[dict[str, Any]] = []
    captions: list[str] = []

    class FakeSessionState(dict):
        def __getattr__(self, name: str) -> Any:
            try:
                return self[name]
            except KeyError as exc:
                raise AttributeError(name) from exc

        def __setattr__(self, name: str, value: Any) -> None:
            self[name] = value

    class FakeStreamlit:
        session_state = FakeSessionState()

        def header(self, *args: Any, **kwargs: Any) -> None:
            pass

        def caption(self, text: str) -> None:
            captions.append(text)

        def form(self, key: str) -> Any:
            del key
            return nullcontext()

        def spinner(self, text: str) -> Any:
            del text
            return nullcontext()

        def columns(self, count: int) -> list[Any]:
            return [nullcontext() for _ in range(count)]

        def selectbox(self, label: str, options: list[Any], **kwargs: Any) -> Any:
            del kwargs
            selectbox_options[label] = list(options)
            if label == "Time in Force":
                return "IOC"
            return options[0]

        def number_input(self, label: str, **kwargs: Any) -> Any:
            del label
            return kwargs["value"]

        def text_input(self, label: str, **kwargs: Any) -> str:
            del label
            return str(kwargs["value"])

        def form_submit_button(self, label: str, **kwargs: Any) -> bool:
            del label, kwargs
            return True

        def success(self, *args: Any, **kwargs: Any) -> None:
            pass

        def json(self, *args: Any, **kwargs: Any) -> None:
            pass

        def error(self, *args: Any, **kwargs: Any) -> None:
            pass

    def fake_submit(order_data: dict[str, Any]) -> dict[str, Any]:
        submitted_payloads.append(order_data)
        return {"id": str(uuid4()), **order_data}

    fake_st = FakeStreamlit()
    monkeypatch.setattr(order_form, "st", fake_st)
    monkeypatch.setattr(
        order_form, "get_all_stocks", lambda: {"stocks": [{"ticker": "AAPL"}]}
    )
    monkeypatch.setattr(order_form, "submit_order", fake_submit)

    order_form.create_order_form()

    assert selectbox_options["Time in Force"] == ["GTC", "DAY", "IOC", "FOK"]
    assert any("DAY behaves identically to GTC" in c for c in captions)
    assert len(submitted_payloads) == 1
    assert submitted_payloads[0]["time_in_force"] == "IOC"
    assert fake_st.session_state.last_submitted_order_id is not None


class _FakeSessionState(dict[str, Any]):
    """Dict-backed Streamlit session_state supporting attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


class _FakeBlotterStreamlit:
    """Fake Streamlit harness recording calls made by order_blotter."""

    def __init__(
        self,
        *,
        session_state: dict[str, Any] | None = None,
        text_inputs: dict[str, str] | None = None,
        selectboxes: dict[str, Any] | None = None,
        number_inputs: dict[str, int] | None = None,
        clicked_buttons: set[str] | None = None,
    ) -> None:
        self.session_state = _FakeSessionState(session_state or {})
        self._text_inputs = text_inputs or {}
        self._selectboxes = selectboxes or {}
        self._number_inputs = number_inputs or {}
        self._clicked_buttons = clicked_buttons or set()
        self.metrics: list[tuple[str, Any]] = []
        self.errors: list[str] = []
        self.successes: list[str] = []
        self.infos: list[str] = []
        self.captions: list[str] = []
        self.dataframes: list[Any] = []
        self.rendered_buttons: list[str] = []
        self.rendered_selectboxes: dict[str, list[Any]] = {}
        self.fragment_intervals: list[int] = []

    def header(self, *args: Any, **kwargs: Any) -> None:
        pass

    def subheader(self, *args: Any, **kwargs: Any) -> None:
        pass

    def divider(self) -> None:
        pass

    def write(self, *args: Any, **kwargs: Any) -> None:
        pass

    def columns(self, spec: int | list[Any]) -> list[Any]:
        count = len(spec) if isinstance(spec, (list, tuple)) else spec
        return [nullcontext() for _ in range(count)]

    def text_input(self, label: str, **kwargs: Any) -> str:
        key = kwargs.get("key", label)
        if key in self._text_inputs:
            return self._text_inputs[key]
        return str(kwargs.get("value", ""))

    def selectbox(self, label: str, options: list[Any], **kwargs: Any) -> Any:
        key = kwargs.get("key", label)
        self.rendered_selectboxes[key] = list(options)
        if key in self._selectboxes:
            return self._selectboxes[key]
        return options[0]

    def number_input(self, label: str, **kwargs: Any) -> int:
        key = kwargs.get("key", label)
        if key in self._number_inputs:
            return self._number_inputs[key]
        return int(kwargs["value"])

    def button(self, label: str, **kwargs: Any) -> bool:
        key = kwargs.get("key", label)
        self.rendered_buttons.append(key)
        return key in self._clicked_buttons

    def metric(self, label: str, value: Any, **kwargs: Any) -> None:
        del kwargs
        self.metrics.append((label, value))

    def error(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.errors.append(message)

    def success(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.successes.append(message)

    def info(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.infos.append(message)

    def caption(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.captions.append(message)

    def dataframe(self, data: Any, **kwargs: Any) -> None:
        del kwargs
        self.dataframes.append(data)

    def fragment(self, *, run_every: int) -> Any:
        self.fragment_intervals.append(run_every)

        def _decorator(fn: Any) -> Any:
            return fn

        return _decorator


def test_order_blotter_lookup_hit_with_rejection_reason_and_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render looked-up order with rejection_reason and clear state on miss."""
    rejected_id = str(uuid4())
    rejected_detail = {
        "order_id": rejected_id,
        "stock_id": str(uuid4()),
        "ticker": "AAPL",
        "status": OrderStatus.REJECTED.value,
        "quantity": "10",
        "filled_quantity": "0",
        "time_in_force": "IOC",
        "rejection_reason": "STOP orders are not supported.",
    }
    fake_st = _FakeBlotterStreamlit(
        text_inputs={"blotter_lookup_order_id": f"  {rejected_id}  "},
        clicked_buttons={"blotter_lookup_btn"},
    )
    get_order_calls: list[str] = []

    def fake_get_order(oid: str) -> dict[str, Any] | None:
        get_order_calls.append(oid)
        return rejected_detail if oid == rejected_id else None

    monkeypatch.setattr(order_blotter, "st", fake_st)
    monkeypatch.setattr(order_blotter, "get_order", fake_get_order)
    monkeypatch.setattr(order_blotter, "get_orders", lambda **kwargs: {"orders": []})

    order_blotter.display_order_blotter()

    assert get_order_calls == [rejected_id]
    assert fake_st.session_state["looked_up_order"] == rejected_detail
    assert fake_st.metrics == [
        ("Status", "REJECTED"),
        ("Ticker", "AAPL"),
        ("Filled / Qty", "0 / 10"),
        ("Time in Force", "IOC"),
    ]
    assert fake_st.errors == ["Rejection reason: STOP orders are not supported."]
    assert "blotter_cancel_lookup_btn" not in fake_st.rendered_buttons

    # Looking up a missing order removes stale looked_up_order from state.
    missing_id = str(uuid4())
    fake_st_miss = _FakeBlotterStreamlit(
        session_state={"looked_up_order": rejected_detail},
        text_inputs={"blotter_lookup_order_id": missing_id},
        clicked_buttons={"blotter_lookup_btn"},
    )
    monkeypatch.setattr(order_blotter, "st", fake_st_miss)

    order_blotter.display_order_blotter()

    assert "looked_up_order" not in fake_st_miss.session_state
    assert fake_st_miss.metrics == []


@pytest.mark.parametrize(
    ("status", "expect_cancel_button"),
    [
        (OrderStatus.PENDING.value, True),
        (OrderStatus.PARTIALLY_FILLED.value, True),
        (OrderStatus.FILLED.value, False),
        (OrderStatus.CANCELLED.value, False),
        (OrderStatus.REJECTED.value, False),
    ],
)
def test_order_blotter_lookup_cancel_visibility_and_action(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    expect_cancel_button: bool,
) -> None:
    """Show lookup cancel only for PENDING/PARTIALLY_FILLED and invoke cancel."""
    order_id = str(uuid4())
    stock_id = str(uuid4())
    detail = {
        "order_id": order_id,
        "stock_id": stock_id,
        "ticker": "MSFT",
        "status": status,
        "quantity": "10",
        "filled_quantity": "2" if status == OrderStatus.PARTIALLY_FILLED.value else "0",
        "time_in_force": "GTC",
    }
    fake_st = _FakeBlotterStreamlit(
        session_state={"looked_up_order": detail},
        text_inputs={"blotter_lookup_order_id": order_id},
        clicked_buttons={"blotter_cancel_lookup_btn"},
    )
    cancel_calls: list[tuple[str, str, str | None]] = []

    def fake_cancel(
        oid: str, ticker: str, stock_id: str | None = None
    ) -> dict[str, Any]:
        cancel_calls.append((oid, ticker, stock_id))
        return {"status": "accepted", "order_id": oid}

    monkeypatch.setattr(order_blotter, "st", fake_st)
    monkeypatch.setattr(order_blotter, "cancel_order", fake_cancel)
    monkeypatch.setattr(order_blotter, "get_orders", lambda **kwargs: {"orders": []})

    order_blotter.display_order_blotter()

    if expect_cancel_button:
        assert "blotter_cancel_lookup_btn" in fake_st.rendered_buttons
        assert cancel_calls == [(order_id, "MSFT", stock_id)]
        assert fake_st.successes == [f"Cancellation submitted for {order_id}."]
    else:
        assert "blotter_cancel_lookup_btn" not in fake_st.rendered_buttons
        assert cancel_calls == []
        assert fake_st.successes == []


def test_order_blotter_filter_forwarding_empty_and_unavailable_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward filters to get_orders and handle unavailable or empty responses."""
    user_id = str(uuid4())
    recorded_kwargs: list[dict[str, Any]] = []

    def fake_get_orders(**kwargs: Any) -> dict[str, Any] | None:
        recorded_kwargs.append(kwargs)
        return None if len(recorded_kwargs) == 1 else {"orders": []}

    monkeypatch.setattr(order_blotter, "get_orders", fake_get_orders)

    # First call: concrete filters + unavailable (None) response.
    fake_st_unavailable = _FakeBlotterStreamlit(
        session_state={"available_stocks": ["AAPL", "MSFT"]},
        selectboxes={
            "blotter_ticker_filter": "AAPL",
            "blotter_status_filter": "PENDING",
        },
        text_inputs={"blotter_user_id_filter": f" {user_id} "},
        number_inputs={"blotter_limit": 25},
    )
    monkeypatch.setattr(order_blotter, "st", fake_st_unavailable)
    order_blotter.display_order_blotter()

    assert recorded_kwargs[0] == {
        "limit": 25,
        "user_id": user_id,
        "ticker": "AAPL",
        "status": "PENDING",
    }
    assert fake_st_unavailable.infos == ["No order blotter data available."]
    assert fake_st_unavailable.dataframes == []

    # Second call: "All" filters map to None + empty orders list.
    fake_st_empty = _FakeBlotterStreamlit(
        session_state={"available_stocks": ["AAPL", "MSFT"]},
        selectboxes={
            "blotter_ticker_filter": "All",
            "blotter_status_filter": "All",
        },
        text_inputs={"blotter_user_id_filter": ""},
        number_inputs={"blotter_limit": 100},
    )
    monkeypatch.setattr(order_blotter, "st", fake_st_empty)
    order_blotter.display_order_blotter()

    assert recorded_kwargs[1] == {
        "limit": 100,
        "user_id": None,
        "ticker": None,
        "status": None,
    }
    assert fake_st_empty.infos == ["No orders found for the selected filters."]
    assert fake_st_empty.dataframes == []


def test_order_blotter_renders_table_and_cancels_selected_active_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render blotter table and cancel only active orders via selection."""
    active_id = str(uuid4())
    active_stock_id = str(uuid4())
    filled_id = str(uuid4())
    orders = [
        {
            "order_id": active_id,
            "stock_id": active_stock_id,
            "ticker": "AAPL",
            "side": "BUY",
            "type": "LIMIT",
            "time_in_force": "GTC",
            "price": "150.00",
            "quantity": "10",
            "filled_quantity": "4",
            "status": OrderStatus.PARTIALLY_FILLED.value,
            "rejection_reason": None,
            "created_at": "2026-07-26T12:00:00+00:00",
        },
        {
            "order_id": filled_id,
            "stock_id": str(uuid4()),
            "ticker": "MSFT",
            "side": "SELL",
            "type": "MARKET",
            "time_in_force": "IOC",
            "price": None,
            "quantity": "5",
            "filled_quantity": "5",
            "status": OrderStatus.FILLED.value,
            "rejection_reason": None,
            "created_at": "2026-07-26T12:01:00+00:00",
        },
    ]
    fake_st = _FakeBlotterStreamlit(
        clicked_buttons={"blotter_cancel_selected_btn"},
    )
    cancel_calls: list[tuple[str, str, str | None]] = []

    def fake_cancel(
        oid: str, ticker: str, stock_id: str | None = None
    ) -> dict[str, Any]:
        cancel_calls.append((oid, ticker, stock_id))
        return {"status": "accepted", "order_id": oid}

    monkeypatch.setattr(order_blotter, "st", fake_st)
    monkeypatch.setattr(
        order_blotter,
        "get_orders",
        lambda **kwargs: {
            "orders": orders,
            "timestamp": "2026-07-26T12:05:00+00:00",
        },
    )
    monkeypatch.setattr(order_blotter, "cancel_order", fake_cancel)

    order_blotter.display_order_blotter()

    assert len(fake_st.dataframes) == 1
    assert list(fake_st.dataframes[0]["order_id"]) == [active_id, filled_id]
    assert any(c.startswith("Last updated:") for c in fake_st.captions)
    # Only the active PARTIALLY_FILLED order appears in cancel options.
    cancel_options = fake_st.rendered_selectboxes["blotter_cancel_select"]
    assert len(cancel_options) == 1
    assert active_id in cancel_options[0]
    assert filled_id not in cancel_options[0]
    assert cancel_calls == [(active_id, "AAPL", active_stock_id)]
    assert fake_st.successes == [f"Cancellation submitted for {active_id}."]


def test_create_auto_refresh_order_blotter_wraps_fragment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrap display_order_blotter in st.fragment with the given interval."""
    fake_st = _FakeBlotterStreamlit()
    display_mock = MagicMock()
    monkeypatch.setattr(order_blotter, "st", fake_st)
    monkeypatch.setattr(order_blotter, "display_order_blotter", display_mock)

    fragment_fn = order_blotter.create_auto_refresh_order_blotter(interval=5)
    fragment_fn()

    assert fake_st.fragment_intervals == [5]
    display_mock.assert_called_once_with()
