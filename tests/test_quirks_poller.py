"""Offline tests for the resilient property poller quirk."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock

from pyhems import (
    EOJ,
    ESV,
    DeviceManager,
    DevicePollerStats,
    Frame,
    GetResponse,
    HemsFrameEvent,
    HemsInstanceListEvent,
    NodeState,
    Property,
    PropertyPoller,
    RuntimeEvent,
)

from custom_components.echonet_lite.quirks.poller import (
    DEFAULT_ATTEMPT_TIMEOUT,
    DEFAULT_FIRST_POLL_FINAL_TIMEOUT,
    DEFAULT_MAX_INTERVAL,
    ResilientPropertyPoller,
    quirk_poller,
)


class _FakeClient:
    """Minimal HemsClient stand-in supporting subscribe/dispatch/probes."""

    def __init__(self) -> None:
        self.callbacks: list[Callable[[RuntimeEvent], None]] = []
        self.initial_probes = 0
        self.periodic_probes = 0

    def subscribe(self, callback: Callable[[RuntimeEvent], None]) -> Callable[[], None]:
        self.callbacks.append(callback)

        def unsub() -> None:
            if callback in self.callbacks:
                self.callbacks.remove(callback)

        return unsub

    def dispatch(self, event: RuntimeEvent) -> None:
        for callback in list(self.callbacks):
            callback(event)

    def get_observed_batch_capacity(self, _node_id: str, _eoj: EOJ) -> int | None:
        return None

    def probe_initial_nodes(self) -> bool:
        self.initial_probes += 1
        return True

    def probe_nodes(self) -> bool:
        self.periodic_probes += 1
        return True


def _make_node(
    node_id: str,
    *,
    class_code: int = 0x0130,
    manufacturer_code: int = 0x000069,
    poll_epcs: frozenset[int] = frozenset({0xBA, 0xBB, 0xBE}),
    fast_poll_epcs: frozenset[int] = frozenset(),
) -> NodeState:
    return NodeState(
        eoj=EOJ((class_code << 8) | 1),
        properties={},
        node_id=node_id,
        manufacturer_code=manufacturer_code,
        get_epcs=poll_epcs | fast_poll_epcs,
        set_epcs=frozenset(),
        inf_epcs=frozenset(),
        poll_epcs=poll_epcs,
        fast_poll_epcs=fast_poll_epcs,
        product_code=None,
        serial_number=None,
    )


def _make_manager(*nodes: NodeState) -> tuple[DeviceManager, _FakeClient]:
    client = _FakeClient()
    manager = DeviceManager(client=client, monitored_epcs={})  # type: ignore[arg-type]
    for node in nodes:
        manager.data[node.device_key] = node
    return manager, client


def test_quirk_poller_returns_property_poller_subclass() -> None:
    """``quirk_poller`` returns a ``PropertyPoller`` subclass."""
    cls = quirk_poller(PropertyPoller)
    assert cls is ResilientPropertyPoller
    assert issubclass(cls, PropertyPoller)


async def test_retries_transient_udp_loss_without_marking_unavailable() -> None:
    """Transient timeouts recover on retry without recording a failure."""
    node = _make_node("aa" * 17)
    manager, client = _make_manager(node)
    ok_response = GetResponse(esv=ESV.GET_RES, properties=(), latency=0.18)
    manager.poll_device = AsyncMock(side_effect=[None, None, ok_response])  # type: ignore[method-assign]

    poller = ResilientPropertyPoller(
        manager,
        client=client,  # type: ignore[arg-type]
        retry_delay=0.0,
    )
    await poller._run_cycle(node.device_key, (0xBA, 0xBB, 0xBE))

    assert manager.poll_device.await_count == 3
    timeouts = [
        call.kwargs["request_timeout"] for call in manager.poll_device.await_args_list
    ]
    # First poll before any latency observation extends the final attempt.
    assert timeouts == [
        DEFAULT_ATTEMPT_TIMEOUT,
        DEFAULT_ATTEMPT_TIMEOUT,
        DEFAULT_FIRST_POLL_FINAL_TIMEOUT,
    ]
    assert manager.is_device_polling_available(node.device_key) is True
    stats = poller.get_device_stats(node.device_key)
    assert isinstance(stats, DevicePollerStats)
    assert stats.consecutive_failures == 0
    assert stats.latency_ewma == 0.18

    # Subsequent poll with known fast latency keeps all attempts short.
    manager.poll_device = AsyncMock(side_effect=[None, None, ok_response])  # type: ignore[method-assign]
    await poller._run_cycle(node.device_key, (0xBA, 0xBB, 0xBE))
    timeouts = [
        call.kwargs["request_timeout"] for call in manager.poll_device.await_args_list
    ]
    assert timeouts == [
        DEFAULT_ATTEMPT_TIMEOUT,
        DEFAULT_ATTEMPT_TIMEOUT,
        DEFAULT_ATTEMPT_TIMEOUT,
    ]


async def test_slow_device_scales_timeout_and_respects_budget() -> None:
    """Slow devices get 3x EWMA timeout and stop before blowing the cycle budget."""
    node = _make_node("bb" * 17)
    manager, _client = _make_manager(node)

    # Simulate a slow device whose observed EWMA latency is 15 s (3x = 45 s).
    fake_now = [100.0]
    poller = ResilientPropertyPoller(
        manager,
        awaiting_timeout=60.0,
        attempt_timeout=5.0,
        max_retries=2,
        retry_delay=0.0,
        failure_threshold=2,
        monotonic=lambda: fake_now[0],
    )
    poller._get_state(node.device_key).latency_ewma = 15.0

    async def slow_timeout(*_args: object, request_timeout: float) -> None:
        fake_now[0] += request_timeout
        return None

    manager.poll_device = AsyncMock(side_effect=slow_timeout)  # type: ignore[method-assign]
    await poller._run_cycle(node.device_key, (0xBA,))

    # First attempt uses 45 s; a second 45 s attempt would exceed the 60 s budget.
    assert manager.poll_device.await_count == 1
    assert manager.poll_device.await_args is not None
    assert manager.poll_device.await_args.kwargs["request_timeout"] == 45.0


async def test_failure_threshold_and_deferred_exponential_backoff() -> None:
    """Devices stay available and un-backed-off until ``failure_threshold`` fails."""
    node = _make_node(
        "cc" * 17,
        poll_epcs=frozenset({0xBA}),
        fast_poll_epcs=frozenset({0xE7}),
    )
    manager, _client = _make_manager(node)
    manager.record_poll_success(node.device_key)
    manager.poll_device = AsyncMock(return_value=None)  # type: ignore[method-assign]

    poller = ResilientPropertyPoller(
        manager,
        poll_interval=60.0,
        fast_poll_interval=10.0,
        max_retries=1,
        retry_delay=0.0,
        failure_threshold=3,
    )

    # Failures 1 & 2: remain available with base intervals.
    for expected_failures in (1, 2):
        await poller._run_cycle(node.device_key, (0xBA,))
        stats = poller.get_device_stats(node.device_key)
        assert stats.consecutive_failures == expected_failures
        assert manager.is_device_polling_available(node.device_key) is True
        assert stats.normal_interval == 60.0
        assert stats.fast_interval == 10.0

    # Failure 3: reaches threshold -> unavailable + backoff exponent 1.
    await poller._run_cycle(node.device_key, (0xBA,))
    stats = poller.get_device_stats(node.device_key)
    assert stats.consecutive_failures == 3
    assert manager.is_device_polling_available(node.device_key) is False
    assert stats.normal_interval == 120.0
    assert stats.fast_interval == 20.0

    # Failures 4 & 5: grow exponentially and cap at DEFAULT_MAX_INTERVAL (300 s).
    await poller._run_cycle(node.device_key, (0xBA,))
    assert poller.get_device_stats(node.device_key).normal_interval == 240.0
    await poller._run_cycle(node.device_key, (0xBA,))
    assert (
        poller.get_device_stats(node.device_key).normal_interval == DEFAULT_MAX_INTERVAL
    )

    # Recovery on a successful poll resets availability and intervals.
    manager.poll_device = AsyncMock(  # type: ignore[method-assign]
        return_value=GetResponse(esv=ESV.GET_RES, properties=(), latency=0.1)
    )
    await poller._run_cycle(node.device_key, (0xBA,))
    stats = poller.get_device_stats(node.device_key)
    assert stats.consecutive_failures == 0
    assert manager.is_device_polling_available(node.device_key) is True
    assert stats.normal_interval == 60.0
    assert stats.fast_interval == 10.0


async def test_staggered_scheduling_spreads_six_devices_across_ticks() -> None:
    """Six normal-poll devices are spread 10 s apart instead of firing together."""
    nodes = [_make_node(f"{i:02x}" * 17) for i in range(6)]
    manager, _client = _make_manager(*nodes)
    ok_response = GetResponse(esv=ESV.GET_RES, properties=(), latency=0.05)
    polled_order: list[tuple[float, str]] = []

    fake_now = [100.0]

    async def fake_poll(
        device_key: str, _epcs: object, *, request_timeout: float
    ) -> GetResponse:
        polled_order.append((fake_now[0], device_key))
        return ok_response

    manager.poll_device = AsyncMock(side_effect=fake_poll)  # type: ignore[method-assign]

    poller = ResilientPropertyPoller(
        manager,
        poll_interval=60.0,
        fast_poll_interval=10.0,
        retry_delay=0.0,
        intra_tick_stagger=0.0,
        monotonic=lambda: fake_now[0],
    )

    for tick in range(6):
        fake_now[0] = 100.0 + tick * 10.0
        poller._schedule_polls()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    # Every 10 s tick polls exactly one device.
    assert polled_order == [
        (100.0 + idx * 10.0, nodes[idx].device_key) for idx in range(6)
    ]

    # Slight monotonic jitter (-0.2 s) still fires device 0 on tick 6
    # without slipping into device 1's slot.
    polled_order.clear()
    fake_now[0] = 159.8
    poller._schedule_polls()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert polled_order == [(159.8, nodes[0].device_key)]


async def test_intra_tick_stagger_separates_concurrent_due_devices() -> None:
    """Multiple devices due on the same tick receive increasing start delays."""
    nodes = [
        _make_node(
            f"{i:02x}" * 17,
            poll_epcs=frozenset(),
            fast_poll_epcs=frozenset({0xE7}),
        )
        for i in range(3)
    ]
    manager, _client = _make_manager(*nodes)
    poller = ResilientPropertyPoller(
        manager,
        fast_poll_interval=10.0,
        intra_tick_stagger=0.5,
    )

    captured: list[tuple[str, float]] = []

    def record_fire(
        device_key: str, *, fast: bool, normal: bool, start_delay: float = 0.0
    ) -> None:
        captured.append((device_key, start_delay))

    poller._fire_poll = record_fire  # type: ignore[method-assign]
    poller._schedule_polls()

    assert captured == [
        (nodes[0].device_key, 0.0),
        (nodes[1].device_key, 0.5),
        (nodes[2].device_key, 1.0),
    ]


async def test_runtime_frame_restores_availability_and_instance_list_prompts_repoll() -> (
    None
):
    """Incoming INF restores availability; instance list queues prompt re-poll."""
    ac_node = _make_node("dd" * 17)
    gw_node = _make_node("ee" * 17)
    manager, client = _make_manager(ac_node, gw_node)

    fake_now = [120.0]
    poller = ResilientPropertyPoller(
        manager,
        client=client,  # type: ignore[arg-type]
        poll_interval=60.0,
        fast_poll_interval=10.0,
        failure_threshold=3,
        monotonic=lambda: fake_now[0],
    )
    poller.start()
    try:
        assert len(client.callbacks) == 1

        # Put both devices into unavailable + backed-off state.
        for n in (ac_node, gw_node):
            state = poller._get_state(n.device_key)
            state.consecutive_failures = 4
            state.last_polled_at = 100.0
            manager.record_poll_failure(n.device_key)

        # A request frame (ESV.GET) must NOT restore availability.
        client.dispatch(
            HemsFrameEvent(
                received_at=110.0,
                frame=Frame(
                    tid=1,
                    seoj=ac_node.eoj,
                    deoj=EOJ(0x05FF01),
                    esv=ESV.GET,
                    properties=[Property(epc=0x80, edt=b"\x30")],
                ),
                node_id=ac_node.node_id,
                eoj=ac_node.eoj,
            )
        )
        assert manager.is_device_polling_available(ac_node.device_key) is False

        # An INF notification from the AC immediately restores availability.
        client.dispatch(
            HemsFrameEvent(
                received_at=111.0,
                frame=Frame(
                    tid=2,
                    seoj=ac_node.eoj,
                    deoj=EOJ(0x05FF01),
                    esv=ESV.INF,
                    properties=[Property(epc=0x80, edt=b"\x30")],
                ),
                node_id=ac_node.node_id,
                eoj=ac_node.eoj,
            )
        )
        assert manager.is_device_polling_available(ac_node.device_key) is True
        assert poller.get_device_stats(ac_node.device_key).consecutive_failures == 0
        assert poller.get_device_stats(ac_node.device_key).normal_interval == 60.0

        # An instance-list announcement does not blindly mark a gateway EOJ
        # available, but makes it immediately due for verification on next tick.
        client.dispatch(
            HemsInstanceListEvent(
                received_at=120.0,
                instances=[gw_node.eoj],
                node_id=gw_node.node_id,
            )
        )
        assert manager.is_device_polling_available(gw_node.device_key) is False
        gw_state = poller._get_state(gw_node.device_key)
        assert gw_state.last_polled_at is not None
        assert 120.0 - gw_state.last_polled_at >= poller._effective_interval(
            gw_node.device_key
        )
    finally:
        poller.stop()

    assert client.callbacks == []


async def test_startup_and_periodic_discovery_probes_and_cancels_cleanly() -> None:
    """Poller runs extra startup probes and periodic probes, then cancels on stop."""
    manager, client = _make_manager()
    poller = ResilientPropertyPoller(
        manager,
        client=client,  # type: ignore[arg-type]
        startup_discovery_delays=(0.01, 0.02, 0.03),
        discovery_interval=0.02,
    )
    poller.start()
    try:
        await asyncio.sleep(0.08)
        assert client.initial_probes == 3
        assert client.periodic_probes >= 1
    finally:
        task = poller._discovery_task
        poller.stop()
        assert poller._discovery_task is None
        if task is not None:
            await asyncio.sleep(0)
            assert task.cancelled() or task.done()
