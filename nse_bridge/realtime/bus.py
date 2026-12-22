"""Async event bus feeding the local dashboard WS channel (/ws/ui).

Streaming tasks:
- tick poller: fresh tick per subscribed symbol at its interval
  (dashboard only — the server gets ticks via §17.1 chart.tick under
  a subscription, never as ``tick`` frames)
- account poller: account snapshot at the configured interval
  (dashboard bus + §3.3 ``account`` sync batch via the sync engine)
- positions poller: open positions + pending orders (dashboard bus +
  §3.3 ``positions`` sync batch)
- orders poller: pending-order snapshots (dashboard only)
- status poller: periodic bridge status (dashboard only)

CONTRACT v1 (§5.3): the old server frames (``tick``,
``account_update``, ``positions_update``, ``orders_update``,
``status_update``, ``trade_event``) no longer exist on the server
channel. The server channel reads nothing from this bus; snapshots
reach the server as REST sync batches, ticks as chart frames.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from loguru import logger
from starlette.concurrency import run_in_threadpool

from ..engine.common import BridgeContext
from ..mt5.driver import MT5_PRIORITY_BACKGROUND, mt5_priority_scope

# Periodic history backfill cadence for the positions poller (§3.3):
# sync_history() used to run only on handle_sync_request() (account
# switch / server sync_request frame), which the platform never sends,
# so history never synced in normal operation.
HISTORY_SYNC_INTERVAL_S = 300.0


class EventBus:
    """Fan-out of typed events to WS consumers. Slow consumers drop (no backpressure)."""

    def __init__(self, max_queue: int = 500) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._max_queue = max_queue
        # Slow-consumer drops are counted, not silent: the diagnostics
        # summary can report a saturated dashboard feed instead of the
        # bug hiding as "everything looks fine".
        self.dropped = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: Any) -> None:
        payload = {"type": event_type, "data": data, "ts": time.time()}
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                self.dropped += 1  # slow consumer: drop rather than block the bus
                if self.dropped % 100 == 1:
                    logger.debug("[BUS] queue full — dropped event {} (total drops {})", event_type, self.dropped)


async def tick_poller(ctx: BridgeContext, bus: EventBus, stop: asyncio.Event) -> None:
    """Push fresh ticks for every subscription (per-symbol min interval).

    Sleeps until the EARLIEST due subscription instead of a fixed
    50 ms wake-up: with no subscribers the loop costs no MT5 IPC and
    no CPU beyond one event wait per idle second (the old 20 wakes/s
    hammered the serialized MT5 worker for nothing).
    """
    last_sent: dict[str, float] = {}
    from ..mt5.types import build_tick_model

    idle_wake_s = 1.0  # re-check subscription changes at most 1×/s when idle
    while not stop.is_set():
        polled = 0.0
        try:
            subs = ctx.subscriptions.snapshot()
            now = time.monotonic()
            due = [s for s in subs if now - last_sent.get(s.symbol, 0.0) >= s.interval_ms / 1000.0]
            if due:
                ctx.driver.ensure_connected()

                def job(mt5: Any, due=due):
                    out = {}
                    for s in due:
                        try:
                            raw = mt5.symbol_info_tick(s.symbol)
                            if raw is not None:
                                out[s.symbol] = build_tick_model(
                                    raw, s.symbol, ctx.settings.broker_utc_offset_minutes
                                ).model_dump()
                        except Exception as exc:  # noqa: BLE001 — one bad tick must not kill the poller
                            logger.debug("[STREAM] tick for {} skipped: {}", s.symbol, type(exc).__name__)
                            continue
                    return out

                # P1-3: periodic tick reads run in the BACKGROUND
                # lane — a command's driver jobs jump them while they
                # are still queued. The scope is set in this async
                # task, so run_in_threadpool carries it into the
                # thread that calls driver.run.
                with mt5_priority_scope(MT5_PRIORITY_BACKGROUND):
                    ticks = await run_in_threadpool(ctx.driver.run, job, "tick_poll")
                for symbol, payload in ticks.items():
                    last_sent[symbol] = time.monotonic()
                    ctx.subscriptions.record_tick(symbol, payload)
                    bus.publish("tick", payload)
                polled = 0.05  # yield briefly after work before recomputing dues
        except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
            logger.debug("[STREAM] tick poll skipped: {}", exc)
        # Sleep until the next symbol comes due (bounded), or idle_wake
        # when nothing is subscribed — never a fixed hot 50 ms spin.
        subs_now = ctx.subscriptions.snapshot()
        if subs_now:
            now = time.monotonic()
            next_due = min(last_sent.get(s.symbol, 0.0) + s.interval_ms / 1000.0 for s in subs_now)
            timeout = max(polled, min(next_due - now, idle_wake_s))
        else:
            timeout = idle_wake_s
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.01, timeout))
        except TimeoutError:
            pass


async def account_poll_once(ctx: BridgeContext, bus: EventBus, *, _after_heal: bool = False) -> bool:
    """One account-poll iteration. Returns True on a good snapshot.

    Failure handling is the 2026-12-22 frozen-incident fix: a failed
    account probe (``account_info()`` None while IPC stays up = the
    terminal lost its broker link) is counted and logged at WARNING
    (throttled repeats, never debug-swallowed — the old debug swallow
    hid a >20000 s account-sync outage), and at the consecutive-
    failure threshold a backoff-gated reconnect heal runs
    (:mod:`nse_bridge.engine.broker_heal`). A failed heal that left
    IPC disconnected is retried from here once its backoff elapses;
    a clean manual disconnect (no failure streak) is never fought.
    """
    from ..engine.broker_heal import get_tracker, perform_heal
    from ..engine.common import account_info_model

    tracker = get_tracker(ctx)
    if not ctx.driver.connected:
        if tracker.heal_due():
            logger.warning("[STREAM] account poll: driver disconnected after failed heal — retrying heal")
            healed = await run_in_threadpool(perform_heal, ctx, "account poller retry after failed heal")
            # Resume the account batch in this same cycle, not one
            # interval later, when the heal proved the broker back.
            return await account_poll_once(ctx, bus, _after_heal=True) if healed else False
        return False
    try:
        acc = await run_in_threadpool(account_info_model, ctx)
    except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
        decision = tracker.record_failure(f"account poll failed: {type(exc).__name__}: {exc}")
        if decision.should_warn:
            logger.warning(
                "[STREAM] account poll failed ({} consecutive): {}: {} — account sync batch NOT flowing",
                decision.consecutive_failures,
                type(exc).__name__,
                exc,
            )
        if decision.should_heal and not _after_heal:
            healed = await run_in_threadpool(
                perform_heal, ctx, f"{decision.consecutive_failures} consecutive account poll failures"
            )
            return await account_poll_once(ctx, bus, _after_heal=True) if healed else False
        return False
    tracker.record_success()
    bus.publish("account_update", acc.model_dump())
    sync_engine = getattr(ctx, "sync_engine", None)
    if sync_engine is not None:
        items = sync_engine.account_items(acc, ctx.driver.connection_state_dict())
        sync_engine.enqueue("account", items)
    return True


async def account_poller(ctx: BridgeContext, bus: EventBus, stop: asyncio.Event) -> None:
    """Push account snapshots at the configured interval.

    The snapshot goes to the local dashboard bus AND — as a §3.3
    ``account`` sync batch — to the server via the sync engine (the
    old ``account_update`` server frame no longer exists in v1).
    Failures warn + heal via :func:`account_poll_once`.
    """
    interval = max(0.2, ctx.settings.stream_account_interval_ms / 1000.0)
    while not stop.is_set():
        try:
            await account_poll_once(ctx, bus)
        except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
            logger.warning("[STREAM] account poll iteration failed: {}: {}", type(exc).__name__, exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def _run_history_sync(sync_engine: Any) -> None:
    """Run one periodic history backfill; failures are logged, never raised.

    Runs as a background task from positions_poller so a slow backfill
    never stalls the 2s positions cadence — and never kills the poller.
    """
    try:
        await sync_engine.sync_history()
    except Exception as exc:  # noqa: BLE001 — must not kill the poller
        logger.warning("[STREAM] periodic history sync failed: {}", type(exc).__name__)


async def positions_poller(ctx: BridgeContext, bus: EventBus, stop: asyncio.Event) -> None:
    """Push open-positions snapshots to the server (2s interval).

    The snapshot goes to the local dashboard bus AND — as a §3.3
    ``positions`` sync batch (open positions + pending orders) — to
    the server via the sync engine. The old ``positions_update`` server
    frame no longer exists in v1.

    The snapshot is also fed to the journal diff (the same items the
    batch carries), and history is backfilled on a periodic timer —
    both used to happen only via send_positions()/sync_history() on a
    sync_request, which the platform never sends.
    """
    from ..errors import BridgeError
    from ..mt5.types import build_order_model, build_position_model

    interval = 2.0
    last_history_sync = 0.0
    history_sync_task: asyncio.Task | None = None
    while not stop.is_set():
        try:
            if ctx.driver.connected:

                def job(mt5: Any):
                    raw_positions = mt5.positions_get()
                    raw_orders = mt5.orders_get()
                    return (list(raw_positions) if raw_positions else [], list(raw_orders) if raw_orders else [])

                # P1-3: BACKGROUND lane, as tick_poll above.
                with mt5_priority_scope(MT5_PRIORITY_BACKGROUND):
                    raw_positions, raw_orders = await run_in_threadpool(ctx.driver.run, job, "positions_poll")
                offset = ctx.settings.broker_utc_offset_minutes
                positions = [build_position_model(r, offset).model_dump() for r in raw_positions]
                orders = [build_order_model(r, offset).model_dump() for r in raw_orders]
                bus.publish(
                    "positions_update",
                    {"count": len(positions), "positions": positions},
                )
                sync_engine = getattr(ctx, "sync_engine", None)
                if sync_engine is not None:
                    items = sync_engine.positions_items(positions, orders)
                    sync_engine.enqueue("positions", items)
                    # Journal: the poller used to enqueue directly,
                    # bypassing send_positions(), so
                    # _journal_diff_positions never ran and
                    # /api/v1/journal/events stayed empty. Calling
                    # send_positions() here would re-fetch the MT5
                    # snapshot and flush a second batch, so feed the
                    # journal the items we already built instead
                    # (one batch, one diff per poll).
                    sync_engine._journal_diff_positions(items)
                    # Periodic history backfill (every
                    # HISTORY_SYNC_INTERVAL_S): sync_history() ran only
                    # on handle_sync_request(), i.e. never in normal
                    # operation. Background task so a slow backfill
                    # never stalls this 2s loop; never overlapping.
                    now = time.monotonic()
                    if now - last_history_sync >= HISTORY_SYNC_INTERVAL_S and (
                        history_sync_task is None or history_sync_task.done()
                    ):
                        last_history_sync = now
                        history_sync_task = asyncio.create_task(_run_history_sync(sync_engine), name="nse-history-sync")
        except BridgeError:
            pass  # not connected — skip silently
        except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
            logger.debug("[STREAM] positions poll skipped: {}", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def orders_poller(ctx: BridgeContext, bus: EventBus, stop: asyncio.Event) -> None:
    """Push pending-order snapshots to the dashboard (3s interval).

    Dashboard-only (pending orders reach the server inside the §3.3
    ``positions`` batch), so the MT5 IPC round-trip is skipped while
    no /ws/ui consumer is attached — a headless bridge pays nothing.
    """
    from ..errors import BridgeError
    from ..mt5.types import build_order_model

    interval = 3.0
    while not stop.is_set():
        try:
            if bus.subscriber_count == 0:
                pass  # nobody is listening — skip the MT5 call entirely
            elif ctx.driver.connected:

                def job(mt5: Any):
                    raw = mt5.orders_get()
                    return list(raw) if raw else []

                # P1-3: BACKGROUND lane, as tick_poll above.
                with mt5_priority_scope(MT5_PRIORITY_BACKGROUND):
                    rows = await run_in_threadpool(ctx.driver.run, job, "orders_poll")
                orders = [build_order_model(r, ctx.settings.broker_utc_offset_minutes).model_dump() for r in rows]
                bus.publish("orders_update", {"count": len(orders), "orders": orders})
        except BridgeError:
            pass
        except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
            logger.debug("[STREAM] orders poll skipped: {}", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def status_poller(ctx: BridgeContext, bus: EventBus, stop: asyncio.Event) -> None:
    """Push periodic bridge status to the dashboard (10s interval).

    Dashboard-only: the old ``status_update`` server frame does not
    exist in v1 (§5.3), so the payload is skipped while no /ws/ui
    consumer is attached.
    """
    import os

    interval = 10.0
    while not stop.is_set():
        try:
            # Initialised before the subscriber check: with no
            # subscribers `ops` was never assigned, but the `max(...)`
            # below reads it — UnboundLocalError every 10s.
            ops: dict[str, Any] = {}
            if bus.subscriber_count == 0:
                pass  # nobody is listening
            else:
                ops = ctx.driver.metrics_dict()
                slowest = max(ops.items(), key=lambda kv: kv[1]["avg_ms"]) if ops else None
                bus.publish(
                    "status_update",
                    {
                        "bridge_version": __import__("nse_bridge", fromlist=["BRIDGE_VERSION"]).BRIDGE_VERSION,
                        "uptime_seconds": round(ctx.uptime_s, 1),
                        "mt5_state": ctx.driver.connection_state_dict()["state"],
                        "mt5_connected": ctx.driver.connected,
                        # IPC-up is not broker-up (2026-12-22): the
                        # dashboard status carries the broker link
                        # and the account-failure streak explicitly.
                        "broker_connected": getattr(ctx.driver, "broker_connected", None),
                        "account_consecutive_failures": getattr(
                            getattr(ctx, "broker_heal_tracker", None), "consecutive_failures", 0
                        ),
                        "subscriptions": len(ctx.subscriptions.snapshot()),
                        "server_channel": ctx.server_channel_state,
                        "pid": os.getpid(),
                        "avg_call_ms": round(slowest[1]["avg_ms"], 2) if slowest else None,
                    },
                )
        except Exception as exc:  # noqa: BLE001 — a poller must never die on a stray MT5 error
            logger.debug("[STREAM] status poll skipped: {}", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


def start_streaming(ctx: BridgeContext, bus: EventBus) -> tuple[list[asyncio.Task], asyncio.Event]:
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(tick_poller(ctx, bus, stop), name="nse-tick-poller"),
        asyncio.create_task(account_poller(ctx, bus, stop), name="nse-account-poller"),
        asyncio.create_task(positions_poller(ctx, bus, stop), name="nse-positions-poller"),
        asyncio.create_task(orders_poller(ctx, bus, stop), name="nse-orders-poller"),
        asyncio.create_task(status_poller(ctx, bus, stop), name="nse-status-poller"),
    ]
    return tasks, stop


def stop_streaming(tasks: list[asyncio.Task], stop: asyncio.Event) -> None:
    stop.set()
    for t in tasks:
        t.cancel()
