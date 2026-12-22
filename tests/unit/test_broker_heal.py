"""Broker-link self-healing tests (2026-12-22 frozen incident).

Prod evidence: Bridge IPC reconnected and heartbeat/positions flowed,
but the ``account`` sync batch stopped for >20000 s and chart
subscriptions errored ``symbol_not_found XAUUSD`` (broker symbol
``XAUUSDm``). The terminal had lost its broker link:
``account_info()`` returned None, the account poller swallowed it at
DEBUG, ``symbols_get()`` came back empty, and nothing healed.

These tests pin the fix: failures warn + count, the threshold claims
a backoff-gated reconnect heal, a heal must prove the broker link
back, success invalidates the symbol resolver, ``handle_sync_request``
steps are independent, and an empty symbol inventory is never cached.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.broker_heal import (
    BrokerHealTracker,
    heal_broker_connection,
    invalidate_symbol_resolver,
    perform_heal,
)
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus, account_poll_once
from nse_bridge.server.rest import SyncAck
from nse_bridge.server.sync import SyncEngine
from nse_bridge.symbols.inventory import SymbolInventory
from nse_bridge.symbols.resolver import ResolutionStatus, SymbolResolver

pytestmark = pytest.mark.unit


def _capture_warnings() -> tuple[list[str], int]:
    messages: list[str] = []
    handler_id = logger.add(lambda m: messages.append(str(m)), level="WARNING", format="{level} {message}")
    return messages, handler_id


# ----------------------------------------------------------------------
# fakes
# ----------------------------------------------------------------------
class FakeResolver:
    def __init__(self) -> None:
        self.invalidate_calls = 0

    def invalidate(self) -> None:
        self.invalidate_calls += 1


class FakeDriver:
    """IPC/broker state machine stand-in for heal tests."""

    def __init__(self, *, broker_up_after_connect: bool = True) -> None:
        self.connected = True
        self.broker_connected: bool | None = False
        self.broker_up_after_connect = broker_up_after_connect
        self.calls: list[str] = []

    def disconnect(self) -> dict[str, Any]:
        self.calls.append("disconnect")
        self.connected = False
        self.broker_connected = None
        return {"ok": True, "state": "DISCONNECTED"}

    def connect(self) -> dict[str, Any]:
        self.calls.append("connect")
        self.connected = True
        self.broker_connected = self.broker_up_after_connect
        return {"ok": True, "broker_connected": self.broker_connected}

    def refresh_terminal(self) -> dict[str, Any]:
        self.calls.append("refresh_terminal")
        return {"connected": bool(self.broker_connected), "name": "MetaTrader 5", "login": 1}

    def connection_state_dict(self) -> dict[str, Any]:
        return {"state": "CONNECTED" if self.connected else "DISCONNECTED", "login": 1}


class FakeSyncEngine:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, dict[str, Any]]] = []

    @staticmethod
    def account_items(acc: Any, state: dict[str, Any]) -> dict[str, Any]:
        return {"account": {"login": "1"}, "terminal": {"connection": {"state": state["state"]}}}

    def enqueue(self, kind: str, items: dict[str, Any]) -> dict[str, Any]:
        self.enqueued.append((kind, items))
        return {"kind": kind, "items": items}


def _ctx(driver: FakeDriver | None = None, **overrides: Any) -> SimpleNamespace:
    ctx = SimpleNamespace(
        driver=driver or FakeDriver(),
        settings=SimpleNamespace(stream_account_interval_ms=1000),
        sync_engine=FakeSyncEngine(),
        symbol_resolver=FakeResolver(),
        ipc_cache=SimpleNamespace(invalidate_calls=0),
        broker_heal_tracker=BrokerHealTracker(),
    )
    ctx.ipc_cache.invalidate = lambda: setattr(  # type: ignore[attr-defined]
        ctx.ipc_cache, "invalidate_calls", ctx.ipc_cache.invalidate_calls + 1
    )
    for key, value in overrides.items():
        setattr(ctx, key, value)
    return ctx


# ----------------------------------------------------------------------
# tracker: threshold, warn throttle, backoff, no tight loop
# ----------------------------------------------------------------------
def test_tracker_threshold_warn_throttle_and_backoff():
    tracker = BrokerHealTracker(threshold=3, backoff_base_s=15.0, backoff_cap_s=60.0, warn_throttle_s=30.0)
    d1 = tracker.record_failure("account_info None", now=100.0)
    assert (d1.consecutive_failures, d1.should_warn, d1.should_heal) == (1, True, False)
    d2 = tracker.record_failure("account_info None", now=101.0)
    assert (d2.consecutive_failures, d2.should_warn, d2.should_heal) == (2, False, False)  # throttled repeat
    d3 = tracker.record_failure("account_info None", now=102.0)
    assert (d3.consecutive_failures, d3.should_warn, d3.should_heal) == (3, True, True)  # heal always warns
    assert tracker.broker_connected is False
    # While the heal runs, further failures never claim a second one.
    d4 = tracker.record_failure("account_info None", now=103.0)
    assert d4.should_heal is False
    tracker.finish_heal(False)
    # Backoff: an immediate retry is gated, with the wait reported.
    d5 = tracker.record_failure("account_info None", now=104.0)
    assert d5.should_heal is False
    assert d5.heal_retry_in_s == pytest.approx(13.0)
    assert tracker.heal_due(now=110.0) is False
    assert tracker.heal_due(now=117.0) is True  # 15 s after the claimed heal
    tracker.finish_heal(True)
    assert tracker.consecutive_failures == 0
    assert tracker.broker_connected is True
    # A clean state never claims (manual disconnect is not fought).
    assert tracker.heal_due(now=1000.0) is False


def test_tracker_record_success_resets_streak():
    tracker = BrokerHealTracker()
    tracker.record_failure("x", now=0.0)
    tracker.record_failure("x", now=1.0)
    tracker.record_success()
    assert tracker.consecutive_failures == 0
    assert tracker.broker_connected is True
    d = tracker.record_failure("x", now=2.0)
    assert d.consecutive_failures == 1 and d.should_warn is True


# ----------------------------------------------------------------------
# perform_heal / heal_broker_connection
# ----------------------------------------------------------------------
def test_perform_heal_reconnects_proves_broker_and_invalidates_resolver():
    ctx = _ctx()
    assert ctx.broker_heal_tracker.claim_heal("test") is True
    assert perform_heal(ctx, "test") is True
    # BUG-310 order: disconnect (shutdown always) before connect,
    # then the broker-link proof probe.
    assert ctx.driver.calls == ["disconnect", "connect", "refresh_terminal"]
    assert ctx.symbol_resolver.invalidate_calls == 1
    assert ctx.ipc_cache.invalidate_calls == 1
    assert ctx.broker_heal_tracker.broker_connected is True
    assert ctx.broker_heal_tracker.consecutive_failures == 0


def test_perform_heal_ipc_up_broker_down_is_not_a_heal():
    ctx = _ctx(FakeDriver(broker_up_after_connect=False))
    assert ctx.broker_heal_tracker.claim_heal("test") is True
    assert perform_heal(ctx, "test") is False
    # Resolver NOT invalidated into an empty-inventory re-read, and
    # the failure streak stays armed for the backoff retry.
    assert ctx.symbol_resolver.invalidate_calls == 0
    assert ctx.broker_heal_tracker.broker_connected is False
    assert ctx.broker_heal_tracker.consecutive_failures >= 3
    assert ctx.broker_heal_tracker.heal_in_progress is False


def test_heal_broker_connection_backoff_never_tight_loops():
    ctx = _ctx(FakeDriver(broker_up_after_connect=False))
    assert heal_broker_connection(ctx, "first") is False
    calls_after_first = list(ctx.driver.calls)
    # Immediate second request: gated, driver untouched.
    assert heal_broker_connection(ctx, "second") is False
    assert ctx.driver.calls == calls_after_first


def test_invalidate_symbol_resolver_without_resolver_is_safe():
    ctx = _ctx(symbol_resolver=None)
    assert invalidate_symbol_resolver(ctx) is False
    assert ctx.ipc_cache.invalidate_calls == 1


# ----------------------------------------------------------------------
# account poller: warn + heal trigger, batch resumes
# ----------------------------------------------------------------------
async def test_account_poller_warns_counts_and_heals_at_threshold(monkeypatch):
    from nse_bridge.engine import common

    ctx = _ctx()
    bus = EventBus()
    attempts = {"n": 0}

    def flaky_account_info(_ctx: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise RuntimeError("account_info() returned None")
        return SimpleNamespace(model_dump=lambda: {"login": 1, "balance": 100.0})

    monkeypatch.setattr(common, "account_info_model", flaky_account_info)
    messages, handler_id = _capture_warnings()
    try:
        assert await account_poll_once(ctx, bus) is False
        assert ctx.driver.calls == []  # no heal below threshold
        assert await account_poll_once(ctx, bus) is False
        assert ctx.driver.calls == []
        # Third consecutive failure claims the heal; the healed cycle
        # immediately retries the snapshot and enqueues the batch.
        assert await account_poll_once(ctx, bus) is True
    finally:
        logger.remove(handler_id)
    assert ctx.driver.calls == ["disconnect", "connect", "refresh_terminal"]
    assert ctx.symbol_resolver.invalidate_calls == 1
    assert [kind for kind, _ in ctx.sync_engine.enqueued] == ["account"]
    assert ctx.broker_heal_tracker.consecutive_failures == 0
    joined = "".join(messages)
    assert "WARNING" in joined
    assert "account poll failed (1 consecutive)" in joined
    assert "account sync batch NOT flowing" in joined


async def test_account_poller_retries_heal_after_failed_heal_left_ipc_down(monkeypatch):
    from nse_bridge.engine import common

    driver = FakeDriver()
    driver.connected = False  # failed heal left IPC disconnected
    ctx = _ctx(driver)
    tracker = ctx.broker_heal_tracker
    for i in range(3):
        tracker.record_failure("account_info None", now=float(i))
    tracker.finish_heal(False)
    # Backoff not yet elapsed (real clock is far past the fake times,
    # so heal_due claims immediately here).
    monkeypatch.setattr(
        common,
        "account_info_model",
        lambda _ctx: SimpleNamespace(model_dump=lambda: {"login": 1}),
    )
    assert await account_poll_once(ctx, EventBus()) is True
    assert driver.calls == ["disconnect", "connect", "refresh_terminal"]
    assert [kind for kind, _ in ctx.sync_engine.enqueued] == ["account"]


async def test_account_poller_clean_manual_disconnect_is_not_fought():
    driver = FakeDriver()
    driver.connected = False
    ctx = _ctx(driver)
    assert await account_poll_once(ctx, EventBus()) is False
    assert driver.calls == []  # no failure streak -> no auto-reconnect


# ----------------------------------------------------------------------
# handle_sync_request: step independence + heal + account retry
# ----------------------------------------------------------------------
class FakeRest:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_batch(self, batch: dict[str, Any]) -> SyncAck:
        self.sent.append(batch)
        return SyncAck(accepted=True, batch_id=batch["batch_id"])


async def test_handle_sync_request_account_failure_heals_and_other_steps_run():
    ctx = _ctx()
    rest = FakeRest()
    account_calls = {"n": 0}
    history_calls: list[str] = []

    async def account_snapshot() -> dict[str, Any]:
        account_calls["n"] += 1
        if account_calls["n"] == 1:
            raise RuntimeError("account_info() returned None")
        return {"account": {"login": "1"}, "terminal": {}}

    async def positions_snapshot() -> dict[str, Any]:
        return {"positions": [], "orders": []}

    async def history_orders(_from: Any, _to: Any) -> dict[str, Any]:
        history_calls.append("orders")
        return {"orders": [], "deals": []}

    async def history_positions(_from: Any, _to: Any) -> dict[str, Any]:
        history_calls.append("positions")
        return {"positions": []}

    engine = SyncEngine(
        rest,  # type: ignore[arg-type]
        ctx,  # type: ignore[arg-type]
        account_snapshot=account_snapshot,
        positions_snapshot=positions_snapshot,
        history_orders=history_orders,
        history_positions=history_positions,
    )
    messages, handler_id = _capture_warnings()
    try:
        await engine.handle_sync_request()
    finally:
        logger.remove(handler_id)
    # Heal ran, account retried once and landed, positions + history
    # ran regardless — nothing silently aborted.
    assert ctx.driver.calls == ["disconnect", "connect", "refresh_terminal"]
    assert ctx.symbol_resolver.invalidate_calls == 1
    assert account_calls["n"] == 2
    assert [b["kind"] for b in rest.sent] == ["account", "positions"]
    assert history_calls == ["orders", "positions"]
    assert "sync_request account step failed" in "".join(messages)


async def test_handle_sync_request_steps_independent_without_ctx():
    rest = FakeRest()
    ran: list[str] = []

    async def account_snapshot() -> dict[str, Any]:
        ran.append("account")
        raise RuntimeError("account_info() returned None")

    async def positions_snapshot() -> dict[str, Any]:
        ran.append("positions")
        return {"positions": [], "orders": []}

    async def history_orders(_from: Any, _to: Any) -> dict[str, Any]:
        ran.append("history_orders")
        return {"orders": [], "deals": []}

    async def history_positions(_from: Any, _to: Any) -> dict[str, Any]:
        ran.append("history_positions")
        return {"positions": []}

    engine = SyncEngine(
        rest,  # type: ignore[arg-type]
        None,
        account_snapshot=account_snapshot,
        positions_snapshot=positions_snapshot,
        history_orders=history_orders,
        history_positions=history_positions,
    )
    messages, handler_id = _capture_warnings()
    try:
        await engine.handle_sync_request()  # must not raise
    finally:
        logger.remove(handler_id)
    assert ran == ["account", "positions", "history_orders", "history_positions"]
    assert [b["kind"] for b in rest.sent] == ["positions"]
    assert "WARNING" in "".join(messages)


# ----------------------------------------------------------------------
# driver broker-link detection (IPC up != broker up)
# ----------------------------------------------------------------------
def test_refresh_terminal_none_is_broker_disconnected(tmp_path, monkeypatch):
    driver = Mt5Driver(BridgeSettings(_env_file=None, data_dir=tmp_path))
    driver._connected = True
    driver._set_state("CONNECTED")
    monkeypatch.setattr(driver, "run", lambda job, op=None, **_k: job(SimpleNamespace(terminal_info=lambda: None)))
    info = driver.refresh_terminal()
    assert info is not None and info["connected"] is False
    assert driver.broker_connected is False
    assert driver._state == "TERMINAL_ERROR"
    assert driver.connection_state_dict()["broker_connected"] is False
    assert driver.connection_state_dict()["connected"] is True  # IPC still up — reported separately


def test_note_broker_disconnected_and_connected_move_state(tmp_path):
    driver = Mt5Driver(BridgeSettings(_env_file=None, data_dir=tmp_path))
    driver._connected = True
    driver._set_state("CONNECTED")
    driver.note_broker_disconnected("account_info() returned None")
    assert driver.broker_connected is False
    assert driver._state == "TERMINAL_ERROR"
    driver.note_broker_connected()
    assert driver.broker_connected is True
    assert driver._state == "CONNECTED"


def test_connect_job_broker_down_is_terminal_error_not_connected(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, mt5_retries=1)
    driver = Mt5Driver(settings)
    fake_mt5 = SimpleNamespace(
        shutdown=lambda: None,
        initialize=lambda **_k: True,
        last_error=lambda: (0, "ok"),
        version=lambda: (500, 4000, "2026-01-01"),
        terminal_info=lambda: SimpleNamespace(connected=False, name="MetaTrader 5"),
        account_info=lambda: SimpleNamespace(login=12345),
        symbols_get=list,
        symbol_info_tick=lambda _s: None,
    )
    summary = driver._connect_job(fake_mt5)
    assert summary["ok"] is True  # IPC attached + account present
    assert summary["broker_connected"] is False
    assert driver.broker_connected is False
    assert driver._state == "TERMINAL_ERROR"


# ----------------------------------------------------------------------
# resolver: empty inventory never cached; heal invalidation re-reads
# ----------------------------------------------------------------------
def _symbol_row(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=name,
        path=name,
        visible=True,
        selected=True,
        trade_mode=4,
        digits=2,
        point=0.01,
        spread=10,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        trade_contract_size=100.0,
        currency_base="XAU",
        currency_profit="USD",
    )


class _MutableSource:
    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self.symbols_get_calls = 0

    def symbols_get(self) -> list[SimpleNamespace]:
        self.symbols_get_calls += 1
        return list(self.rows)

    def symbol_info(self, name: str) -> SimpleNamespace | None:
        return next((r for r in self.rows if r.name == name), None)

    def symbol_select(self, _name: str, _enable: bool = True) -> bool:
        return True


def test_resolver_empty_inventory_not_cached_then_gold_resolves():
    source = _MutableSource()  # broker link down: symbols_get() empty
    resolver = SymbolResolver(SymbolInventory(source))  # type: ignore[arg-type]
    result = resolver.resolve("XAUUSD")
    assert result.status is ResolutionStatus.NOT_FOUND
    assert resolver.cache_state()["cached"] is False  # empty snapshot not poisoned into the TTL cache
    source.rows = [_symbol_row("XAUUSDm")]  # broker link back
    result = resolver.resolve("XAUUSD")
    assert result.status is ResolutionStatus.RESOLVED
    assert result.exact_symbol == "XAUUSDm"


def test_resolver_invalidate_drops_inventory_snapshot():
    source = _MutableSource()
    source.rows = [_symbol_row("XAUUSDm")]
    inventory = SymbolInventory(source)  # type: ignore[arg-type]
    resolver = SymbolResolver(inventory)
    assert resolver.resolve("XAUUSD").exact_symbol == "XAUUSDm"
    calls = source.symbols_get_calls
    resolver.invalidate()
    source.rows = [_symbol_row("XAUUSD")]  # different broker after reconnect
    assert resolver.resolve("XAUUSD").exact_symbol == "XAUUSD"
    assert source.symbols_get_calls > calls
