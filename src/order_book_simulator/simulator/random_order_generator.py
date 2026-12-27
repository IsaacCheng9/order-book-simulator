import asyncio
import math
import random
import time
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from uuid import uuid4

from order_book_simulator.common.models import OrderRequest, OrderSide, OrderType

TICK_SIZE = Decimal("0.01")
MIN_PRICE = 0.01


class SharedPriceState:
    """Maintain a shared mean-reverting fair mid-price per ticker.

    Uses a discrete-time Ornstein-Uhlenbeck process so multiple order
    producers quote around one coherent market mid-price instead of diverging
    on independent random walks.
    """

    def __init__(
        self,
        base_prices: dict[str, float],
        price_volatility: float = 0.00005,
        mean_reversion_speed: float = 0.05,
        min_price_multiplier: float = 0.8,
        max_price_multiplier: float = 1.2,
    ) -> None:
        """Initialise shared price state for the configured tickers.

        Args:
            base_prices: Equilibrium anchor price for each ticker.
            price_volatility: Per-step Gaussian shock standard deviation as a
                fraction of the current price.
            mean_reversion_speed: Fraction of distance to the base price pulled
                back on each step, in [0.0, 1.0].
            min_price_multiplier: Lower clamp relative to each base price.
            max_price_multiplier: Upper clamp relative to each base price.

        Raises:
            ValueError: If volatility, mean reversion, or clamp ratios are
                invalid.
        """
        if not math.isfinite(price_volatility) or price_volatility < 0.0:
            raise ValueError("price_volatility must be finite and non-negative")
        if not 0.0 <= mean_reversion_speed <= 1.0:
            raise ValueError("mean_reversion_speed must be in [0.0, 1.0]")
        if (
            not math.isfinite(min_price_multiplier)
            or not math.isfinite(max_price_multiplier)
            or min_price_multiplier <= 0.0
            or min_price_multiplier > max_price_multiplier
        ):
            raise ValueError(
                "min_price_multiplier must be finite, positive, and <= "
                "max_price_multiplier"
            )

        self.base_prices = dict(base_prices)
        self.price_volatility = price_volatility
        self.mean_reversion_speed = mean_reversion_speed
        self.min_price_multiplier = min_price_multiplier
        self.max_price_multiplier = max_price_multiplier
        self.prices: dict[str, float] = {
            ticker: max(MIN_PRICE, price) for ticker, price in base_prices.items()
        }

    def get_price(self, ticker: str) -> float:
        """Return the current fair mid-price for a ticker.

        Args:
            ticker: Ticker symbol to look up.

        Returns:
            Current fair mid-price for the ticker.
        """
        return self.prices[ticker]

    def step(self, ticker: str) -> float:
        """Advance and return the mean-reverting fair price for a ticker.

        Args:
            ticker: Ticker symbol whose fair price should advance.

        Returns:
            Updated fair mid-price clamped within bounds and >= 0.01.
        """
        current_price = self.prices[ticker]
        base_price = self.base_prices[ticker]
        drift = self.mean_reversion_speed * (base_price - current_price)
        shock = random.gauss(0.0, self.price_volatility) * current_price
        new_price = current_price + drift + shock

        min_price = max(MIN_PRICE, base_price * self.min_price_multiplier)
        max_price = max(min_price, base_price * self.max_price_multiplier)
        new_price = max(min(new_price, max_price), min_price)
        self.prices[ticker] = new_price
        return new_price


