from contextlib import nullcontext
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import requests

from order_book_simulator.common.models import TimeInForce
from order_book_simulator.ui.components import api_client, order_form, trade_history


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
