import asyncio
import random
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import aiohttp
import pytest

from order_book_simulator.common.models import OrderRequest, OrderSide, OrderType
from order_book_simulator.matching.order_book import OrderBook
from order_book_simulator.simulator import (
    market_simulator as simulator_module,
)
from order_book_simulator.simulator import (
    market_simulator_stats as stats_module,
)
from order_book_simulator.simulator.cli import DEFAULT_STOCK_PRICES
from order_book_simulator.simulator.market_simulator import MarketSimulator
from order_book_simulator.simulator.market_simulator_stats import (
    MarketSimulatorStats,
)
from order_book_simulator.simulator.random_order_generator import (
    RandomOrderGenerator,
    SharedPriceState,
)


@pytest.mark.asyncio
async def test_run_with_http_propagates_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate startup failures so the CLI can return a failure status."""
    simulator = MarketSimulator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(100)},
        num_workers=1,
        num_producers=1,
    )
    session = MagicMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        simulator,
        "_set_up_http_client_settings",
        MagicMock(return_value=(MagicMock(), MagicMock())),
    )
    monkeypatch.setattr(
        simulator_module.aiohttp,
        "ClientSession",
        MagicMock(return_value=session_context),
    )
    monkeypatch.setattr(
        simulator,
        "_check_server_health",
        AsyncMock(side_effect=RuntimeError("gateway unavailable")),
    )

    with pytest.raises(RuntimeError, match="gateway unavailable"):
        await simulator.run_with_http("http://gateway:8000")


@pytest.mark.asyncio
async def test_run_cancellation_terminates_promptly_when_queue_is_full() -> None:
    """Cancel cleanly without deadlocking or leaking tasks when queue is full."""
    simulator = MarketSimulator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(100)},
        initial_orders_per_second=1_000,
        rate_adjustment_interval=60.0,
        stats_interval=60.0,
        num_workers=2,
        num_producers=2,
        queue_size=2,
    )
    baseline_tasks = set(asyncio.all_tasks())
    workers_started = 0
    all_workers_started = asyncio.Event()
    block_forever = asyncio.Event()

    async def blocked_handler(order, session) -> bool:
        nonlocal workers_started
        workers_started += 1
        if workers_started >= simulator.num_workers:
            all_workers_started.set()
        await block_forever.wait()
        return True

    run_task = asyncio.create_task(simulator.run(blocked_handler))
    await asyncio.wait_for(all_workers_started.wait(), timeout=2.0)

    # Wait until the bounded queue fills while workers remain blocked.
    deadline = asyncio.get_running_loop().time() + 2.0
    while not simulator.order_queue.full():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)

    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, timeout=1.0)

    assert simulator.running is False
    assert len(simulator.workers) == 2
    assert all(worker.done() for worker in simulator.workers)
    assert set(asyncio.all_tasks()) == baseline_tasks


@pytest.mark.asyncio
async def test_stop_via_running_flag_terminates_without_deadlock() -> None:
    """Clearing running=False exits cleanly without hanging on join or workers."""
    simulator = MarketSimulator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(100)},
        initial_orders_per_second=1_000,
        rate_adjustment_interval=60.0,
        stats_interval=60.0,
        num_workers=2,
        num_producers=2,
        queue_size=2,
    )
    baseline_tasks = set(asyncio.all_tasks())
    worker_started = asyncio.Event()
    block_forever = asyncio.Event()

    async def blocked_handler(order, session) -> bool:
        worker_started.set()
        await block_forever.wait()
        return True

    run_task = asyncio.create_task(simulator.run(blocked_handler))
    await asyncio.wait_for(worker_started.wait(), timeout=2.0)

    # Clearing running stops producers once they finish putting or break.
    simulator.running = False
    # Drain one queued item if producers are already blocked in put() so they
    # observe running=False and return normally into the else branch.
    while not simulator.order_queue.empty():
        simulator.order_queue.get_nowait()
        simulator.order_queue.task_done()

    await asyncio.wait_for(run_task, timeout=2.0)

    assert simulator.running is False
    assert len(simulator.workers) == 2
    assert all(worker.done() for worker in simulator.workers)
    assert set(asyncio.all_tasks()) == baseline_tasks


@pytest.mark.asyncio
async def test_producer_exception_cancels_sibling_producers_without_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate producer failure and cancel sibling producer tasks cleanly."""
    simulator = MarketSimulator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(100)},
        initial_orders_per_second=100,
        rate_adjustment_interval=60.0,
        stats_interval=60.0,
        num_workers=1,
        num_producers=2,
        queue_size=2,
    )
    baseline_tasks = set(asyncio.all_tasks())
    first_producer = simulator.producers[0]
    block_forever = asyncio.Event()

    async def failing_run_producer(producer) -> None:
        if producer is first_producer:
            raise RuntimeError("producer exploded")
        await block_forever.wait()

    monkeypatch.setattr(simulator, "_run_producer", failing_run_producer)

    with pytest.raises(RuntimeError, match="producer exploded"):
        await asyncio.wait_for(
            simulator.run(AsyncMock(return_value=True)),
            timeout=2.0,
        )

    assert simulator.running is False
    assert set(asyncio.all_tasks()) == baseline_tasks


