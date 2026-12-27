import asyncio
import collections
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from decimal import InvalidOperation
from typing import Any, cast
from uuid import UUID

import aiokafka.errors as kafka_errors
import orjson
from aiokafka import (
    AIOKafkaConsumer,
    AIOKafkaProducer,
    ConsumerRebalanceListener,
    ConsumerRecord,
    TopicPartition,
)
from aiokafka.consumer.group_coordinator import GroupCoordinator
from aiokafka.protocol.commit import OffsetCommitRequest
from aiokafka.structs import OffsetAndMetadata
from aiokafka.util import commit_structure_validate
from redis.asyncio import Redis

from order_book_simulator.common.cache import order_book_cache
from order_book_simulator.common.events import (
    DEFAULT_USER_ID,
    MARKET_DATA_EVENT_SCHEMA_VERSION,
    MAX_REJECTION_REASON_LENGTH,
    MAX_TICKER_LENGTH,
    EventValidationError,
    validate_market_data_event,
    validate_order_event,
    validate_schema_version,
)
from order_book_simulator.common.models import (
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from order_book_simulator.market_data.analytics import MarketDataAnalytics
from order_book_simulator.matching.matching_engine import (
    FencedWriteError,
    MatchingEngine,
)
from order_book_simulator.matching.order_book import OrderRejectionError
from order_book_simulator.multicast.multicast_publisher import MulticastPublisher

logger = logging.getLogger(__name__)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_REPLAY_REBALANCE_ATTEMPTS = 3
MAX_COMMIT_ATTEMPTS = 10
CACHE_SYNC_DRAIN_TIMEOUT_SECONDS = 5.0
ASSIGNMENT_WAIT_TIMEOUT_SECONDS = 2.0

# Exceptions that indicate the Kafka message cannot be parsed or does
# not match the consumer envelope contract. These are skipped with
# structured context because retrying the same bytes will not help.
MALFORMED_MESSAGE_ERRORS = (
    orjson.JSONDecodeError,
    InvalidOperation,
    KeyError,
    ValueError,
    TypeError,
)


class _OrderRebalanceListener(ConsumerRebalanceListener):
    """Track Kafka partition revocations and assignments for safe replay."""

    def __init__(self, order_consumer: OrderConsumer) -> None:
        self._order_consumer = order_consumer

    # aiokafka's abstract stub has no return annotation, but
    # GroupCoordinator._on_join_prepare explicitly awaits coroutine callbacks.
    async def on_partitions_revoked(self, revoked: Any) -> None:  # pyrefly: ignore[bad-override]
        """Clear stale state and drain active work on revocation."""
        self._order_consumer._handle_partitions_revoked(revoked)
        await self._order_consumer._drain_active_work()

    def on_partitions_assigned(self, assigned: Any) -> None:
        """Mark replay required so assigned partitions rebuild before live work."""
        self._order_consumer._handle_partitions_assigned(assigned)


class OrderConsumer:
    """Processes incoming orders from Kafka and routes them to the matching engine."""

    def __init__(
        self,
        matching_engine: MatchingEngine,
        bootstrap_servers: str | None = None,
        topic: str = "orders",
        group_id: str = "matching-engine",
        max_retries: int = 5,
        retry_delay: int = 5,
        session_timeout_ms: int = 10000,
        heartbeat_interval_ms: int = 1000,
        on_ready: Callable[[], Awaitable[Any]] | None = None,
        cache_sync_drain_timeout_seconds: float = CACHE_SYNC_DRAIN_TIMEOUT_SECONDS,
        assignment_wait_timeout_seconds: float = ASSIGNMENT_WAIT_TIMEOUT_SECONDS,
    ):
        """
        Creates a new order consumer.

        Args:
            matching_engine: The matching engine instance to process orders.
            bootstrap_servers: Kafka bootstrap servers string. Defaults to
                ``KAFKA_BOOTSTRAP_SERVERS`` or ``kafka:9092``.
            topic: Kafka topic to consume from.
            group_id: Consumer group ID.
            max_retries: Maximum number of connection attempts.
            retry_delay: Delay between connection attempts in seconds.
            session_timeout_ms: Kafka session timeout in milliseconds.
            heartbeat_interval_ms: Kafka heartbeat interval in milliseconds.
            on_ready: Optional async hook invoked once startup replay completes
                and before live consumption begins.
            cache_sync_drain_timeout_seconds: Maximum seconds to wait for
                in-flight matching or cache sync work to drain on revocation.
            assignment_wait_timeout_seconds: Maximum seconds to wait for
                bounded ``getmany`` / assignment polls during replay.
        """
        if assignment_wait_timeout_seconds <= 0:
            raise ValueError("assignment_wait_timeout_seconds must be positive")
        self.consumer: AIOKafkaConsumer | None = None
        self.matching_engine = matching_engine
        self.bootstrap_servers = bootstrap_servers or os.getenv(
            "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"
        )
        self.topic = topic
        self.group_id = group_id
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.session_timeout_ms = session_timeout_ms
        self.heartbeat_interval_ms = heartbeat_interval_ms
        self.on_ready = on_ready
        self.cache_sync_drain_timeout_seconds = cache_sync_drain_timeout_seconds
        self.assignment_wait_timeout_seconds = assignment_wait_timeout_seconds
        self._rebalance_generation: int = 0
        self._replayed_generation: int = -1
        self._epoch_generation: int = -1
        self._ownership_epoch: int | None = None
        self._assignment_ready: bool = True
        self._assignment_event: asyncio.Event = asyncio.Event()
        self._assignment_event.set()
        self._active_work_idle: asyncio.Event = asyncio.Event()
        self._active_work_idle.set()
        self._active_work_task: asyncio.Task[Any] | None = None
        self._active_commit_task: asyncio.Task[Any] | None = None
        self._revoked_commit_tasks: set[asyncio.Task[Any]] = set()

    def _get_group_fence_key(self) -> str:
        """Return the fallback group-level Redis fencing key."""
        return f"matcher:fence:group:{self.group_id}"

    def _inspect_coordinator_generation(self) -> tuple[bool, int | None]:
        """Inspect Kafka's coordinator generation attribute if present.

        Returns:
            A ``(has_generation_attr, positive_generation)`` pair. When a
            coordinator exposes ``generation`` or ``generation_id`` with a
            non-positive or non-integer value (e.g. ``-1`` after
            ``reset_generation()``), returns ``(True, None)`` so callers fail
            closed instead of falling back to Redis ``INCR``.
        """
        if self.consumer is None:
            return False, None
        coordinator = getattr(self.consumer, "_coordinator", None)
        if coordinator is None:
            return False, None
        for attr in ("generation", "generation_id"):
            if hasattr(coordinator, attr):
                value = getattr(coordinator, attr)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return True, value
                return True, None
        return False, None

    def _is_coordinator_rejoin_pending(self) -> bool:
        """Return True if Kafka's coordinator reports a pending group rejoin."""
        if self.consumer is None:
            return False
        coordinator = getattr(self.consumer, "_coordinator", None)
        if coordinator is None:
            return False
        rejoin_pending = getattr(coordinator, "rejoin_needed_or_pending", None)
        if callable(rejoin_pending) and bool(rejoin_pending()):
            return True
        need_rejoin = getattr(coordinator, "need_rejoin", None)
        if callable(need_rejoin):
            subscription_state = getattr(
                self.consumer, "_subscription", None
            ) or getattr(coordinator, "_subscription", None)
            active_sub = (
                getattr(subscription_state, "subscription", None)
                if subscription_state is not None
                else None
            )
            if active_sub is not None and bool(need_rejoin(active_sub)):
                return True
        return False

    def _set_engine_ownership_epoch(self, epoch: int | None) -> None:
        """Propagate the active fencing epoch to the matching engine."""
        self._ownership_epoch = epoch
        setter = getattr(self.matching_engine, "set_ownership_epoch", None)
        if callable(setter):
            setter(epoch)
        elif epoch is None:
            clear_tokens = getattr(self.matching_engine, "clear_fence_tokens", None)
            if callable(clear_tokens):
                clear_tokens()

    async def _ensure_assignment_epoch(self, target_generation: int) -> int | None:
        """Establish one fencing epoch for target_generation without lazy INCR.

        Prefers Kafka's cluster-monotonic coordinator generation directly when
        available. Fails closed when a coordinator exposes an invalidated
        generation (``<= 0``) without falling back to Redis ``INCR``. Only uses
        the group-level Redis fallback strictly once per local assignment
        generation for test doubles without an attached coordinator.

        Args:
            target_generation: Local rebalance generation that must remain
                active while establishing the epoch.

        Returns:
            The active positive fencing epoch, or None if ownership was lost.
        """
        if not self._is_generation_active(target_generation):
            return None
        has_coord_generation, coord_generation = self._inspect_coordinator_generation()
        if has_coord_generation:
            if coord_generation is None:
                return None
            self._epoch_generation = target_generation
            self._set_engine_ownership_epoch(coord_generation)
            return coord_generation
        if (
            self._epoch_generation == target_generation
            and self._ownership_epoch is not None
        ):
            return self._ownership_epoch
        token = await order_book_cache.acquire_fence_token(self._get_group_fence_key())
        if not self._is_generation_active(target_generation):
            return None
        self._epoch_generation = target_generation
        self._set_engine_ownership_epoch(token)
        return token

    def _reset_engine_state(self) -> None:
        """Clear in-memory order books and the active Redis fencing epoch."""
        self.matching_engine.order_books.clear()
        self._epoch_generation = -1
        self._set_engine_ownership_epoch(None)

    def _cancel_active_commit(self) -> None:
        """Cancel any in-flight Kafka offset commit task on revocation."""
        commit_task = self._active_commit_task
        if commit_task is not None and not commit_task.done():
            self._revoked_commit_tasks.add(commit_task)
            commit_task.cancel()

    def _can_commit_bound_to_coordinator(self, coordinator: Any) -> bool:
        """Return True when consumer has a real aiokafka GroupCoordinator."""
        if self.consumer is None or not isinstance(coordinator, GroupCoordinator):
            return False
        subscription_state = getattr(self.consumer, "_subscription", None) or getattr(
            coordinator, "_subscription", None
        )
        if subscription_state is None:
            return False
        return (
            hasattr(coordinator, "group_id")
            and hasattr(coordinator, "generation")
            and hasattr(coordinator, "member_id")
            and hasattr(coordinator, "_commit_lock")
            and callable(getattr(coordinator, "ensure_coordinator_known", None))
            and callable(getattr(coordinator, "_send_req", None))
        )

    async def _send_bound_offset_commit(
        self,
        coordinator: GroupCoordinator,
        captured_coord_gen: int,
        captured_member_id: str,
        resolved_offsets: dict[TopicPartition, OffsetAndMetadata],
        topics_payload: list[tuple[str, list[tuple[int, int, str]]]],
    ) -> None:
        """Send one OffsetCommitRequest bound to a captured group identity.

        Args:
            coordinator: Real aiokafka group coordinator.
            captured_coord_gen: Positive Kafka coordinator generation captured
                before starting the commit.
            captured_member_id: Non-empty Kafka consumer member ID captured
                before starting the commit.
            resolved_offsets: Partition-to-offset metadata mapping being
                committed.
            topics_payload: Pre-grouped OffsetCommitRequest topic payload.

        Raises:
            aiokafka.errors.KafkaError: On broker or per-partition commit
                errors matching GroupCoordinator._do_commit_offsets semantics.
        """
        request = OffsetCommitRequest(
            coordinator.group_id,
            captured_coord_gen,
            captured_member_id,
            OffsetCommitRequest.DEFAULT_RETENTION_TIME,
            topics_payload,
        )
        response = await coordinator._send_req(request)

        errored: dict[TopicPartition, Exception] = {}
        unauthorized_topics: set[str] = set()
        for topic, partitions in response.topics:
            for partition, error_code in partitions:
                tp = TopicPartition(topic, partition)
                error_type = kafka_errors.for_code(error_code)
                if error_type is kafka_errors.NoError:
                    logger.debug(
                        "Committed offset %s for partition %s",
                        resolved_offsets.get(tp),
                        tp,
                    )
                elif error_type is kafka_errors.GroupAuthorizationFailedError:
                    errored[tp] = error_type(coordinator.group_id)
                elif error_type is kafka_errors.TopicAuthorizationFailedError:
                    unauthorized_topics.add(topic)
                elif error_type in (
                    kafka_errors.OffsetMetadataTooLargeError,
                    kafka_errors.InvalidCommitOffsetSizeError,
                    kafka_errors.GroupLoadInProgressError,
                ):
                    errored[tp] = error_type()
                elif error_type in (
                    kafka_errors.GroupCoordinatorNotAvailableError,
                    kafka_errors.NotCoordinatorForGroupError,
                    kafka_errors.RequestTimedOutError,
                ):
                    coordinator.coordinator_dead()
                    errored[tp] = error_type()
                elif error_type in (
                    kafka_errors.UnknownMemberIdError,
                    kafka_errors.IllegalGenerationError,
                    kafka_errors.RebalanceInProgressError,
                ):
                    error = error_type(coordinator.group_id)
                    same_identity = (
                        coordinator.generation == captured_coord_gen
                        and coordinator.member_id == captured_member_id
                    )
                    if same_identity:
                        if error_type is kafka_errors.RebalanceInProgressError:
                            coordinator.request_rejoin()
                        else:
                            coordinator.reset_generation()
                    errored[tp] = error
                else:
                    errored[tp] = error_type()

        if errored:
            raise next(iter(errored.values()))
        if unauthorized_topics:
            raise kafka_errors.TopicAuthorizationFailedError(unauthorized_topics)

    async def _commit_offsets_bound(
        self,
        coordinator: GroupCoordinator,
        target_generation: int,
        offsets: dict[TopicPartition, int] | None = None,
    ) -> bool:
        """Commit offsets directly through coordinator bound to one identity.

        Avoids aiokafka's shielded retry loop reading mutable generation and
        member_id after heartbeat invalidation (which would emit an unfenced
        OffsetCommitRequest with generation=-1 and member_id='').

        Args:
            coordinator: Real aiokafka group coordinator.
            target_generation: Local rebalance generation that must remain
                active across all retry attempts.
            offsets: Optional explicit partition-to-offset mapping.

        Returns:
            True if the commit succeeded while ownership and coordinator
            identity remained unchanged, or False if ownership was lost.
        """
        if self.consumer is None or not self._is_generation_active(target_generation):
            return False

        captured_coord_gen = coordinator.generation
        captured_member_id = coordinator.member_id
        if (
            not isinstance(captured_coord_gen, int)
            or isinstance(captured_coord_gen, bool)
            or captured_coord_gen <= 0
            or not isinstance(captured_member_id, str)
            or captured_member_id == ""
        ):
            return False

        subscription_state = getattr(self.consumer, "_subscription", None) or getattr(
            coordinator, "_subscription", None
        )
        subscription = (
            getattr(subscription_state, "subscription", None)
            if subscription_state is not None
            else None
        )
        if subscription is None:
            raise kafka_errors.IllegalStateError("Not subscribed to any topics")
        assignment = subscription.assignment
        if assignment is None:
            raise kafka_errors.IllegalStateError("No partitions assigned")

        if offsets is None:
            resolved_offsets: dict[TopicPartition, OffsetAndMetadata] = (
                assignment.all_consumed_offsets()
            )
        else:
            resolved_offsets = commit_structure_validate(
                cast(
                    dict[TopicPartition, int | tuple[int, str] | OffsetAndMetadata],
                    offsets,
                )
            )
            for tp in resolved_offsets:
                if tp not in assignment.tps:
                    raise kafka_errors.IllegalStateError(
                        f"Partition {tp} is not assigned"
                    )

        def _still_owns_commit_identity() -> bool:
            return (
                self._is_generation_active(target_generation)
                and coordinator.generation == captured_coord_gen
                and coordinator.member_id == captured_member_id
            )

        if not resolved_offsets:
            return _still_owns_commit_identity()

        offset_data: dict[str, list[tuple[int, int, str]]] = collections.defaultdict(
            list
        )
        for tp, offset_meta in resolved_offsets.items():
            offset_data[tp.topic].append(
                (tp.partition, offset_meta.offset, offset_meta.metadata)
            )
        topics_payload = list(offset_data.items())

        retry_backoff_seconds = getattr(coordinator, "_retry_backoff_ms", 100) / 1000
        for attempt in range(1, MAX_COMMIT_ATTEMPTS + 1):
            if not _still_owns_commit_identity():
                return False
            try:
                await coordinator.ensure_coordinator_known()
                if not _still_owns_commit_identity():
                    return False
                async with coordinator._commit_lock:
                    if not _still_owns_commit_identity():
                        return False
                    await self._send_bound_offset_commit(
                        coordinator,
                        captured_coord_gen,
                        captured_member_id,
                        resolved_offsets,
                        topics_payload,
                    )
            except (
                kafka_errors.UnknownMemberIdError,
                kafka_errors.IllegalGenerationError,
                kafka_errors.RebalanceInProgressError,
                kafka_errors.CommitFailedError,
            ):
                return False
            except kafka_errors.KafkaError as err:
                if not _still_owns_commit_identity():
                    return False
                if not getattr(err, "retriable", False) or (
                    attempt == MAX_COMMIT_ATTEMPTS
                ):
                    raise
                await asyncio.sleep(retry_backoff_seconds)
            else:
                return _still_owns_commit_identity()

        return False

    async def _commit_in_generation(
        self,
        target_generation: int,
        offsets: dict[TopicPartition, int] | None = None,
    ) -> bool:
        """Commit Kafka offsets only while target_generation remains active.

        Tracks the in-flight commit inside ``_active_work_idle`` and
        ``_active_commit_task`` so partition revocation cancels and drains any
        retriable commit backoff before Kafka joins a newer generation. When
        backed by a real aiokafka ``GroupCoordinator``, binds every commit
        request strictly to the captured ``(generation, member_id)`` instead of
        delegating to aiokafka's shielded retry loop.

        Args:
            target_generation: Local rebalance generation that must remain
                active before and after committing.
            offsets: Optional explicit partition-to-offset mapping. When None,
                commits the consumer's current consumed offsets.

        Returns:
            True if the commit completed while ``target_generation`` remained
            active, or False if ownership was lost or the commit was cancelled
            by local partition revocation.
        """
        if self.consumer is None or not self._is_generation_active(target_generation):
            return False

        current_task = asyncio.current_task()
        owns_active_work = (
            self._active_work_idle.is_set()
            or self._active_work_task is not current_task
        )
        if owns_active_work:
            self._active_work_idle.clear()
            self._active_work_task = current_task

        coordinator = getattr(self.consumer, "_coordinator", None)
        bound_commit = isinstance(
            coordinator, GroupCoordinator
        ) and self._can_commit_bound_to_coordinator(coordinator)
        if bound_commit and isinstance(coordinator, GroupCoordinator):
            commit_coro: Coroutine[Any, Any, Any] = self._commit_offsets_bound(
                coordinator,
                target_generation,
                offsets,
            )
        else:
            commit_coro = (
                self.consumer.commit(offsets)
                if offsets is not None
                else self.consumer.commit()
            )
        commit_task: asyncio.Task[Any] = asyncio.create_task(commit_coro)
        self._active_commit_task = commit_task
        try:
            commit_result = await commit_task
        except (
            kafka_errors.UnknownMemberIdError,
            kafka_errors.IllegalGenerationError,
            kafka_errors.RebalanceInProgressError,
            kafka_errors.CommitFailedError,
        ):
            return False
        except asyncio.CancelledError:
            revoked = commit_task in self._revoked_commit_tasks
            if not commit_task.done():
                commit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await commit_task
            outer_cancelled = current_task is not None and current_task.cancelling() > 0
            if revoked and not outer_cancelled:
                return False
            raise
        finally:
            self._revoked_commit_tasks.discard(commit_task)
            if self._active_commit_task is commit_task:
                self._active_commit_task = None
            if owns_active_work:
                self._active_work_task = None
                self._active_work_idle.set()

        if bound_commit:
            return bool(commit_result) and self._is_generation_active(target_generation)
        return self._is_generation_active(target_generation)

    async def _drain_active_work(self) -> None:
        """Wait briefly for in-flight cache sync or live message work to end."""
        if self._active_work_idle.is_set():
            return
        if asyncio.current_task() in (
            self._active_work_task,
            self._active_commit_task,
        ):
            return
        try:
            await asyncio.wait_for(
                self._active_work_idle.wait(),
                timeout=self.cache_sync_drain_timeout_seconds,
            )
        except TimeoutError:
            logger.warning(
                "Timed out waiting for in-flight matching work to drain during "
                "partition revocation; Redis fencing tokens will reject late "
                "writes."
            )

    def _is_reassignment_in_progress(self) -> bool:
        """Return True while aiokafka reports an unfinished group rebalance."""
        if self.consumer is None:
            return False
        subscription = getattr(self.consumer, "_subscription", None)
        if subscription is None:
            return False
        return bool(getattr(subscription, "reassignment_in_progress", False))

    def _is_assignment_ready(self) -> bool:
        """Return True when partition assignment completed and is not revoking."""
        if not self._assignment_ready or self._is_reassignment_in_progress():
            return False
        has_coord_generation, coord_generation = self._inspect_coordinator_generation()
        if has_coord_generation and coord_generation is None:
            return False
        return not self._is_coordinator_rejoin_pending()

    def _is_generation_active(self, expected_generation: int) -> bool:
        """Return True when expected_generation is current and assigned."""
        if (
            self._rebalance_generation != expected_generation
            or not self._is_assignment_ready()
        ):
            return False
        has_coord_generation, coord_generation = self._inspect_coordinator_generation()
        return not (
            has_coord_generation
            and self._ownership_epoch is not None
            and coord_generation != self._ownership_epoch
        )

    def _handle_partitions_revoked(self, revoked: Any) -> None:
        """Reset in-memory order books when Kafka revokes assigned partitions."""
        self._assignment_ready = False
        self._assignment_event.clear()
        self._rebalance_generation += 1
        self._epoch_generation = -1
        self._set_engine_ownership_epoch(None)
        self._cancel_active_commit()
        if revoked:
            revoked_sorted = sorted(revoked, key=lambda tp: (tp.topic, tp.partition))
            logger.info(
                f"Partitions revoked during rebalance: {revoked_sorted}. "
                "Clearing in-memory order books pending replay."
            )
            self._reset_engine_state()

    def _handle_partitions_assigned(self, assigned: Any) -> None:
        """Require committed-offset replay after a Kafka partition assignment."""
        assigned_sorted = sorted(assigned, key=lambda tp: (tp.topic, tp.partition))
        self._rebalance_generation += 1
        self._epoch_generation = -1
        self._set_engine_ownership_epoch(None)
        self._assignment_ready = bool(assigned_sorted)
        if self._assignment_ready:
            self._assignment_event.set()
        else:
            self._assignment_event.clear()
        logger.info(
            f"Partitions assigned: {assigned_sorted}. "
            "Committed-offset replay required before live processing."
        )

    @staticmethod
    async def _has_cached_delta_sequences() -> bool:
        """Return True if Redis already holds any delta_seq:* watermark."""
        redis_client = order_book_cache.redis
        if hasattr(redis_client, "scan_iter"):
            async for _ in redis_client.scan_iter(match="delta_seq:*", count=100):
                return True
            return False
        keys = await redis_client.keys("delta_seq:*")
        return bool(keys)

    @staticmethod
    def _decode_message_payload(value: bytes) -> dict[str, Any]:
        """Decode a Kafka payload into a JSON object.

        Args:
            value: The raw Kafka message value.

        Returns:
            The decoded JSON object.

        Raises:
            TypeError: If the payload is not a JSON object.
        """
        order_data = orjson.loads(value)
        if not isinstance(order_data, dict):
            raise TypeError("Kafka message payload must be a JSON object")
        return order_data

    @staticmethod
    def _require_string(order_data: dict[str, Any], field: str) -> str:
        """Return a required non-empty string field from a Kafka message.

        Args:
            order_data: The decoded Kafka message.
            field: The field name to read.

        Returns:
            The validated string value.

        Raises:
            KeyError: If the field is missing.
            TypeError: If the field is not a non-empty string.
        """
        value = order_data[field]
        if not isinstance(value, str) or not value:
            raise TypeError(f"{field} must be a non-empty string")
        if "\x00" in value:
            raise ValueError(f"{field} must not contain NUL bytes")
        return value

    @staticmethod
    def _validate_uuid(value: str, field: str) -> None:
        """Validate that a string field contains a UUID.

        Args:
            value: The candidate UUID string.
            field: The source field name used in error messages.

        Raises:
            ValueError: If the value is not a UUID.
        """
        try:
            UUID(value)
        except ValueError as exc:
            raise ValueError(f"{field} must be a UUID") from exc

    @staticmethod
    def _require_ticker(order_data: dict[str, Any]) -> str:
        """Return a required ticker string bounded by stock.ticker VARCHAR(20)."""
        ticker = OrderConsumer._require_string(order_data, "ticker")
        if len(ticker) > MAX_TICKER_LENGTH:
            raise ValueError(f"ticker exceeds maximum length of {MAX_TICKER_LENGTH}")
        return ticker

    def _validate_order_message(self, order_data: dict[str, Any]) -> datetime:
        """Validate an order message before handing it to the engine.

        Delegates envelope validation to ``validate_order_event`` so field
        parsing and schema checks happen once on the hot path, while keeping
        matching-domain validation in the matching engine so rejections
        propagate as ``OrderRejectionError``.

        Args:
            order_data: The decoded order message.

        Returns:
            The parsed gateway timestamp used for latency logging.
        """
        for field in ("id", "stock_id"):
            raw_value = order_data.get(field)
            if raw_value is not None and not isinstance(raw_value, str):
                raise TypeError(f"{field} must be a non-empty string")
        raw_user_id = order_data.get("user_id")
        if raw_user_id is not None and not isinstance(raw_user_id, str):
            raise TypeError("user_id must be a non-empty UUID string")
        validate_order_event(order_data)
        return datetime.fromisoformat(order_data["gateway_received_at"])

    def _validate_cancel_message(self, order_data: dict[str, Any]) -> None:
        """Validate a cancellation message before handing it to the engine.

        Args:
            order_data: The decoded cancellation message.
        """
        validate_schema_version(order_data)
        self._validate_uuid(self._require_string(order_data, "order_id"), "order_id")
        self._validate_uuid(self._require_string(order_data, "stock_id"), "stock_id")
        self._require_ticker(order_data)
        raw_cancelled_at = order_data.get("cancelled_at")
        if raw_cancelled_at is not None:
            if not isinstance(raw_cancelled_at, str) or not raw_cancelled_at:
                raise TypeError("cancelled_at must be a non-empty ISO timestamp string")
            parsed = datetime.fromisoformat(raw_cancelled_at)
            if parsed.tzinfo is None:
                raise ValueError("cancelled_at must include a timezone")

    async def _process_message(
        self,
        message: ConsumerRecord,
        *,
        publish: bool = True,
        should_continue: Callable[[], bool] | None = None,
    ) -> None:
        """Process a single message from Kafka.

        Malformed or unknown messages are logged with full context and
        skipped. Unexpected errors propagate so the consumer crashes
        rather than processing bad state silently.

        Args:
            message: The message received from Kafka.
            publish: Whether downstream side effects should be emitted.
                Set to False during startup replay up to committed offsets.
            should_continue: Optional ownership check forwarded to the
                matching engine during live processing.
        """
        order_id: str | None = None
        message_type: str | None = None
        order_data: dict[str, Any] = {}
        gateway_time: datetime | None = None
        try:
            if message.value is None:
                return
            order_data = self._decode_message_payload(message.value)

            message_type = self._require_string(order_data, "type")
            match message_type:
                case "health_check":
                    return
                case "cancel":
                    order_id = self._require_string(order_data, "order_id")
                    self._validate_cancel_message(order_data)
                case "order":
                    order_id = self._require_string(order_data, "id")
                    gateway_time = self._validate_order_message(order_data)
                case _:
                    raise ValueError(f"Unknown message type: {message_type!r}")
        except MALFORMED_MESSAGE_ERRORS as e:
            self._log_skipped_message(message, e, order_id)
            return

        if message_type == "cancel":
            # Ensure a deterministic cancel timestamp from the Kafka record
            # when the producer omitted cancelled_at.
            if (
                order_data.get("cancelled_at") is None
                and message.timestamp is not None
                and message.timestamp >= 0
            ):
                order_data["cancelled_at"] = (
                    EPOCH + timedelta(milliseconds=message.timestamp)
                ).isoformat()
            if publish:
                logger.info(f"Processing cancellation: {order_id=}")
                if should_continue is not None:
                    result = await self.matching_engine.cancel_order(
                        order_data,
                        should_continue=should_continue,
                    )
                else:
                    result = await self.matching_engine.cancel_order(order_data)
                logger.info(f"Cancelled order {order_id=}: {result}")
            else:
                await self.matching_engine.cancel_order(order_data, publish=False)
            return

        if message_type == "order":
            if gateway_time is None:
                raise RuntimeError("Order message was parsed without gateway time.")
            if not publish:
                try:
                    await self.matching_engine.process_order(order_data, publish=False)
                except OrderRejectionError as exc:
                    self._log_rejected_order(message, exc, order_id)
                return

            # Track the latency for live orders.
            kafka_latency = (datetime.now(UTC) - gateway_time).total_seconds() * 1000
            logger.info(
                f"Processing order: {order_id=}, kafka_latency={kafka_latency:.2f}ms"
            )

            start_process = datetime.now(UTC)
            try:
                if should_continue is not None:
                    await self.matching_engine.process_order(
                        order_data,
                        should_continue=should_continue,
                    )
                else:
                    await self.matching_engine.process_order(order_data)
            except OrderRejectionError as exc:
                if should_continue is not None and not should_continue():
                    raise FencedWriteError(
                        "Partition ownership lost before publishing rejected order"
                    ) from exc
                self._log_rejected_order(message, exc, order_id)
                await self._publish_rejected_order(order_data, exc, gateway_time)
                return
            process_time = (datetime.now(UTC) - start_process).total_seconds() * 1000
            total_latency = (datetime.now(UTC) - gateway_time).total_seconds() * 1000
            logger.info(
                f"Order processed: {order_id=}, "
                f"matching_time={process_time:.2f}ms, "
                f"total_latency={total_latency:.2f}ms"
            )

    def _build_rejected_order_event(
        self,
        order_data: dict[str, Any],
        rejection_reason: str,
        event_time: datetime,
    ) -> dict[str, Any] | None:
        """Build and validate a REJECTED market-data event for DB persistence.

        Returns None if the rejected order envelope lacks valid required DB
        fields or has values outside PostgreSQL NUMERIC(20, 8) bounds.
        """
        raw_user_id = order_data.get("user_id")
        user_id_str = (
            str(raw_user_id) if raw_user_id is not None else str(DEFAULT_USER_ID)
        )
        raw_side = order_data.get("side")
        side_str = raw_side.value if isinstance(raw_side, OrderSide) else raw_side
        raw_type = order_data.get("order_type")
        type_str = raw_type.value if isinstance(raw_type, OrderType) else raw_type
        raw_tif = order_data.get("time_in_force")
        tif_str = raw_tif.value if isinstance(raw_tif, TimeInForce) else raw_tif
        raw_price = order_data.get("price")
        price_str = str(raw_price) if raw_price is not None else None
        raw_quantity = order_data.get("quantity")
        quantity_str = str(raw_quantity) if raw_quantity is not None else None
        timestamp_iso = event_time.isoformat()
        sanitised_reason = rejection_reason.replace("\x00", "")[
            :MAX_REJECTION_REASON_LENGTH
        ]

        sequence_number = 0
        order_books = getattr(self.matching_engine, "order_books", None)
        if isinstance(order_books, dict):
            try:
                stock_uuid = UUID(str(order_data["stock_id"]))
            except KeyError, ValueError, TypeError:
                return None
            existing_book = order_books.get(stock_uuid)
            if existing_book is not None:
                sequence_number = existing_book.delta_buffer.current_sequence

        event: dict[str, Any] = {
            "schema_version": MARKET_DATA_EVENT_SCHEMA_VERSION,
            "stock_id": str(order_data.get("stock_id", "")),
            "ticker": order_data.get("ticker"),
            "timestamp": timestamp_iso,
            "sequence_number": sequence_number,
            "trades": [],
            "order_updates": [
                {
                    "id": str(order_data.get("id", "")),
                    "user_id": user_id_str,
                    "stock_id": str(order_data.get("stock_id", "")),
                    "type": type_str,
                    "side": side_str,
                    "status": OrderStatus.REJECTED.value,
                    "price": price_str,
                    "quantity": quantity_str,
                    "filled_quantity": "0",
                    "total_fee": "0",
                    "time_in_force": tif_str,
                    "client_order_id": order_data.get("client_order_id"),
                    "rejection_reason": sanitised_reason,
                    "created_at": timestamp_iso,
                    "updated_at": timestamp_iso,
                }
            ],
        }
        try:
            return validate_market_data_event(event)
        except EventValidationError as exc:
            logger.warning(
                "Skipping REJECTED order persistence for unpersistable "
                f"order envelope: order_id={order_data.get('id')!r}, error={exc}"
            )
            return None

    async def _publish_rejected_order(
        self,
        order_data: dict[str, Any],
        error: OrderRejectionError,
        event_time: datetime,
    ) -> None:
        """Emit a REJECTED order-update market-data event before commit."""
        producer = getattr(self.matching_engine, "producer", None)
        if producer is None or not hasattr(producer, "send_and_wait"):
            return
        event = self._build_rejected_order_event(order_data, str(error), event_time)
        if event is None:
            return
        stock_key = UUID(event["stock_id"]).bytes
        await producer.send_and_wait("market-data", orjson.dumps(event), key=stock_key)

    def _log_rejected_order(
        self,
        message: ConsumerRecord,
        error: OrderRejectionError,
        order_id: str | None,
    ) -> None:
        """Log a domain-rejected order with Kafka coordinates before committing."""
        logger.warning(
            "Rejecting domain-invalid Kafka order: "
            f"error={error!s}, "
            f"topic={message.topic}, "
            f"partition={message.partition}, "
            f"offset={message.offset}, "
            f"order_id={order_id!r}"
        )

    def _log_skipped_message(
        self,
        message: ConsumerRecord,
        error: Exception,
        order_id: str | None,
    ) -> None:
        """
        Logs a malformed Kafka message with the full context needed
        to debug or replay it.

        Args:
            message: The Kafka message that failed to process.
            error: The recoverable exception raised while processing.
            order_id: The parsed order ID if available, else None.
        """
        # Truncate the payload to keep log lines bounded; replace bad
        # bytes so a broken UTF-8 payload still logs cleanly.
        payload_repr = (
            message.value[:500].decode("utf-8", errors="replace")
            if message.value
            else None
        )
        key_repr = (
            message.key.decode("utf-8", errors="replace") if message.key else None
        )
        logger.error(
            "Skipping malformed Kafka message: "
            f"error_type={type(error).__name__}, "
            f"error={error!s}, "
            f"topic={message.topic}, "
            f"partition={message.partition}, "
            f"offset={message.offset}, "
            f"key={key_repr!r}, "
            f"order_id={order_id!r}, "
            f"payload={payload_repr!r}"
        )

    async def _replay_committed_orders(self) -> None:
        """Rebuild in-memory order books by replaying committed Kafka offsets.

        Reads each assigned partition from its earliest available offset up to
        its last committed offset with downstream publishing suppressed, seeks
        back to the committed offset, and syncs rebuilt snapshots and delta
        buffers to Redis before live consumption resumes.

        Raises:
            RuntimeError: If no partitions are assigned after startup polls,
                committed offsets are missing while Redis already holds
                delta_seq:* watermarks, the orders topic is truncated past
                offset 0, replay stalls before reaching a committed offset, or
                rebalances fail to stabilise within the retry limit.
        """
        if self.consumer is None:
            self._replayed_generation = self._rebalance_generation
            return

        required_methods = (
            "assignment",
            "committed",
            "beginning_offsets",
            "seek",
            "getmany",
        )
        if not all(hasattr(self.consumer, method) for method in required_methods):
            self._replayed_generation = self._rebalance_generation
            return

        for attempt in range(1, MAX_REPLAY_REBALANCE_ATTEMPTS + 1):
            partitions = sorted(
                self.consumer.assignment(),
                key=lambda tp: (tp.topic, tp.partition),
            )
            # If assignment has not settled yet (including while aiokafka is
            # mid-rebalance and assignment() still exposes revoked partitions),
            # wait briefly until assignment completes. Rewind any records
            # prefetched during assignment so fresh partitions never lose their
            # first batch.
            if not partitions or not self._is_assignment_ready():
                deadline = time.monotonic() + self.assignment_wait_timeout_seconds
                for _ in range(5):
                    if (
                        partitions
                        and not self._assignment_ready
                        and not self._is_reassignment_in_progress()
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            await asyncio.wait_for(
                                self._assignment_event.wait(),
                                timeout=min(0.05, remaining),
                            )
                        except TimeoutError:
                            pass
                        partitions = sorted(
                            self.consumer.assignment(),
                            key=lambda tp: (tp.topic, tp.partition),
                        )
                    if partitions and self._is_assignment_ready():
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    poll_timeout_ms = min(200, max(1, int(remaining * 1000)))
                    try:
                        prefetched = await asyncio.wait_for(
                            self.consumer.getmany(timeout_ms=poll_timeout_ms),
                            timeout=remaining,
                        )
                    except TimeoutError:
                        partitions = sorted(
                            self.consumer.assignment(),
                            key=lambda tp: (tp.topic, tp.partition),
                        )
                        break
                    current_assignment = self.consumer.assignment()
                    if not self._is_reassignment_in_progress():
                        for tp, records in prefetched.items():
                            if records and tp in current_assignment:
                                self.consumer.seek(tp, records[0].offset)
                    partitions = sorted(
                        current_assignment,
                        key=lambda tp: (tp.topic, tp.partition),
                    )
                    if partitions and self._is_assignment_ready():
                        break
            if not self._is_assignment_ready():
                logger.info(
                    "Kafka partition assignment not ready for replay "
                    f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                    "retrying."
                )
                self._reset_engine_state()
                continue
            if not partitions:
                raise RuntimeError(
                    "OrderConsumer started with no assigned partitions; "
                    "refusing to process without replay"
                )

            # Capture the rebalance generation after assignment has settled so
            # delayed initial assignment does not force a duplicate replay.
            target_generation = self._rebalance_generation

            beginning_offsets = await self.consumer.beginning_offsets(partitions)
            committed_by_tp: dict[TopicPartition, int | None] = {}
            for tp in partitions:
                committed_by_tp[tp] = await self.consumer.committed(tp)

            if not self._is_generation_active(target_generation):
                logger.info(
                    "Kafka rebalance detected while loading offsets for replay "
                    f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                    "restarting replay."
                )
                self._reset_engine_state()
                continue

            for tp in partitions:
                beginning_offset = beginning_offsets.get(tp, 0)
                if beginning_offset > 0:
                    committed_offset = committed_by_tp[tp]
                    raise RuntimeError(
                        "Cannot rebuild order books from truncated orders topic: "
                        f"topic={tp.topic}, partition={tp.partition}, "
                        f"beginning_offset={beginning_offset}, "
                        f"committed_offset={committed_offset}"
                    )

            missing_committed_partitions = [
                tp for tp, offset in committed_by_tp.items() if offset is None
            ]
            if missing_committed_partitions:
                has_cached_seqs = await self._has_cached_delta_sequences()
                if has_cached_seqs:
                    raise RuntimeError(
                        "OrderConsumer found no committed Kafka offsets while Redis "
                        "already holds delta_seq:* watermarks; refusing to reprocess "
                        "history as live traffic."
                    )
                if hasattr(self.consumer, "commit"):
                    baseline_offsets = dict.fromkeys(missing_committed_partitions, 0)
                    committed = await self._commit_in_generation(
                        target_generation,
                        baseline_offsets,
                    )
                    if not committed:
                        logger.info(
                            "Kafka rebalance detected during baseline offset commit "
                            f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                            "restarting replay."
                        )
                        self._reset_engine_state()
                        continue

            self._active_work_idle.clear()
            self._active_work_task = asyncio.current_task()
            try:
                epoch = await self._ensure_assignment_epoch(target_generation)
            finally:
                self._active_work_task = None
                self._active_work_idle.set()
            if epoch is None or not self._is_generation_active(target_generation):
                logger.info(
                    "Kafka rebalance detected while establishing fencing epoch "
                    f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                    "restarting replay."
                )
                self._reset_engine_state()
                continue

            replay_targets: list[tuple[TopicPartition, int, int]] = []
            for tp in partitions:
                committed_offset = committed_by_tp[tp]
                if committed_offset is None or committed_offset == 0:
                    continue
                replay_targets.append((tp, 0, committed_offset))

            if not replay_targets:
                if not self._is_generation_active(target_generation):
                    self._reset_engine_state()
                    continue
                self._replayed_generation = target_generation
                return

            replayed_count = 0
            rebalance_interrupted = False
            replay_poll_ms = min(
                1000, max(1, int(self.assignment_wait_timeout_seconds * 1000))
            )
            for tp, start_offset, target_offset in replay_targets:
                if not self._is_generation_active(target_generation):
                    rebalance_interrupted = True
                    break
                self.consumer.seek(tp, start_offset)
                next_offset = start_offset
                empty_polls = 0
                while next_offset < target_offset:
                    try:
                        batches = await asyncio.wait_for(
                            self.consumer.getmany(tp, timeout_ms=replay_poll_ms),
                            timeout=self.assignment_wait_timeout_seconds,
                        )
                    except TimeoutError:
                        if not self._is_generation_active(target_generation):
                            rebalance_interrupted = True
                            break
                        batches = {}
                    if not self._is_generation_active(target_generation):
                        rebalance_interrupted = True
                        break
                    records = batches.get(tp, [])
                    if not records:
                        if hasattr(self.consumer, "position"):
                            current_pos = await self.consumer.position(tp)
                            if not self._is_generation_active(target_generation):
                                rebalance_interrupted = True
                                break
                            if current_pos >= target_offset:
                                break
                        empty_polls += 1
                        if empty_polls >= 5:
                            raise RuntimeError(
                                "Startup replay stalled before reaching committed "
                                f"offset: topic={tp.topic}, "
                                f"partition={tp.partition}, "
                                f"next_offset={next_offset}, "
                                f"target_offset={target_offset}"
                            )
                        continue

                    empty_polls = 0
                    for record in records:
                        if not self._is_generation_active(target_generation):
                            rebalance_interrupted = True
                            break
                        if record.offset >= target_offset:
                            next_offset = target_offset
                            break
                        await self._process_message(record, publish=False)
                        if not self._is_generation_active(target_generation):
                            rebalance_interrupted = True
                            break
                        replayed_count += 1
                        next_offset = record.offset + 1
                    if rebalance_interrupted:
                        break

                if rebalance_interrupted:
                    break

                # Restore exact fetch cursor so live consumption begins at the
                # first uncommitted offset without dropping or double-replaying.
                self.consumer.seek(tp, target_offset)

            if rebalance_interrupted or not self._is_generation_active(
                target_generation
            ):
                logger.info(
                    "Kafka rebalance detected during replay "
                    f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                    "restarting replay."
                )
                self._reset_engine_state()
                continue

            self._active_work_idle.clear()
            self._active_work_task = asyncio.current_task()
            try:
                synced = await self.matching_engine.sync_state_to_cache(
                    should_continue=(
                        lambda expected_generation=target_generation: (
                            self._is_generation_active(expected_generation)
                        )
                    )
                )
            finally:
                self._active_work_task = None
                self._active_work_idle.set()
            if not self._is_generation_active(target_generation):
                logger.info(
                    "Kafka rebalance detected during replay cache sync "
                    f"(attempt {attempt}/{MAX_REPLAY_REBALANCE_ATTEMPTS}); "
                    "restarting replay."
                )
                self._reset_engine_state()
                continue
            if synced is False:
                self._reset_engine_state()
                raise FencedWriteError(
                    "Replay cache sync was fenced out by a newer Redis owner "
                    "without local partition revocation."
                )

            self._replayed_generation = target_generation
            logger.info(
                f"Replayed {replayed_count} committed order messages across "
                f"{len(replay_targets)} partition(s) and synced Redis cache."
            )
            return

        self._reset_engine_state()
        raise RuntimeError(
            "OrderConsumer replay failed to stabilise after "
            f"{MAX_REPLAY_REBALANCE_ATTEMPTS} rebalance attempts."
        )

    async def start(self) -> None:
        """Starts consuming order messages with retry logic."""
        self.consumer = AIOKafkaConsumer(
            self.topic,
            bootstrap_servers=self.bootstrap_servers,
            group_id=self.group_id,
            session_timeout_ms=self.session_timeout_ms,
            heartbeat_interval_ms=self.heartbeat_interval_ms,
            # Disable auto-commit so offsets only advance after a
            # message is handled (or deliberately skipped). Prevents
            # silent data loss when processing raises.
            enable_auto_commit=False,
            # Read from offset 0 when a fresh group has no committed offset
            # so early orders published during stack startup are not dropped.
            auto_offset_reset="earliest",
        )
        if hasattr(self.consumer, "subscribe"):
            self._assignment_ready = False
            self._assignment_event.clear()
            self.consumer.subscribe(
                [self.topic],
                listener=_OrderRebalanceListener(self),
            )

        for attempt in range(self.max_retries):
            try:
                await self.consumer.start()
                logger.info(
                    f"Successfully connected to Kafka at {self.bootstrap_servers}"
                )
                break
            except Exception as e:
                if attempt == self.max_retries - 1:
                    logger.error(
                        f"Failed to connect to Kafka after {self.max_retries} "
                        f"attempts: {e!s}"
                    )
                    raise
                logger.warning(
                    "Failed to connect to Kafka (attempt "
                    f"{attempt + 1}/{self.max_retries}). "
                    f"Retrying in {self.retry_delay} seconds..."
                )
                await asyncio.sleep(self.retry_delay)

        try:
            await self._replay_committed_orders()
            if (
                self._replayed_generation != self._rebalance_generation
                or not self._is_assignment_ready()
            ):
                self._reset_engine_state()
                await self._replay_committed_orders()
            if (
                self._replayed_generation != self._rebalance_generation
                or not self._is_assignment_ready()
            ):
                raise RuntimeError(
                    "OrderConsumer assignment changed before startup readiness."
                )
            if self.on_ready is not None:
                await self.on_ready()
            async for message in self.consumer:
                if (
                    self._replayed_generation != self._rebalance_generation
                    or not self._is_assignment_ready()
                ):
                    if hasattr(self.consumer, "seek") and self._is_assignment_ready():
                        self.consumer.seek(
                            TopicPartition(message.topic, message.partition),
                            message.offset,
                        )
                    self._reset_engine_state()
                    await self._replay_committed_orders()
                    continue
                captured_generation = self._rebalance_generation
                should_continue = lambda expected_generation=captured_generation: (
                    self._is_generation_active(expected_generation)
                )
                fenced_during_rebalance = False
                committed = False
                self._active_work_idle.clear()
                self._active_work_task = asyncio.current_task()
                try:
                    try:
                        await self._process_message(
                            message,
                            should_continue=should_continue,
                        )
                    except FencedWriteError:
                        if not self._is_generation_active(captured_generation):
                            fenced_during_rebalance = True
                        else:
                            raise

                    if not fenced_during_rebalance and self._is_generation_active(
                        captured_generation
                    ):
                        # Commit only after _process_message returns while
                        # ownership remains valid. Keep _active_work_idle
                        # cleared until commit completes or is cancelled by
                        # revocation so retries cannot cross generations.
                        committed = await self._commit_in_generation(
                            captured_generation
                        )
                finally:
                    self._active_work_task = None
                    self._active_work_idle.set()

                if fenced_during_rebalance or not committed:
                    self._reset_engine_state()
                    await self._replay_committed_orders()
                    continue
        except Exception as e:
            logger.error(f"Error consuming messages: {e!s}")
            raise
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Stops the Kafka consumer."""
        if self.consumer:
            await self.consumer.stop()
            self.consumer = None


async def _run_cleanup(label: str, action: Callable[[], Awaitable[Any]]) -> None:
    """Run one shutdown step without masking earlier errors or later teardowns."""
    try:
        await action()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Error during consumer shutdown ({label}): {exc}")


async def main() -> None:
    """Run the matching engine consumer service."""
    redis_client: Redis | None = None
    producer: AIOKafkaProducer | None = None
    producer_started = False
    multicast_publisher: MulticastPublisher | None = None
    consumer: OrderConsumer | None = None

    try:
        # Create Redis client for analytics.
        redis_client = Redis.from_url(
            os.getenv("REDIS_URL", "redis://redis:6379/0"), decode_responses=True
        )
        analytics = MarketDataAnalytics(redis_client)

        bootstrap_servers = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
        # Create Kafka producer for publishing market data.
        producer = AIOKafkaProducer(bootstrap_servers=bootstrap_servers)
        await producer.start()
        producer_started = True

        # Create the matching engine with Kafka producer and analytics and a
        # multicast publisher for delta messages.
        multicast_publisher = MulticastPublisher(group="239.1.1.1", port=5555)
        matching_engine = MatchingEngine(
            kafka_producer=producer,
            analytics=analytics,
            multicast_publisher=multicast_publisher,
        )

        async def _start_multicast_heartbeats() -> None:
            if multicast_publisher is not None:
                await multicast_publisher.start_heartbeat_task(interval_seconds=1.0)

        consumer = OrderConsumer(
            matching_engine=matching_engine,
            bootstrap_servers=bootstrap_servers,
            session_timeout_ms=10000,
            heartbeat_interval_ms=1000,
            on_ready=_start_multicast_heartbeats,
        )

        await consumer.start()
    except KeyboardInterrupt:
        logger.info("Shutting down consumer...")
    finally:
        if consumer is not None:
            await _run_cleanup("stopping Kafka order consumer", consumer.stop)
        if producer is not None and producer_started:
            await _run_cleanup("stopping Kafka market-data producer", producer.stop)
        if multicast_publisher is not None:
            await _run_cleanup("closing multicast publisher", multicast_publisher.close)
        if redis_client is not None:
            await _run_cleanup("closing analytics Redis client", redis_client.aclose)
        await _run_cleanup(
            "closing order book cache Redis client", order_book_cache.close
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
