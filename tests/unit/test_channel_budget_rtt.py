"""Unit tests for the adaptive chart budget + heartbeat RTT (Fixes 7/8).

Label: unit. No MT5 — exercises ServerChannel with an injected
ChartService and a stub driver, following the live-endpoint report:
the 60/min chart budget used to drop connect warm-up frames silently,
and heartbeats carried no timing fields so the server's last_rtt_ms
stayed NULL forever.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus
from nse_bridge.realtime.channel import ServerChannel
from nse_bridge.server.chart import ChartService
from nse_bridge.symbols.inventory import SymbolInventory
from nse_bridge.symbols.resolver import SymbolResolver

pytestmark = pytest.mark.unit


def _make_channel(tmp_path: Path) -> tuple[ServerChannel, BridgeContext, ChartService]:
    settings = BridgeSettings(
        _env_file=None,
        server_base_url="http://127.0.0.1:1",
        environment="test",
        server_token="tok-SECRET",
        server_url="ws://127.0.0.1:1/api/v1/connector/ws",
        device_id="dev-1",
        data_dir=tmp_path,
        heartbeat_interval_s=15.0,
    )
    ctx = BridgeContext(settings=settings, driver=Mt5Driver(settings))
    chart = ChartService(fetch_candles=lambda *a, **k: [], fetch_ticks=None, ensure_market_watch=None)
    return ServerChannel(ctx, EventBus(), chart_service=chart), ctx, chart


def _data_frame(sub: str, marker: str) -> dict:
    return {
        "type": "chart.data",
        "request_id": None,
        "subscription_id": sub,
        "symbol": "EURUSD",
        "timeframe": "M15",
        "candles": [{"time": marker}],
        "status": "ok",
    }


async def test_heartbeat_payload_carries_timing_fields(tmp_path: Path):
    ch, _ctx, _chart = _make_channel(tmp_path)
    payload = ch._build_heartbeat_payload()
    assert payload["type"] == "heartbeat"
    assert payload["device_id"] == "dev-1"
    assert isinstance(payload["sent_at_ms"], int) and payload["sent_at_ms"] > 0
    assert "client_time" in payload
    # No RTT measured yet — omitted, never null.
    assert "rtt_ms" not in payload


async def test_bare_heartbeat_reply_measures_no_rtt(tmp_path: Path):
    ch, ctx, _chart = _make_channel(tmp_path)
    await ch._handle_server_message('{"type": "heartbeat"}')
    assert ch._last_rtt_ms is None
    assert ctx.server_channel_state.get("last_rtt_ms") is None


async def test_echoed_sent_at_ms_measures_rtt(tmp_path: Path):
    ch, ctx, _chart = _make_channel(tmp_path)
    sent = ch._build_heartbeat_payload()
    await ch._handle_server_message(json.dumps({"type": "heartbeat", "sent_at_ms": sent["sent_at_ms"]}))
    assert ch._last_rtt_ms is not None
    assert 0 <= ch._last_rtt_ms < 45000
    assert ctx.server_channel_state["last_rtt_ms"] == ch._last_rtt_ms
    # The next heartbeat carries the measured RTT.
    assert ch._build_heartbeat_payload()["rtt_ms"] == ch._last_rtt_ms


async def test_client_time_echo_measures_rtt(tmp_path: Path):
    ch, _ctx, _chart = _make_channel(tmp_path)
    sent = ch._build_heartbeat_payload()
    await ch._handle_server_message(json.dumps({"type": "heartbeat", "client_time": sent["client_time"]}))
    assert ch._last_rtt_ms is not None
    assert 0 <= ch._last_rtt_ms < 45000


async def test_stale_echo_is_ignored(tmp_path: Path):
    ch, _ctx, _chart = _make_channel(tmp_path)
    sent = ch._build_heartbeat_payload()
    await ch._handle_server_message(json.dumps({"type": "heartbeat", "sent_at_ms": sent["sent_at_ms"]}))
    measured = ch._last_rtt_ms
    assert measured is not None
    # sent_at_ms=1 is older than the 45 s session death — ignored.
    await ch._handle_server_message(json.dumps({"type": "heartbeat", "sent_at_ms": 1}))
    assert ch._last_rtt_ms == measured


async def test_chart_coalescing_replaces_pending_delta(tmp_path: Path):
    ch, _ctx, chart = _make_channel(tmp_path)
    used_before = chart.rate_limiter.used
    ch._enqueue_chart(_data_frame("s1", "t1"))
    ch._enqueue_chart(_data_frame("s1", "t2"))  # same sub -> coalesce
    assert ch._outbound.total_queued == 1
    assert ch._chart_coalesced == 1
    assert chart.rate_limiter.used == used_before + 1, "coalesced frame must not consume budget"
    queued = await ch._outbound.get()
    assert queued["candles"][0]["time"] == "t2"  # newest delta kept
    assert "_coalesce_key" not in queued, "no internal key on the wire frame"


async def test_error_frames_do_not_coalesce(tmp_path: Path):
    ch, _ctx, _chart = _make_channel(tmp_path)
    ch._enqueue_chart(_data_frame("s1", "t3"))
    ch._enqueue_chart(
        {
            "type": "chart.data",
            "request_id": None,
            "subscription_id": "s1",
            "symbol": "EURUSD",
            "timeframe": "M15",
            "status": "error",
            "error_code": "x",
        }
    )
    assert ch._outbound.total_queued == 2


async def test_burst_allowance_then_drop_is_counted(tmp_path: Path):
    ch, ctx, chart = _make_channel(tmp_path)
    while ch._outbound.total_queued:
        await ch._outbound.get()
    # Exhaust the sustained budget.
    while chart.rate_limiter.would_allow():
        assert chart.rate_limiter.allow(now=time.monotonic())
    assert chart.rate_limiter.would_allow() is False
    ch._chart_burst_remaining = 2
    ch._chart_burst_deadline = time.monotonic() + 120.0
    ch._enqueue_chart(_data_frame("s2", "b1"))
    ch._enqueue_chart(_data_frame("s3", "b2"))
    assert ch._chart_burst_remaining == 0
    assert ch._outbound.total_queued == 2, "burst frames must go out"
    ch._enqueue_chart(_data_frame("s4", "d1"))  # burst gone -> dropped
    assert ch._chart_dropped == 1
    assert ch._outbound.total_queued == 2, "dropped frame must not queue"
    assert ctx.server_channel_state["chart_frames_dropped"] == 1


async def test_chart_subscribe_poll_resolves_gold_alias(tmp_path: Path):
    # Server subscribes canonical XAUUSD; broker names gold GOLD#.
    # MT5 poll/fetch/ticks must use GOLD#, frames must echo XAUUSD.
    from types import SimpleNamespace

    calls = {"ensure": [], "candles": [], "ticks": []}
    row = SimpleNamespace(
        name="GOLD#",
        currency_base="XAU",
        currency_profit="USD",
        trade_contract_size=100.0,
        digits=2,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        trade_mode=4,
        trade_calc_mode=3,
    )

    class _Source:
        def symbols_get(self):
            return [row]

        def symbol_info(self, name):
            return row if name.upper() == row.name.upper() else None

        def symbol_select(self, name, enable=True):
            return True

    def fetch_candles(symbol, timeframe, count, from_, to):
        calls["candles"].append(symbol)
        return [
            {
                "time": "2026-11-16T00:00:00",
                "open": 2640.0,
                "high": 2641.0,
                "low": 2639.0,
                "close": 2640.5,
                "tick_volume": 100,
            }
        ]

    def fetch_ticks(symbol, count, from_, to):
        calls["ticks"].append(symbol)
        return [{"time_ms": "2026-11-16T00:00:00.034", "bid": 2640.0, "ask": 2640.5}]

    def ensure_market_watch(symbol):
        calls["ensure"].append(symbol)

    ch, _ctx, _chart = _make_channel(tmp_path)
    ch._chart = ChartService(
        fetch_candles=fetch_candles,
        fetch_ticks=fetch_ticks,
        ensure_market_watch=ensure_market_watch,
        symbol_resolver=SymbolResolver(SymbolInventory(_Source())),
    )
    await ch._handle_server_message(
        json.dumps(
            {
                "type": "chart.subscribe",
                "subscription_id": "sub-gold",
                "symbol": "XAUUSD",
                "timeframe": "M5",
                "include_ticks": True,
            }
        )
    )
    assert ch._outbound.total_queued == 0  # silent accept, no error frame
    sub = ch._chart._subscriptions["sub-gold"]
    assert sub.symbol == "XAUUSD"
    assert sub.broker_symbol == "GOLD#"

    await ch._poll_subscription(sub)
    assert calls == {"ensure": ["GOLD#"], "candles": ["GOLD#"], "ticks": ["GOLD#"]}
    data = await ch._outbound.get()
    tick = await ch._outbound.get()
    assert data["type"] == "chart.data"
    assert data["symbol"] == "XAUUSD"
    assert data["broker_symbol"] == "GOLD#"
    assert tick["type"] == "chart.tick"
    assert tick["symbol"] == "XAUUSD"
    assert tick["broker_symbol"] == "GOLD#"