class RandomOrderGenerator:
    """Generate random orders around a shared mean-reverting fair mid-price.

    Separates passive quotes (resting below mid for bids and above mid for
    asks) from aggressive limit orders that cross the spread and market orders.
    """

    def __init__(
        self,
        tickers: list[str],
        base_prices: dict[str, float],
        min_order_sizes: dict[str, Decimal],
        max_order_sizes: dict[str, Decimal],
        orders_per_second: float = 100.0,
        price_volatility: float = 0.00005,
        market_order_ratio: float = 0.3,
        mean_reversion_speed: float = 0.05,
        aggressive_limit_ratio: float = 0.2,
        max_spread_ticks: int = 10,
        price_state: SharedPriceState | None = None,
    ) -> None:
        """Initialise the order generator.

        Args:
            tickers: List of ticker symbols to generate orders for.
            base_prices: Equilibrium base prices keyed by ticker.
            min_order_sizes: Minimum whole-share quantity keyed by ticker.
            max_order_sizes: Maximum whole-share quantity keyed by ticker.
            orders_per_second: Target order generation rate.
            price_volatility: Per-step volatility for the fair price process.
            market_order_ratio: Fraction of orders submitted as market orders.
            mean_reversion_speed: Ornstein-Uhlenbeck pull toward base price.
            aggressive_limit_ratio: Fraction of limit orders that cross mid.
            max_spread_ticks: Maximum tick offset from mid for limit quotes.
            price_state: Optional shared price state across producers.

        Raises:
            ValueError: If rate, ratio, or spread parameters are out of range.
        """
        if not math.isfinite(orders_per_second) or orders_per_second <= 0.0:
            raise ValueError("orders_per_second must be finite and greater than zero")
        if not 0.0 <= market_order_ratio <= 1.0:
            raise ValueError("market_order_ratio must be in [0.0, 1.0]")
        if not 0.0 <= aggressive_limit_ratio <= 1.0:
            raise ValueError("aggressive_limit_ratio must be in [0.0, 1.0]")
        if max_spread_ticks < 1:
            raise ValueError("max_spread_ticks must be at least 1")

        self.tickers = tickers
        self.base_prices = base_prices
        self.min_order_sizes = min_order_sizes
        self.max_order_sizes = max_order_sizes
        self._orders_per_second = orders_per_second
        self._sleep_time = 1.0 / orders_per_second
        self.price_volatility = price_volatility
        self.market_order_ratio = market_order_ratio
        self.mean_reversion_speed = mean_reversion_speed
        self.aggressive_limit_ratio = aggressive_limit_ratio
        self.max_spread_ticks = max_spread_ticks
        self._order_counter = 0
        self.price_state = (
            price_state
            if price_state is not None
            else SharedPriceState(
                base_prices=base_prices,
                price_volatility=price_volatility,
                mean_reversion_speed=mean_reversion_speed,
            )
        )
        self._client_id = str(uuid4())

    @property
    def orders_per_second(self) -> float:
        return self._orders_per_second

    @orders_per_second.setter
    def orders_per_second(self, value: float) -> None:
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("orders_per_second must be finite and greater than zero")
        self._orders_per_second = value
        self._sleep_time = 1.0 / value

    def _generate_order_id(self) -> str:
        """Generate a unique client order ID for this generator instance.

        Returns:
            Client order ID in the format CLIENT_UUID_ORDER_NUM.
        """
        self._order_counter += 1
        return f"{self._client_id}_{self._order_counter}"

    def _generate_quantity(self, ticker: str) -> Decimal:
        """Generate a whole-share quantity for the given ticker.

        Args:
            ticker: Ticker symbol to generate a quantity for.

        Returns:
            Whole-share quantity within the configured ticker bounds.
        """
        min_size = self.min_order_sizes[ticker]
        max_size = self.max_order_sizes[ticker]
        # Share quantities must be whole numbers.
        quantity = random.randint(int(min_size), int(max_size))

        return Decimal(str(quantity))

    def _generate_next_price(
        self,
        ticker: str,
        side: OrderSide | None = None,
        *,
        aggressive: bool = False,
    ) -> Decimal:
        """Advance the shared fair price and return a limit quote price.

        Args:
            ticker: Ticker symbol to price.
            side: Optional order side used to offset quotes around mid.
            aggressive: When True, cross the spread instead of quoting
                passively.

        Returns:
            Quantised two-decimal quote price strictly >= 0.01.
        """
        fair_price = self.price_state.step(ticker)
        mid_price = max(TICK_SIZE, Decimal(f"{fair_price:.2f}"))
        if side is None:
            return mid_price

        spread_offset = TICK_SIZE * random.randint(1, self.max_spread_ticks)
        if side == OrderSide.BUY:
            # Passive buys rest below mid; aggressive buys cross above mid.
            quote = (
                mid_price + spread_offset if aggressive else mid_price - spread_offset
            )
        else:
            # Passive sells rest above mid; aggressive sells cross below mid.
            quote = (
                mid_price - spread_offset if aggressive else mid_price + spread_offset
            )

        return max(TICK_SIZE, quote)

    def _generate_single_order_randomly(self) -> OrderRequest:
        """Generate a single simulated order request.

        Returns:
            Randomly generated OrderRequest.
        """
        ticker = random.choice(self.tickers)
        side = random.choice([OrderSide.BUY, OrderSide.SELL])
        order_type = (
            OrderType.MARKET
            if random.random() < self.market_order_ratio
            else OrderType.LIMIT
        )

        # Generate price for limit orders only.
        if order_type == OrderType.MARKET:
            price = None
        else:
            is_aggressive = random.random() < self.aggressive_limit_ratio
            price = self._generate_next_price(
                ticker,
                side=side,
                aggressive=is_aggressive,
            )
        quantity = self._generate_quantity(ticker)

        return OrderRequest(
            user_id=uuid4(),
            ticker=ticker,
            type=order_type,
            side=side,
            price=price,
            quantity=quantity,
            time_in_force="DAY",
            client_order_id=self._generate_order_id(),
        )

    async def generate_orders_async(self) -> AsyncIterator[OrderRequest]:
        """Yield simulated orders asynchronously at the configured rate.

        Yields:
            Randomly generated OrderRequest instances.
        """
        while True:
            yield self._generate_single_order_randomly()
            await asyncio.sleep(self._sleep_time)

    def generate_orders(self) -> Iterator[OrderRequest]:
        """Yield simulated orders synchronously at the configured rate.

        Yields:
            Randomly generated OrderRequest instances.
        """
        while True:
            yield self._generate_single_order_randomly()
            time.sleep(self._sleep_time)
