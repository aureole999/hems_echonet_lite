"""Resilient ECHONET Lite property polling for lossy Wi-Fi appliances.

Upstream ``pyhems.PropertyPoller`` sends a single UDP GET per poll cycle with a
60-second timeout, marks a device unavailable on the first missed response,
immediately backs off exponentially, and polls every due device on the same
millisecond. On 2.4 GHz Wi-Fi appliances with 802.11 Power Save (such as
Toshiba air conditioners), a single lost datagram both holds the per-node
request queue for 60 seconds and flaps entities unavailable for several
minutes.

This module wraps ``PropertyPoller`` with:

- short per-attempt timeouts with bounded UDP retries (releasing the per-node
  request queue between attempts so user SetC commands are not starved), while
  still accommodating slow devices based on observed EWMA latency;
- a consecutive-failure threshold before marking a device unavailable or
  starting exponential backoff;
- staggered scheduling across ticks and within ticks to avoid thundering-herd
  ARP/UDP bursts;
- immediate recovery on incoming frames from the device, and prompt re-polling
  when a node announces its instance list after reconnecting;
- extra startup multicast discovery probes and a shorter periodic discovery
  interval (5 minutes vs pyhems's 1 hour) so sleeping Wi-Fi devices that miss
  a startup multicast frame are not stuck undiscovered for an hour.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, override

from pyhems import (
    EOJ,
    DeviceManager,
    GetResponse,
    HemsClient,
    HemsFrameEvent,
    HemsInstanceListEvent,
    PropertyPoller,
    RuntimeEvent,
)
from pyhems.get_batch_policy import take_first_batch

from .platform import with_mixin

if TYPE_CHECKING:
    from pyhems.poller import _DeviceScheduleState

_LOGGER = logging.getLogger(__name__)

_BACKOFF_BASE = 2.0
_MAX_BACKOFF_EXPONENT = 10

# Per-attempt UDP timeout for normal-speed devices (seconds).
DEFAULT_ATTEMPT_TIMEOUT = 5.0
# Longer fallback timeout on the final attempt before any RTT has been observed,
# so legitimately slow devices are not timed out on their very first poll.
DEFAULT_FIRST_POLL_FINAL_TIMEOUT = 20.0
# Number of retries after the first timed-out attempt (3 total attempts/chunk).
DEFAULT_MAX_RETRIES = 2
# Pause between retries (seconds) so queued SetC commands can cut in and brief
# Wi-Fi/ARP glitches can clear.
DEFAULT_RETRY_DELAY = 0.5
# Consecutive failed poll cycles required before marking a device unavailable
# and starting exponential backoff.
DEFAULT_FAILURE_THRESHOLD = 3
# Upper bound for exponential backoff (seconds).
DEFAULT_MAX_INTERVAL = 300.0
# Delay between multiple devices that happen to become due on the same tick.
DEFAULT_INTRA_TICK_STAGGER = 0.5
# Extra startup multicast discovery delays (seconds after poller start).
# Complements pyhems's built-in t=0s and t=30s probes so Wi-Fi Power Save
# devices that miss unacknowledged multicast frames are still discovered
# within the first minute after Home Assistant starts.
DEFAULT_STARTUP_DISCOVERY_DELAYS: tuple[float, ...] = (5.0, 15.0, 45.0)
# Recurring multicast discovery interval (seconds). Shorter than pyhems's
# 1-hour default so devices that missed startup or power-cycled later are
# picked up promptly.
DEFAULT_DISCOVERY_INTERVAL = 300.0


class ResilientPollerMixin:
    """Mixin adding retry, threshold, stagger and activity-recovery to PropertyPoller."""

    def __init__(
        self,
        device_manager: DeviceManager,
        *,
        client: HemsClient | None = None,
        poll_interval: float = 60.0,
        awaiting_timeout: float | None = None,
        safety_factor: float = 2.5,
        max_interval: float = DEFAULT_MAX_INTERVAL,
        fast_poll_interval: float = 10.0,
        attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        stagger: bool = True,
        intra_tick_stagger: float = DEFAULT_INTRA_TICK_STAGGER,
        startup_discovery_delays: Sequence[float] = DEFAULT_STARTUP_DISCOVERY_DELAYS,
        discovery_interval: float | None = DEFAULT_DISCOVERY_INTERVAL,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the resilient poller."""
        super().__init__(  # type: ignore[call-arg]
            device_manager,
            poll_interval=poll_interval,
            awaiting_timeout=awaiting_timeout,
            safety_factor=safety_factor,
            max_interval=max_interval,
            fast_poll_interval=fast_poll_interval,
        )
        self._client = client
        self._attempt_timeout = max(0.05, float(attempt_timeout))
        self._max_retries = max(0, int(max_retries))
        self._retry_delay = max(0.0, float(retry_delay))
        self._failure_threshold = max(1, int(failure_threshold))
        self._stagger = bool(stagger)
        self._intra_tick_stagger = max(0.0, float(intra_tick_stagger))
        self._startup_discovery_delays = tuple(
            sorted(max(0.0, float(delay)) for delay in startup_discovery_delays)
        )
        self._discovery_interval = (
            None if discovery_interval is None else max(0.01, float(discovery_interval))
        )
        self._monotonic = monotonic
        self._unsubscribe_client: Callable[[], None] | None = None
        self._discovery_task: asyncio.Task[None] | None = None
        self._next_slot = 0
        self._assigned_slots: dict[str, int] = {}

    def start(self) -> None:
        """Subscribe to runtime events (if provided) and start polling/discovery."""
        if self._client is not None:
            if self._unsubscribe_client is None:
                self._unsubscribe_client = self._client.subscribe(
                    self._handle_runtime_event
                )
            if self._discovery_task is None and (
                self._startup_discovery_delays or self._discovery_interval is not None
            ):
                self._discovery_task = asyncio.get_running_loop().create_task(
                    self._discovery_loop(), name="pyhems_resilient_discovery"
                )
        super().start()  # type: ignore[misc]

    def stop(self) -> None:
        """Unsubscribe, cancel discovery, reset slots, and stop the poll loop."""
        if self._discovery_task is not None:
            self._discovery_task.cancel()
            self._discovery_task = None
        if self._unsubscribe_client is not None:
            self._unsubscribe_client()
            self._unsubscribe_client = None
        self._assigned_slots.clear()
        self._next_slot = 0
        super().stop()  # type: ignore[misc]

    async def _discovery_loop(self) -> None:
        """Send extra startup multicast probes and shorter periodic probes."""
        if self._client is None:
            return
        elapsed = 0.0
        probe_initial = getattr(self._client, "probe_initial_nodes", None)
        if callable(probe_initial):
            for delay in self._startup_discovery_delays:
                wait = delay - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)
                elapsed = max(elapsed, delay)
                try:
                    if probe_initial():
                        _LOGGER.debug(
                            "Sent startup ECHONET Lite discovery probe at +%.1fs",
                            elapsed,
                        )
                except Exception:
                    _LOGGER.exception("Error in startup ECHONET Lite discovery probe")

        if self._discovery_interval is None:
            return

        probe_nodes = getattr(self._client, "probe_nodes", None)
        if not callable(probe_nodes):
            return

        while True:
            await asyncio.sleep(self._discovery_interval)
            try:
                if probe_nodes():
                    _LOGGER.debug("Sent periodic ECHONET Lite discovery probe")
            except Exception:
                _LOGGER.exception("Error in periodic ECHONET Lite discovery probe")

    def _cleanup_stale(self) -> None:
        """Remove scheduling and slot state for devices no longer present."""
        super()._cleanup_stale()  # type: ignore[misc]
        self_: Any = self
        current = set(self_._device_manager.data)
        for device_key in list(self._assigned_slots):
            if device_key not in current:
                self._assigned_slots.pop(device_key, None)

    def _tick_tolerance(self) -> float:
        """Small margin so sleep jitter does not slip a device to the next tick."""
        self_: Any = self
        return min(0.5, float(self_._fast_poll_interval) * 0.1)

    def _normal_slots(self) -> int:
        """Return how many fast-poll ticks fit into one base poll interval."""
        if not self._stagger:
            return 1
        self_: Any = self
        return max(1, int(self_._poll_interval // self_._fast_poll_interval))

    def _assign_normal_slot(self, device_key: str) -> int:
        """Assign a round-robin tick slot to spread normal-tier devices."""
        slot = self._assigned_slots.get(device_key)
        if slot is not None:
            return slot
        slots = self._normal_slots()
        slot = self._next_slot % slots
        self._next_slot += 1
        self._assigned_slots[device_key] = slot
        return slot

    def _schedule_polls(self) -> None:
        """Start staggered poll cycles for devices that are due."""
        self_: Any = self
        now = self._monotonic()
        tolerance = self._tick_tolerance()
        due: list[tuple[str, bool, bool]] = []

        for device_key, node in self_._device_manager.data.items():
            if self_._is_polling(device_key):
                continue
            if not node.poll_epcs and not node.fast_poll_epcs:
                continue

            state: _DeviceScheduleState | None = self_._state.get(device_key)

            normal_due = False
            if node.poll_epcs and self_._device_manager.effective_poll_epcs(device_key):
                last_polled_at = state.last_polled_at if state is not None else None
                if last_polled_at is None:
                    slot = self._assign_normal_slot(device_key)
                    if slot == 0:
                        normal_due = True
                    else:
                        offset = slot * self_._fast_poll_interval
                        state = self_._get_state(device_key)
                        state.last_polled_at = now - self_._poll_interval + offset
                elif (
                    now - last_polled_at
                    >= self._effective_interval(device_key) - tolerance
                ):
                    normal_due = True

            fast_due = False
            if node.fast_poll_epcs and self_._device_manager.effective_fast_poll_epcs(
                device_key
            ):
                last_fast_polled_at = (
                    state.last_fast_polled_at if state is not None else None
                )
                if (
                    last_fast_polled_at is None
                    or now - last_fast_polled_at
                    >= self._effective_fast_interval(device_key) - tolerance
                ):
                    fast_due = True

            if normal_due or fast_due:
                due.append((device_key, fast_due, normal_due))

        if not due:
            return

        if len(due) > 1 and self._intra_tick_stagger > 0:
            step = min(
                self._intra_tick_stagger,
                (self_._fast_poll_interval * 0.5) / len(due),
            )
        else:
            step = 0.0

        for index, (device_key, fast_due, normal_due) in enumerate(due):
            self._fire_poll(
                device_key,
                fast=fast_due,
                normal=normal_due,
                start_delay=index * step,
            )

    def _fire_poll(
        self,
        device_key: str,
        *,
        fast: bool,
        normal: bool,
        start_delay: float = 0.0,
    ) -> None:
        """Spawn a poll cycle for ``device_key`` with an optional start delay."""
        self_: Any = self
        node = self_._device_manager.data.get(device_key)
        if node is None:
            return
        normal_epcs = (
            self_._device_manager.effective_poll_epcs(device_key)
            if normal
            else frozenset()
        )
        fast_epcs = (
            self_._device_manager.effective_fast_poll_epcs(device_key)
            if fast
            else frozenset()
        )
        epcs = normal_epcs | fast_epcs
        if not epcs:
            return

        state = self_._get_state(device_key)
        now = self._monotonic()
        if normal:
            state.last_polled_at = now
        if fast:
            state.last_fast_polled_at = now
        state.cycle_task = asyncio.get_running_loop().create_task(
            self._run_cycle(device_key, tuple(sorted(epcs)), start_delay=start_delay),
            name=f"pyhems_poll_{device_key}",
        )

    def _attempt_timeout_for(self, state: _DeviceScheduleState, attempt: int) -> float:
        """Compute the UDP timeout for one poll attempt."""
        self_: Any = self
        awaiting_timeout: float = self_._awaiting_timeout
        timeout = self._attempt_timeout
        if state.latency_ewma is not None:
            timeout = max(timeout, state.latency_ewma * 3.0)
        elif attempt == self._max_retries:
            timeout = max(
                timeout,
                min(awaiting_timeout, DEFAULT_FIRST_POLL_FINAL_TIMEOUT),
            )
        return min(awaiting_timeout, timeout)

    async def _poll_chunk_with_retries(
        self,
        device_key: str,
        chunk: tuple[int, ...],
        state: _DeviceScheduleState,
    ) -> GetResponse | None:
        """Poll one EPC chunk with short timeouts and bounded retries."""
        self_: Any = self
        awaiting_timeout: float = self_._awaiting_timeout
        total_attempts = self._max_retries + 1
        cycle_started = self._monotonic()

        for attempt in range(total_attempts):
            if device_key not in self_._device_manager.data:
                return None

            timeout = self._attempt_timeout_for(state, attempt)
            response: GetResponse | None = await self_._device_manager.poll_device(
                device_key, chunk, request_timeout=timeout
            )
            if response is not None:
                if attempt > 0:
                    _LOGGER.debug(
                        "Poll of %s succeeded on attempt %d/%d (latency=%.3fs)",
                        device_key,
                        attempt + 1,
                        total_attempts,
                        response.latency,
                    )
                return response

            next_attempt = attempt + 1
            if next_attempt >= total_attempts:
                break

            elapsed = self._monotonic() - cycle_started
            next_timeout = self._attempt_timeout_for(state, next_attempt)
            if elapsed + self._retry_delay + next_timeout > awaiting_timeout:
                _LOGGER.debug(
                    "Poll of %s attempt %d/%d timed out after %.1fs; "
                    "skipping further retries within %.1fs budget",
                    device_key,
                    attempt + 1,
                    total_attempts,
                    timeout,
                    awaiting_timeout,
                )
                break

            _LOGGER.debug(
                "Poll of %s attempt %d/%d timed out after %.1fs; retrying",
                device_key,
                attempt + 1,
                total_attempts,
                timeout,
            )
            if self._retry_delay > 0:
                await asyncio.sleep(self._retry_delay)

        return None

    async def _run_cycle(
        self,
        device_key: str,
        epcs: tuple[int, ...],
        *,
        start_delay: float = 0.0,
    ) -> None:
        """Request ``epcs`` chunk by chunk with retries and failure threshold."""
        if start_delay > 0:
            await asyncio.sleep(start_delay)

        self_: Any = self
        state: _DeviceScheduleState = self_._get_state(device_key)
        remaining = epcs
        while remaining:
            node = self_._device_manager.data.get(device_key)
            if node is None:
                return
            capacity = self_._device_manager.get_observed_batch_capacity(device_key)
            chunk, remaining = take_first_batch(
                remaining,
                manufacturer_code=node.manufacturer_code,
                class_code=node.eoj.class_code,
                observed_batch_capacity=capacity,
            )
            if not chunk:
                return

            response = await self._poll_chunk_with_retries(device_key, chunk, state)
            if response is None:
                if device_key not in self_._device_manager.data:
                    return
                state.consecutive_failures += 1
                if state.consecutive_failures >= self._failure_threshold:
                    if state.consecutive_failures == self._failure_threshold:
                        _LOGGER.warning(
                            "Poll of %s failed %d consecutive times; "
                            "marking device unavailable",
                            device_key,
                            state.consecutive_failures,
                        )
                    else:
                        _LOGGER.debug(
                            "Poll of %s was not answered (%d consecutive failures)",
                            device_key,
                            state.consecutive_failures,
                        )
                    self_._device_manager.record_poll_failure(device_key)
                else:
                    _LOGGER.debug(
                        "Poll of %s failed (%d/%d consecutive failures; "
                        "staying available)",
                        device_key,
                        state.consecutive_failures,
                        self._failure_threshold,
                    )
                return

            self_._update_latency(state, response.latency)
            was_unavailable = (
                self_._device_manager.is_device_polling_available(device_key) is False
            )
            state.consecutive_failures = 0
            self_._device_manager.record_poll_success(device_key)
            if was_unavailable:
                _LOGGER.info(
                    "Poll of %s succeeded; marking device available again",
                    device_key,
                )

    def _backoff_exponent(self, consecutive_failures: int) -> int:
        """Start exponential backoff once ``failure_threshold`` is reached."""
        if consecutive_failures < self._failure_threshold:
            return 0
        return min(
            consecutive_failures - self._failure_threshold + 1,
            _MAX_BACKOFF_EXPONENT,
        )

    def _effective_interval(self, device_key: str) -> float:
        """Return the adaptive normal-tier polling interval for a device."""
        self_: Any = self
        interval: float = self_._poll_interval
        state: _DeviceScheduleState | None = self_._state.get(device_key)
        if state is not None:
            if state.latency_ewma is not None:
                interval = max(interval, state.latency_ewma * self_._safety_factor)
            exponent = self._backoff_exponent(state.consecutive_failures)
            if exponent:
                interval = max(
                    interval, self_._poll_interval * (_BACKOFF_BASE**exponent)
                )
        return min(interval, float(self_._max_interval))

    def _effective_fast_interval(self, device_key: str) -> float:
        """Return the adaptive fast-tier polling interval for a device."""
        self_: Any = self
        interval: float = self_._fast_poll_interval
        state: _DeviceScheduleState | None = self_._state.get(device_key)
        if state is not None:
            if state.latency_ewma is not None:
                interval = max(interval, state.latency_ewma * self_._safety_factor)
            exponent = self._backoff_exponent(state.consecutive_failures)
            if exponent:
                interval = max(
                    interval, self_._fast_poll_interval * (_BACKOFF_BASE**exponent)
                )
        interval = min(interval, float(self_._max_interval))
        return min(interval, self._effective_interval(device_key))

    def _find_device_key(self, node_id: str, eoj: EOJ) -> str | None:
        """Resolve ``(node_id, eoj)`` to its key in ``DeviceManager.data``."""
        self_: Any = self
        data = self_._device_manager.data
        candidate = f"{node_id}-{eoj:06x}"
        node = data.get(candidate)
        if node is not None and node.node_id == node_id and node.eoj == eoj:
            return candidate
        for key, node in data.items():
            if node.node_id == node_id and node.eoj == eoj:
                return key
        return None

    def _handle_runtime_event(self, event: RuntimeEvent) -> None:
        """Restore availability or trigger prompt re-polling on device activity."""
        self_: Any = self
        if isinstance(event, HemsFrameEvent):
            if not event.frame.is_response_or_notification():
                return
            device_key = self._find_device_key(event.node_id, event.eoj)
            if device_key is None:
                return
            state: _DeviceScheduleState | None = self_._state.get(device_key)
            was_unavailable = (
                self_._device_manager.is_device_polling_available(device_key) is False
            )
            had_failures = state is not None and state.consecutive_failures > 0
            if not was_unavailable and not had_failures:
                return
            if state is not None:
                state.consecutive_failures = 0
            self_._device_manager.record_poll_success(device_key)
            if was_unavailable:
                _LOGGER.info(
                    "Received frame from %s; marking device available again",
                    device_key,
                )
        elif isinstance(event, HemsInstanceListEvent):
            now = self._monotonic()
            for eoj in event.instances:
                device_key = self._find_device_key(event.node_id, eoj)
                if device_key is None:
                    continue
                node = self_._device_manager.data.get(device_key)
                state = self_._state.get(device_key)
                if node is None or state is None or state.polling:
                    continue
                if node.polling_available is False or state.consecutive_failures > 0:
                    if node.poll_epcs:
                        state.last_polled_at = now - self._effective_interval(
                            device_key
                        )
                    if node.fast_poll_epcs:
                        state.last_fast_polled_at = now - self._effective_fast_interval(
                            device_key
                        )


class ResilientPropertyPoller(ResilientPollerMixin, PropertyPoller):
    """Typed subclass of ``pyhems.PropertyPoller`` with fork resilience."""

    @override
    def start(self) -> None:
        super().start()

    @override
    def stop(self) -> None:
        super().stop()


def quirk_poller(
    base: type[PropertyPoller] = PropertyPoller,
) -> type[ResilientPropertyPoller]:
    """Return ``base`` extended with resilient polling behavior."""
    if base is PropertyPoller:
        return ResilientPropertyPoller
    mixed: Any = with_mixin(ResilientPollerMixin, base)  # type: ignore[arg-type]
    return mixed
