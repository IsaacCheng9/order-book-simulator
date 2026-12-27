import time
from collections import deque


class MarketSimulatorStats:
    """Track market simulator action counts and rolling throughput rates.

    Maintains separate counters for submitted orders and cancellations alongside
    a rolling window of combined action counts for rate control within the
    single-process asyncio event loop.

    Attributes:
        window_size: Rolling window duration in seconds.
        order_count: Total number of submitted orders processed.
        cancellation_count: Total number of cancellations processed.
        window_timestamps: Deque of timestamps in the current rolling window.
        window_counts: Deque of cumulative action counts in the rolling window.
    """

    def __init__(self, window_size: float = 5.0) -> None:
        """Initialise the order statistics tracker.

        Args:
            window_size: Rolling window duration in seconds.
        """
        self.order_count: int = 0
        self.cancellation_count: int = 0
        self.window_size = window_size
        self.window_timestamps: deque[float] = deque()
        self.window_counts: deque[int] = deque()

    def record_order(self) -> None:
        """Record a submitted order in the counter."""
        self.order_count += 1

    def record_cancellation(self) -> None:
        """Record a processed cancellation in the counter."""
        self.cancellation_count += 1

    def get_current_rate(self) -> float:
        """Compute the combined action rate over the rolling window.

        Returns:
            Current throughput rate in actions (orders and cancellations) per
            second.
        """
        current_time = time.time()
        self.window_timestamps.append(current_time)
        self.window_counts.append(self.order_count + self.cancellation_count)

        while (
            len(self.window_timestamps) > 1
            and current_time - self.window_timestamps[0] > self.window_size
        ):
            self.window_timestamps.popleft()
            self.window_counts.popleft()

        if len(self.window_timestamps) > 1:
            window_elapsed = self.window_timestamps[-1] - self.window_timestamps[0]
            window_actions = self.window_counts[-1] - self.window_counts[0]
            return window_actions / window_elapsed if window_elapsed > 0 else 0.0
        return 0.0

    @property
    def total_orders(self) -> int:
        """Return the total number of submitted orders processed."""
        return self.order_count

    @property
    def total_cancellations(self) -> int:
        """Return the total number of cancellations processed."""
        return self.cancellation_count