def test_simulator_stats_tracks_counts_and_rolling_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Track orders and cancellations separately while keeping combined rate."""
    timestamps = iter([100.0, 102.0, 107.0])
    monkeypatch.setattr(stats_module.time, "time", lambda: next(timestamps))
    stats = MarketSimulatorStats(window_size=5.0)

    assert stats.total_orders == 0
    assert stats.total_cancellations == 0
    assert stats.get_current_rate() == 0.0

    for _ in range(7):
        stats.record_order()
    for _ in range(3):
        stats.record_cancellation()
    assert stats.total_orders == 7
    assert stats.total_cancellations == 3
    assert stats.get_current_rate() == pytest.approx(5.0)

    # Advancing past the 5s window evicts the initial t=100.0 sample.
    for _ in range(20):
        stats.record_order()
    for _ in range(5):
        stats.record_cancellation()
    assert stats.total_orders == 27
    assert stats.total_cancellations == 8
    assert stats.get_current_rate() == pytest.approx(5.0)
    assert list(stats.window_timestamps) == [102.0, 107.0]


def test_producers_share_single_coherent_price_state() -> None:
    """Share one fair price state across all producers in a simulator."""
    simulator = MarketSimulator(
        tickers=["AAPL", "MSFT"],
        base_prices={"AAPL": 175.0, "MSFT": 380.0},
        min_order_sizes={"AAPL": Decimal(1), "MSFT": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10), "MSFT": Decimal(10)},
        num_producers=4,
    )

    assert len(simulator.producers) == 4
    for producer in simulator.producers:
        assert producer.price_state is simulator.price_state

    # Advancing the fair price from one producer updates all sibling producers.
    simulator.price_state.prices["AAPL"] = 190.0
    updated = simulator.producers[0].price_state.step("AAPL")
    for producer in simulator.producers[1:]:
        assert producer.price_state.get_price("AAPL") == updated


def test_shared_price_state_mean_reverts_and_clamps_bounds() -> None:
    """Pull drifted prices back toward base price and respect floor bounds."""
    price_state = SharedPriceState(
        base_prices={"AAPL": 100.0, "PENNY": 0.01},
        price_volatility=0.0,
        mean_reversion_speed=0.2,
    )

    # Drifted above base: reverts monotonically downward toward 100.0.
    price_state.prices["AAPL"] = 115.0
    first_down = price_state.step("AAPL")
    second_down = price_state.step("AAPL")
    assert first_down == pytest.approx(112.0)
    assert second_down == pytest.approx(109.6)

    # Drifted below base: reverts monotonically upward toward 100.0.
    price_state.prices["AAPL"] = 85.0
    first_up = price_state.step("AAPL")
    assert first_up == pytest.approx(88.0)

    # Extreme shock still respects [0.8 * base, 1.2 * base] and >= 0.01 floor.
    noisy_state = SharedPriceState(
        base_prices={"AAPL": 100.0, "PENNY": 0.01},
        price_volatility=10.0,
        mean_reversion_speed=0.05,
    )
    for _ in range(100):
        aapl_price = noisy_state.step("AAPL")
        penny_price = noisy_state.step("PENNY")
        assert 80.0 <= aapl_price <= 120.0
        assert penny_price >= 0.01


def test_passive_and_aggressive_limit_quotes_bracket_mid_price() -> None:
    """Place passive quotes behind mid and aggressive quotes across mid."""
    passive_state = SharedPriceState(
        base_prices={"TEST": 100.0},
        price_volatility=0.0,
        mean_reversion_speed=0.0,
    )
    passive_gen = RandomOrderGenerator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(10)},
        market_order_ratio=0.0,
        aggressive_limit_ratio=0.0,
        max_spread_ticks=5,
        price_state=passive_state,
    )

    seen_sides: set[OrderSide] = set()
    for _ in range(100):
        order = passive_gen._generate_single_order_randomly()
        assert order.type == OrderType.LIMIT
        assert order.price is not None
        seen_sides.add(order.side)
        if order.side == OrderSide.BUY:
            assert Decimal("99.95") <= order.price < Decimal("100.00")
        else:
            assert Decimal("100.00") < order.price <= Decimal("100.05")
    assert seen_sides == {OrderSide.BUY, OrderSide.SELL}

    aggressive_gen = RandomOrderGenerator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(10)},
        market_order_ratio=0.0,
        aggressive_limit_ratio=1.0,
        max_spread_ticks=5,
        price_state=passive_state,
    )
    seen_aggressive_sides: set[OrderSide] = set()
    for _ in range(100):
        order = aggressive_gen._generate_single_order_randomly()
        assert order.type == OrderType.LIMIT
        assert order.price is not None
        seen_aggressive_sides.add(order.side)
        if order.side == OrderSide.BUY:
            assert Decimal("100.00") < order.price <= Decimal("100.05")
        else:
            assert Decimal("99.95") <= order.price < Decimal("100.00")
    assert seen_aggressive_sides == {OrderSide.BUY, OrderSide.SELL}


@pytest.mark.parametrize("invalid_ratio", [-0.1, 1.0, 1.5, float("nan")])
def test_market_simulator_rejects_invalid_cancel_ratio(
    invalid_ratio: float,
) -> None:
    """Reject cancel_ratio values outside [0.0, 1.0)."""
    with pytest.raises(ValueError, match="cancel_ratio"):
        MarketSimulator(
            tickers=["TEST"],
            base_prices={"TEST": 100.0},
            min_order_sizes={"TEST": Decimal(1)},
            max_order_sizes={"TEST": Decimal(10)},
            cancel_ratio=invalid_ratio,
        )


def test_market_simulator_rejects_non_positive_max_tracked_orders() -> None:
    """Reject non-positive tracked-order ring buffer capacities."""
    with pytest.raises(ValueError, match="max_tracked_orders"):
        MarketSimulator(
            tickers=["TEST"],
            base_prices={"TEST": 100.0},
            min_order_sizes={"TEST": Decimal(1)},
            max_order_sizes={"TEST": Decimal(10)},
            max_tracked_orders=0,
        )


def _make_response_cm(
    status: int = 200,
    payload: dict[str, str] | None = None,
) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.json = AsyncMock(return_value=payload if payload is not None else {})
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=response)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


@pytest.mark.asyncio
async def test_send_order_http_tracks_limit_orders_in_bounded_buffer() -> None:
    """Track only accepted passive limit order IDs in the bounded ring buffer."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
        max_tracked_orders=2,
    )
    session = MagicMock()
    session.post = MagicMock(
        side_effect=[
            _make_response_cm(200, {"id": "order-1"}),
            _make_response_cm(200, {"id": "order-market"}),
            _make_response_cm(200, {"id": "order-aggressive-buy"}),
            _make_response_cm(200, {"id": "order-aggressive-sell"}),
            _make_response_cm(200, {"id": "order-2"}),
            _make_response_cm(200, {"id": "order-3"}),
            _make_response_cm(500, {"id": "order-failed"}),
        ]
    )

    passive_buy = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )
    passive_sell = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.SELL,
        price=Decimal("175.05"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )
    aggressive_buy = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("175.05"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )
    aggressive_sell = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.SELL,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )
    market_order = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.MARKET,
        side=OrderSide.BUY,
        price=None,
        quantity=Decimal(5),
        time_in_force="DAY",
    )

    assert await simulator._send_order_http(passive_buy, session, "http://gw:8000/")
    assert await simulator._send_order_http(market_order, session, "http://gw:8000/")
    assert await simulator._send_order_http(aggressive_buy, session, "http://gw:8000/")
    assert await simulator._send_order_http(aggressive_sell, session, "http://gw:8000/")
    assert await simulator._send_order_http(passive_sell, session, "http://gw:8000/")
    assert await simulator._send_order_http(passive_buy, session, "http://gw:8000/")
    assert not await simulator._send_order_http(passive_buy, session, "http://gw:8000/")

    # Ring buffer maxlen=2 evicts order-1 and skips market, aggressive, and failed orders.
    assert list(simulator._tracked_orders) == [
        ("order-2", "AAPL"),
        ("order-3", "AAPL"),
    ]


