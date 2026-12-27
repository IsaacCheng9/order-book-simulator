import time
from collections import deque


class MarketSimulatorStats:
    """Track market simulator order counts and rolling throughput rates.

    Maintains a rolling time window of cumulative order counts to compute
    orders per second within the single-process asyncio event loop.

    Attributes:
        window_size: Rolling window duration in seconds.
        order_count: Total number of processed orders.
        window_timestamps: Deque of timestamps in the current rolling window.
        window_counts: Deque of cumulative order counts in the rolling window.
    """

    def __init__(self, window_size: float = 5.0) -> None:
        """Initialise the order statistics tracker.

        Args:
            window_size: Rolling window duration in seconds.
        """
        self.order_count: int = 0
        self.window_size = window_size
        self.window_timestamps: deque[float] = deque()
        self.window_counts: deque[int] = deque()

    def record_order(self) -> None:
        """Record a processed order in the counter."""
        self.order_count += 1

    def get_current_rate(self) -> float:
        """Compute the order rate over the rolling window.

        Returns:
            Current order rate in orders per second.
        """
        current_time = time.time()
        self.window_timestamps.append(current_time)
        self.window_counts.append(self.order_count)

        while (
            len(self.window_timestamps) > 1
            and current_time - self.window_timestamps[0] > self.window_size
        ):
            self.window_timestamps.popleft()
            self.window_counts.popleft()

        if len(self.window_timestamps) > 1:
            window_elapsed = self.window_timestamps[-1] - self.window_timestamps[0]
            window_orders = self.window_counts[-1] - self.window_counts[0]
            return window_orders / window_elapsed if window_elapsed > 0 else 0.0
        return 0.0

    @property
    def total_orders(self) -> int:
        """Return the total number of orders processed."""
        return self.order_count
