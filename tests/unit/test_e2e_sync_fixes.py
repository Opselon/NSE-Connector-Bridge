"""Unit regression tests for E2E server-bridge sync, OpenAPI, chart, and telemetry fixes."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from nse_bridge.api.app import create_app
from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext, TradeExecMetrics
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus
from nse_bridge.realtime.channel import ServerChannel
from nse_bridge.server.chart import ChartService
from nse_bridge.server.commands import CommandExecutor, CommandValidator

pytestmark = pytest.mark.unit


def test_typed_symbol_and_market_models_return_422_on_empty_body(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    app = create_app(ctx)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        headers = {"X-API-Key": settings.local_api_key}
        for endpoint in ("get_symbol_info", "get_market_tick", "get_market_spread_history"):
            resp = client.post(f"/api/v1/{endpoint}", json={}, headers=headers)
            assert resp.status_code == 422, f"{endpoint}: {resp.text}"
            assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
        spec = app.openapi()
        schemas = spec["components"]["schemas"]
        assert "symbol" in schemas["SymbolRequest"]["properties"]
        assert "minutes" in schemas["SpreadHistoryRequest"]["properties"]
    finally:
        driver.disconnect()


def test_trade_metrics_separates_order_checks_from_orders_sent():
    metrics = TradeExecMetrics()
    metrics.record_order_check()
    metrics.record_order_check()
    metrics.record("order_send", "done", 12.345, 10009, {"symbol": "EURUSD"})
    snap = metrics.to_dict()
    assert snap["order_checks"] == 2
    assert snap["orders_sent"] == 1
    assert snap["done"] == 1
    assert snap["avg_dispatch_ms"] == 12.35


def test_command_executor_recent_falls_back_to_cause_and_recovery(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    recent_ex = CommandExecutor(ctx, CommandValidator("dev-1", get_account_id=lambda: None))
    exec_obj = type(
        "Exec", (), {"command_id": "cmd-1", "state": type("St", (), {"value": "FAILED"})(), "history": []}
    )()
    recent_ex._record_recent(
        {"operation": {"type": "modify_pending"}},
        exec_obj,  # type: ignore[arg-type]
        {
            "status": "rejected",
            "error": {"code": "INVALID_STOPS", "cause": "SL too close", "recovery": "Widen stop"},
        },
    )
    assert recent_ex.recent_executions()[0]["error_message"] == "SL too close"
    driver.disconnect()


def test_chart_service_staggers_burst_subscriptions():
    now = 100.0
    svc = ChartService(fetch_candles=lambda *a: [], clock=lambda: now)
    for idx in range(5):
        err = svc.handle_subscribe(
            {
                "type": "chart.subscribe",
                "subscription_id": f"sub-{idx}",
                "symbol": "EURUSD",
                "timeframe": "M1",
                "poll_interval_s": 30,
            }
        )
        assert err is None
    next_times = sorted(sub.next_poll_at for sub in svc._subscriptions.values())
    assert next_times == [100.0, 101.5, 103.0, 104.5, 106.0]


def test_channel_attaches_journal_and_records_ws_rtt(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    ch = ServerChannel(ctx, EventBus())
    ch._ensure_components()
    assert ch.sync_engine is not None
    assert ch.sync_engine.journal is not None

    ch._last_hb_sent_mono = 10.0
    ch._note_heartbeat_received("ws")
    assert isinstance(ctx.server_channel_state["ws_rtt_ms"], float)
    # Merged semantics (PR #53 Fix 8 + #54 E2E): the local send→receive
    # measurement is diagnostic-only (state["ws_rtt_ms"]); _last_rtt_ms
    # feeds the heartbeat payload and is set only from a server echo of
    # sent_at_ms / client_time — with no echo it stays None.
    assert ch._last_rtt_ms is None
    assert "last_rtt_ms" not in ctx.server_channel_state
    driver.disconnect()


@pytest.mark.asyncio
async def test_channel_heartbeat_frame_carries_client_time_sent_at_ms_and_rtt(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    settings.heartbeat_interval_s = 0.05
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    ch = ServerChannel(ctx, EventBus())
    ch._last_rtt_ms = 42.5
    ch._last_heartbeat_reply_at = 1e18

    sent_frames: list[dict] = []

    class FakeWs:
        async def send(self, payload: str) -> None:
            sent_frames.append(json.loads(payload))
            if len(sent_frames) >= 1:
                raise RuntimeError("stop loop after first frame")

        async def close(self, **_kwargs) -> None:
            pass

    await ch._heartbeat_loop(FakeWs())
    assert len(sent_frames) == 1
    frame = sent_frames[0]
    assert frame["type"] == "heartbeat"
    assert isinstance(frame["client_time"], str)
    assert isinstance(frame["sent_at_ms"], int)
    assert frame["rtt_ms"] == 42.5
    driver.disconnect()


@pytest.mark.asyncio
async def test_connection_checks_uses_resolved_ws_url_when_server_url_empty(tmp_path):
    settings = BridgeSettings(
        _env_file=None,
        data_dir=tmp_path,
        log_dir=str(tmp_path / "logs"),
        server_base_url="https://bridge.example.invalid",
        server_url="",
        server_token="test-secret-1234",
    )
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    ctx.server_channel_state["connected"] = True
    app = create_app(ctx)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        headers = {"X-API-Key": settings.local_api_key}
        resp = client.post("/api/v1/run_connection_checks", json={}, headers=headers)
        assert resp.status_code == 200, resp.text
        checks = {c["id"]: c for c in resp.json()["data"]["checks"]}
        assert checks["server_channel"]["status"] == "ok"
        assert "wss://bridge.example.invalid/api/v1/connector/ws" in checks["server_channel"]["detail"]
    finally:
        driver.disconnect()


@pytest.mark.asyncio
async def test_status_poller_does_not_raise_when_zero_subscribers(tmp_path):
    from nse_bridge.realtime.bus import status_poller

    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    bus = EventBus()
    stop = asyncio.Event()
    task = asyncio.create_task(status_poller(ctx, bus, stop))
    await asyncio.sleep(0.05)
    stop.set()
    await task
    driver.disconnect()