@pytest.mark.asyncio
async def test_cancel_order_http_sends_delete_and_handles_errors() -> None:
    """Issue DELETE /v1/order-book/orders/{id}?ticker=... and handle errors."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
    )
    session = MagicMock()
    session.delete = MagicMock(return_value=_make_response_cm(200))

    succeeded = await simulator._cancel_order_http(
        "order-42",
        "AAPL",
        session,
        "http://gateway:8000/",
    )

    assert succeeded is True
    session.delete.assert_called_once_with(
        "http://gateway:8000/v1/order-book/orders/order-42",
        params={"ticker": "AAPL"},
    )

    failing_session = MagicMock()
    failing_session.delete = MagicMock(
        side_effect=aiohttp.ClientError("connection reset")
    )
    failed = await simulator._cancel_order_http(
        "order-43",
        "AAPL",
        failing_session,
        "http://gateway:8000",
    )
    assert failed is False


@pytest.mark.asyncio
async def test_worker_cancels_tracked_orders_at_configured_cancel_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pop tracked orders and invoke HTTP DELETE cancellations at cancel_ratio."""
    simulator = MarketSimulator(
        tickers=["TEST"],
        base_prices={"TEST": 100.0},
        min_order_sizes={"TEST": Decimal(1)},
        max_order_sizes={"TEST": Decimal(10)},
        cancel_ratio=0.5,
        num_workers=1,
        num_producers=1,
    )
    session = MagicMock()
    session.post = MagicMock(
        side_effect=[
            _make_response_cm(200, {"id": "lim-1"}),
            _make_response_cm(200, {"id": "lim-2"}),
        ]
    )
    session.delete = MagicMock(return_value=_make_response_cm(200))

    # First two items submit (no tracked orders yet for #1, roll 0.9 >= 0.5
    # for #2); third item rolls 0.1 < 0.5 and cancels the most recent order (lim-2).
    rolls = iter([0.9, 0.1])
    monkeypatch.setattr(simulator_module.random, "random", lambda: next(rolls))

    limit_order = OrderRequest(
        user_id=uuid4(),
        ticker="TEST",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("99.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )
    for _ in range(3):
        await simulator.order_queue.put(limit_order)
    await simulator.order_queue.put(None)

    simulator.running = True
    await simulator._order_worker(
        0,
        lambda order, sess: simulator._send_order_http(
            order, sess, "http://gateway:8000"
        ),
        session,
        cancel_handler=lambda order_id, ticker, sess: simulator._cancel_order_http(
            order_id, ticker, sess, "http://gateway:8000"
        ),
    )

    assert session.post.call_count == 2
    session.delete.assert_called_once_with(
        "http://gateway:8000/v1/order-book/orders/lim-2",
        params={"ticker": "TEST"},
    )
    assert list(simulator._tracked_orders) == [("lim-1", "TEST")]
    assert simulator.stats.total_orders == 2
    assert simulator.stats.total_cancellations == 1


def test_default_volatility_separates_passive_and_aggressive_cross_rates() -> None:
    """Keep passive limit orders resting while aggressive limits cross on arrival."""
    rng_state = random.getstate()
    try:
        random.seed(42)
        tickers = list(DEFAULT_STOCK_PRICES)
        price_state = SharedPriceState(base_prices=DEFAULT_STOCK_PRICES)
        generator = RandomOrderGenerator(
            tickers=tickers,
            base_prices=DEFAULT_STOCK_PRICES,
            min_order_sizes={ticker: Decimal(1) for ticker in tickers},
            max_order_sizes={ticker: Decimal(100) for ticker in tickers},
            price_state=price_state,
        )
        books = {ticker: OrderBook(uuid4(), ticker) for ticker in tickers}

        passive_total = 0
        passive_matched = 0
        aggressive_total = 0
        aggressive_matched = 0

        for _ in range(5_000):
            order = generator._generate_single_order_randomly()
            mid_price = max(
                Decimal("0.01"),
                Decimal(f"{price_state.get_price(order.ticker):.2f}"),
            )
            fills = books[order.ticker].add_order(
                {
                    "id": uuid4(),
                    "user_id": order.user_id,
                    "order_type": order.type,
                    "side": order.side,
                    "price": order.price,
                    "quantity": order.quantity,
                    "time_in_force": order.time_in_force,
                    "client_order_id": order.client_order_id,
                }
            )
            if order.type == OrderType.LIMIT and order.price is not None:
                is_passive = (
                    order.side == OrderSide.BUY and order.price < mid_price
                ) or (order.side == OrderSide.SELL and order.price > mid_price)
                if is_passive:
                    passive_total += 1
                    passive_matched += int(bool(fills))
                else:
                    aggressive_total += 1
                    aggressive_matched += int(bool(fills))

        passive_cross_rate = passive_matched / passive_total
        aggressive_cross_rate = aggressive_matched / aggressive_total

        assert passive_total > 1_000
        assert aggressive_total > 300
        assert passive_cross_rate <= 0.15
        assert aggressive_cross_rate >= 0.60
    finally:
        random.setstate(rng_state)


@pytest.mark.asyncio
async def test_replay_cancellations_remove_majority_live_resting_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel mostly live resting orders when replaying through real OrderBooks."""
    rng_state = random.getstate()
    try:
        random.seed(42)
        tickers = list(DEFAULT_STOCK_PRICES)
        simulator = MarketSimulator(
            tickers=tickers,
            base_prices=DEFAULT_STOCK_PRICES,
            min_order_sizes={ticker: Decimal(1) for ticker in tickers},
            max_order_sizes={ticker: Decimal(100) for ticker in tickers},
            rate_mode="fixed",
            stats_interval=60.0,
            num_workers=1,
            num_producers=1,
            queue_size=1,
        )
        books = {ticker: OrderBook(uuid4(), ticker) for ticker in tickers}
        cancel_outcomes: list[bool] = []

        def handle_post(url: str, *, json: dict[str, object]) -> MagicMock:
            order_id = uuid4()
            ticker = str(json["ticker"])
            books[ticker].add_order(
                {
                    "id": order_id,
                    "user_id": json["user_id"],
                    "order_type": json["type"],
                    "side": json["side"],
                    "price": json["price"],
                    "quantity": json["quantity"],
                    "time_in_force": json["time_in_force"],
                    "client_order_id": json["client_order_id"],
                }
            )
            return _make_response_cm(200, {"id": str(order_id)})

        def handle_delete(url: str, *, params: dict[str, str]) -> MagicMock:
            order_id = url.rsplit("/", maxsplit=1)[-1]
            ticker = params["ticker"]
            cancel_outcomes.append(books[ticker].cancel_order(order_id))
            return _make_response_cm(200)

        session = MagicMock()
        session.post = MagicMock(side_effect=handle_post)
        session.delete = MagicMock(side_effect=handle_delete)

        async def finite_orders():
            producer = simulator.producers[0]
            for _ in range(4_000):
                yield producer._generate_single_order_randomly()

        monkeypatch.setattr(
            simulator.producers[0], "generate_orders_async", finite_orders
        )

        await simulator.run(
            lambda order, sess: simulator._send_order_http(
                order, sess, "http://gateway:8000"
            ),
            session,
            cancel_handler=lambda order_id, ticker, sess: simulator._cancel_order_http(
                order_id, ticker, sess, "http://gateway:8000"
            ),
        )

        assert len(cancel_outcomes) > 200
        effective_cancel_rate = sum(cancel_outcomes) / len(cancel_outcomes)
        assert effective_cancel_rate > 0.50
    finally:
        random.setstate(rng_state)


@pytest.mark.asyncio
async def test_run_with_http_wires_and_dispatches_delete_cancellations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise run_with_http end-to-end through health, POST, and DELETE."""
    rng_state = random.getstate()
    try:
        random.seed(42)
        simulator = MarketSimulator(
            tickers=["AAPL"],
            base_prices={"AAPL": 175.0},
            min_order_sizes={"AAPL": Decimal(1)},
            max_order_sizes={"AAPL": Decimal(10)},
            initial_orders_per_second=1_000,
            rate_mode="fixed",
            stats_interval=60.0,
            num_workers=1,
            num_producers=1,
            queue_size=16,
            cancel_ratio=0.5,
        )
        baseline_tasks = set(asyncio.all_tasks())
        posted_ids: set[str] = set()
        delete_calls: list[tuple[str, dict[str, str]]] = []
        delete_seen = asyncio.Event()
        post_counter = 0

        def handle_post(url: str, *, json: dict[str, object]) -> MagicMock:
            nonlocal post_counter
            post_counter += 1
            order_id = f"http-order-{post_counter}"
            posted_ids.add(order_id)
            return _make_response_cm(200, {"id": order_id})

        def handle_delete(url: str, *, params: dict[str, str]) -> MagicMock:
            delete_calls.append((url, params))
            delete_seen.set()
            return _make_response_cm(200)

        session = MagicMock()
        session.get = MagicMock(return_value=_make_response_cm(200))
        session.post = MagicMock(side_effect=handle_post)
        session.delete = MagicMock(side_effect=handle_delete)
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=None)

        monkeypatch.setattr(
            simulator,
            "_set_up_http_client_settings",
            MagicMock(return_value=(MagicMock(), MagicMock())),
        )
        monkeypatch.setattr(
            simulator_module.aiohttp,
            "ClientSession",
            MagicMock(return_value=session_context),
        )

        run_task = asyncio.create_task(simulator.run_with_http("http://gateway:8000"))
        await asyncio.wait_for(delete_seen.wait(), timeout=2.0)

        simulator.running = False
        while not simulator.order_queue.empty():
            simulator.order_queue.get_nowait()
            simulator.order_queue.task_done()
        await asyncio.wait_for(run_task, timeout=2.0)

        session.get.assert_called_once_with("http://gateway:8000/v1/health")
        assert session.post.call_count >= 1
        assert len(delete_calls) >= 1
        for url, params in delete_calls:
            prefix = "http://gateway:8000/v1/order-book/orders/"
            assert url.startswith(prefix)
            cancelled_id = url.removeprefix(prefix)
            assert cancelled_id in posted_ids
            assert params == {"ticker": "AAPL"}
        assert not simulator.running
        assert set(asyncio.all_tasks()) == baseline_tasks
    finally:
        random.setstate(rng_state)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"price_volatility": -0.01}, "price_volatility"),
        ({"price_volatility": float("nan")}, "price_volatility"),
        ({"price_volatility": float("inf")}, "price_volatility"),
        ({"price_volatility": float("-inf")}, "price_volatility"),
        ({"mean_reversion_speed": -0.1}, "mean_reversion_speed"),
        ({"mean_reversion_speed": 1.1}, "mean_reversion_speed"),
        ({"mean_reversion_speed": float("nan")}, "mean_reversion_speed"),
        ({"mean_reversion_speed": float("inf")}, "mean_reversion_speed"),
        ({"min_price_multiplier": 0.0}, "min_price_multiplier"),
        ({"min_price_multiplier": -0.5}, "min_price_multiplier"),
        (
            {"min_price_multiplier": 1.3, "max_price_multiplier": 1.2},
            "min_price_multiplier",
        ),
        ({"min_price_multiplier": float("nan")}, "min_price_multiplier"),
        ({"max_price_multiplier": float("nan")}, "min_price_multiplier"),
        ({"max_price_multiplier": float("inf")}, "min_price_multiplier"),
        (
            {
                "min_price_multiplier": float("inf"),
                "max_price_multiplier": float("inf"),
            },
            "min_price_multiplier",
        ),
    ],
)
def test_shared_price_state_rejects_invalid_arguments(
    kwargs: dict[str, float],
    match: str,
) -> None:
    """Reject out-of-range, NaN, and infinite SharedPriceState parameters."""
    with pytest.raises(ValueError, match=match):
        SharedPriceState(base_prices={"AAPL": 175.0}, **kwargs)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"orders_per_second": 0.0}, "orders_per_second"),
        ({"orders_per_second": -10.0}, "orders_per_second"),
        ({"orders_per_second": float("nan")}, "orders_per_second"),
        ({"orders_per_second": float("inf")}, "orders_per_second"),
        ({"orders_per_second": float("-inf")}, "orders_per_second"),
        ({"market_order_ratio": -0.1}, "market_order_ratio"),
        ({"market_order_ratio": 1.1}, "market_order_ratio"),
        ({"market_order_ratio": float("nan")}, "market_order_ratio"),
        ({"market_order_ratio": float("inf")}, "market_order_ratio"),
        ({"aggressive_limit_ratio": -0.1}, "aggressive_limit_ratio"),
        ({"aggressive_limit_ratio": 1.1}, "aggressive_limit_ratio"),
        ({"aggressive_limit_ratio": float("nan")}, "aggressive_limit_ratio"),
        ({"aggressive_limit_ratio": float("inf")}, "aggressive_limit_ratio"),
        ({"max_spread_ticks": 0}, "max_spread_ticks"),
        ({"max_spread_ticks": -2}, "max_spread_ticks"),
    ],
)
def test_random_order_generator_rejects_invalid_arguments(
    kwargs: dict[str, Any],
    match: str,
) -> None:
    """Reject out-of-range, NaN, and infinite RandomOrderGenerator arguments."""
    with pytest.raises(ValueError, match=match):
        RandomOrderGenerator(
            tickers=["AAPL"],
            base_prices={"AAPL": 175.0},
            min_order_sizes={"AAPL": Decimal(1)},
            max_order_sizes={"AAPL": Decimal(10)},
            **kwargs,
        )


