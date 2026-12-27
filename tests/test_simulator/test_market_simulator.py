import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from order_book_simulator.common.models import OrderSide, OrderType
from order_book_simulator.simulator import (
    market_simulator as simulator_module,
)
from order_book_simulator.simulator import (
    market_simulator_stats as stats_module,
)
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
    """Track total counts and evict expired rolling window samples."""
    timestamps = iter([100.0, 102.0, 107.0])
    monkeypatch.setattr(stats_module.time, "time", lambda: next(timestamps))
    stats = MarketSimulatorStats(window_size=5.0)

    assert stats.total_orders == 0
    assert stats.get_current_rate() == 0.0

    for _ in range(10):
        stats.record_order()
    assert stats.total_orders == 10
    assert stats.get_current_rate() == pytest.approx(5.0)

    # Advancing past the 5s window evicts the initial t=100.0 sample.
    for _ in range(25):
        stats.record_order()
    assert stats.total_orders == 35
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
        assert producer._last_prices is simulator.price_state.prices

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