@pytest.mark.parametrize(
    "invalid_rate",
    [0.0, -5.0, float("nan"), float("inf"), float("-inf")],
)
def test_orders_per_second_setter_validates_rate(invalid_rate: float) -> None:
    """Reject non-positive, NaN, and infinite rates in orders_per_second setter."""
    generator = RandomOrderGenerator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
        orders_per_second=50.0,
    )

    with pytest.raises(ValueError, match="orders_per_second"):
        generator.orders_per_second = invalid_rate
    assert generator.orders_per_second == 50.0

    generator.orders_per_second = 200.0
    assert generator.orders_per_second == 200.0
    assert generator._sleep_time == pytest.approx(0.005)


def test_generate_next_price_returns_quantised_mid_when_side_is_none() -> None:
    """Return quantised fair mid-price directly when side is omitted."""
    price_state = SharedPriceState(
        base_prices={"AAPL": 175.126, "PENNY": 0.001},
        price_volatility=0.0,
        mean_reversion_speed=0.0,
    )
    generator = RandomOrderGenerator(
        tickers=["AAPL", "PENNY"],
        base_prices={"AAPL": 175.126, "PENNY": 0.001},
        min_order_sizes={"AAPL": Decimal(1), "PENNY": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10), "PENNY": Decimal(10)},
        price_state=price_state,
    )

    assert generator._generate_next_price("AAPL") == Decimal("175.13")
    assert generator._generate_next_price("PENNY") == Decimal("0.01")


@pytest.mark.asyncio
async def test_track_submitted_order_ignores_malformed_and_missing_id_payloads() -> (
    None
):
    """Ignore invalid JSON responses and payloads without a valid string id."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
    )

    bad_json_response = MagicMock()
    bad_json_response.json = AsyncMock(side_effect=ValueError("invalid json"))
    await simulator._track_submitted_order(bad_json_response, "AAPL")

    for payload in ({}, {"id": ""}, {"id": 123}, ["order-1"]):
        response = MagicMock()
        response.json = AsyncMock(return_value=payload)
        await simulator._track_submitted_order(response, "AAPL")

    assert list(simulator._tracked_orders) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientPayloadError("truncated body"),
        TimeoutError("response body read timed out"),
    ],
)
async def test_send_order_http_returns_true_when_tracking_json_read_fails(
    exc: Exception,
) -> None:
    """Return True without tracking when reading an HTTP 200 JSON body fails."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
    )
    response_cm = _make_response_cm(200)
    response_cm.__aenter__.return_value.json = AsyncMock(side_effect=exc)
    session = MagicMock()
    session.post = MagicMock(return_value=response_cm)

    passive_buy = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
    )

    accepted = await simulator._send_order_http(passive_buy, session, "http://gw:8000")

    assert accepted is True
    assert list(simulator._tracked_orders) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("passive_side", "aggressive_side", "order_price", "shifted_mid"),
    [
        (OrderSide.BUY, OrderSide.SELL, Decimal("174.95"), 170.0),
        (OrderSide.SELL, OrderSide.BUY, Decimal("175.05"), 180.0),
    ],
)
async def test_generation_time_passive_classification_survives_mid_drift(
    monkeypatch: pytest.MonkeyPatch,
    passive_side: OrderSide,
    aggressive_side: OrderSide,
    order_price: Decimal,
    shifted_mid: float,
) -> None:
    """Preserve generation-time passive tracking even if mid moves in queue."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
        cancel_ratio=0.0,
        num_workers=1,
        num_producers=1,
        queue_size=10,
    )
    passive_order = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=passive_side,
        price=order_price,
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="passive-order-1",
    )
    aggressive_order = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=aggressive_side,
        price=order_price,
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="aggressive-order-1",
    )

    async def two_orders():
        yield passive_order
        yield aggressive_order

    producer = simulator.producers[0]
    monkeypatch.setattr(producer, "generate_orders_async", two_orders)

    simulator.running = True
    await simulator._run_producer(producer)
    await simulator.order_queue.put(None)

    # Move mid far enough to flip live-mid classification for both queued orders.
    simulator.price_state.prices["AAPL"] = shifted_mid
    assert simulator._is_passive_limit_order(passive_order) is False
    assert simulator._is_passive_limit_order(aggressive_order) is True

    session = MagicMock()
    session.post = MagicMock(
        side_effect=[
            _make_response_cm(200, {"id": "gw-passive-id"}),
            _make_response_cm(200, {"id": "gw-aggressive-id"}),
        ]
    )

    await simulator._order_worker(
        0,
        lambda order, sess: simulator._send_order_http(order, sess, "http://gw:8000"),
        session,
    )

    assert list(simulator._tracked_orders) == [("gw-passive-id", "AAPL")]
    assert not simulator._order_passive_flags


@pytest.mark.asyncio
async def test_order_passive_flags_fifo_eviction_falls_back_to_live_mid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Evict oldest passive flags FIFO and fall back cleanly on cache miss."""
    simulator = MarketSimulator(
        tickers=["AAPL"],
        base_prices={"AAPL": 175.0},
        min_order_sizes={"AAPL": Decimal(1)},
        max_order_sizes={"AAPL": Decimal(10)},
        cancel_ratio=0.0,
        num_workers=1,
        num_producers=1,
        queue_size=10,
    )
    simulator._max_passive_flags = 2

    evicted_now_passive = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.SELL,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="cid-1",
    )
    evicted_now_aggressive = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="cid-2",
    )
    retained_passive = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="cid-3",
    )
    retained_aggressive = OrderRequest(
        user_id=uuid4(),
        ticker="AAPL",
        type=OrderType.LIMIT,
        side=OrderSide.SELL,
        price=Decimal("174.95"),
        quantity=Decimal(5),
        time_in_force="DAY",
        client_order_id="cid-4",
    )

    async def four_orders():
        for order in (
            evicted_now_passive,
            evicted_now_aggressive,
            retained_passive,
            retained_aggressive,
        ):
            yield order

    producer = simulator.producers[0]
    monkeypatch.setattr(producer, "generate_orders_async", four_orders)

    simulator.running = True
    await simulator._run_producer(producer)

    # FIFO cap of 2 evicts cid-1 and cid-2, retaining only cid-3 and cid-4.
    assert list(simulator._order_passive_flags.items()) == [
        ("cid-3", True),
        ("cid-4", False),
    ]

    # Shift mid downward so live-mid classification flips for all four orders.
    simulator.price_state.prices["AAPL"] = 174.0

    fallback_cids: list[str | None] = []
    original_is_passive = simulator._is_passive_limit_order

    def spy_is_passive(order: OrderRequest) -> bool:
        fallback_cids.append(order.client_order_id)
        return original_is_passive(order)

    monkeypatch.setattr(simulator, "_is_passive_limit_order", spy_is_passive)

    session = MagicMock()
    session.post = MagicMock(
        side_effect=[
            _make_response_cm(200, {"id": "gw-1"}),
            _make_response_cm(200, {"id": "gw-2"}),
            _make_response_cm(200, {"id": "gw-3"}),
            _make_response_cm(200, {"id": "gw-4"}),
        ]
    )

    for order in (
        evicted_now_passive,
        evicted_now_aggressive,
        retained_passive,
        retained_aggressive,
    ):
        assert await simulator._send_order_http(order, session, "http://gw:8000")

    assert fallback_cids == ["cid-1", "cid-2"]
    assert list(simulator._tracked_orders) == [
        ("gw-1", "AAPL"),
        ("gw-3", "AAPL"),
    ]
    assert not simulator._order_passive_flags
