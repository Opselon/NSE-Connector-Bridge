"""Unit tests for the live-endpoint fixes: server_channel configured
check (Fix 1) and OpenAPI / /commands envelope (Fix 6).

Label: unit. No MT5 — exercises the local API via TestClient with a
stub driver. No live network: the disconnected-probe path is never
hit (the no-token case warns before probing; the connected case skips
the probe; the empty-base case is unconfigured before probing).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from nse_bridge.api.app import create_app
from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.mt5.driver import Mt5Driver

pytestmark = pytest.mark.unit

SYMBOL_TARGETS = (
    "get_symbol_info",
    "get_symbol_price",
    "get_symbol_tick_size",
    "get_symbol_point",
    "get_symbol_digits",
    "get_symbol_spread",
    "get_symbol_trading_sessions",
    "get_symbol_trade_constraints",
    "get_market_tick",
    "get_market_bid",
    "get_market_ask",
    "get_market_last_price",
    "get_market_depth",
    "get_market_spread_history",
    "get_market_tick_volume",
)


@pytest.fixture
def client(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    app = create_app(ctx)
    test_client = TestClient(app, raise_server_exceptions=False)
    yield test_client, ctx, app
    driver.disconnect()


def _auth(ctx):
    return {"X-API-Key": ctx.settings.local_api_key}


def _checks(http, ctx):
    resp = http.post("/api/v1/run_connection_checks", headers=_auth(ctx))
    assert resp.status_code == 200, resp.text
    return {c["id"]: c for c in resp.json()["data"]["checks"]}


def test_server_channel_warn_without_token(client):
    http, ctx, _app = client
    check = _checks(http, ctx)["server_channel"]
    assert check["status"] == "warn"
    assert "Not configured" in check["detail"]


def test_server_channel_ok_when_token_and_connected(client):
    http, ctx, _app = client
    ctx.settings.server_token = "dummy-token"
    ctx.server_channel_state["connected"] = True
    check = _checks(http, ctx)["server_channel"]
    assert check["status"] == "ok"
    assert "wss://bridge.nexusverse.space/api/v1/connector/ws" in check["detail"]


def test_server_channel_warn_when_genuinely_unconfigured(client):
    http, ctx, _app = client
    ctx.settings.server_token = "dummy-token"
    ctx.settings.server_base_url = ""
    ctx.settings.server_url = ""
    assert ctx.settings.resolved_server_ws_url == "/api/v1/connector/ws"
    check = _checks(http, ctx)["server_channel"]
    assert check["status"] == "warn"
    assert "Not configured" in check["detail"]


def test_diagnostics_server_url_configured_follows_token(client):
    http, ctx, _app = client
    resp = http.get("/api/v1/diagnostics/report", headers=_auth(ctx))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["settings"]["server_url_configured"] is False
    ctx.settings.server_token = "dummy-token"
    resp = http.get("/api/v1/diagnostics/report", headers=_auth(ctx))
    assert resp.json()["data"]["settings"]["server_url_configured"] is True


def test_openapi_description_shows_93_commands(client):
    _http, _ctx, app = client
    assert "93 NSE bridge commands" in app.openapi()["info"]["description"]


def test_symbol_endpoints_have_typed_bodies(client):
    _http, _ctx, app = client
    schema = app.openapi()
    for name in SYMBOL_TARGETS:
        op = schema["paths"][f"/api/v1/{name}"]["post"]
        body_schema = op["requestBody"]["content"]["application/json"]["schema"]
        assert body_schema.get("additionalProperties") is not True, name
        assert "$ref" in body_schema or "anyOf" in body_schema, name
    assert "SymbolRequest" in schema["components"]["schemas"]
    assert "SpreadHistoryRequest" in schema["components"]["schemas"]


def test_commands_envelope_has_total(client):
    http, ctx, _app = client
    resp = http.get("/api/v1/commands", headers=_auth(ctx))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert sorted(data.keys()) == ["commands", "total"]
    assert data["total"] == 93
    assert len(data["commands"]) == 93
    by_name = {c["name"]: c for c in data["commands"]}
    # The overlay models show up here too (not just in /openapi.json).
    assert by_name["get_symbol_price"]["request_model"] == "SymbolRequest"
    assert by_name["get_market_spread_history"]["request_model"] == "SpreadHistoryRequest"


def test_symbol_endpoint_validates_body(client):
    http, ctx, _app = client
    resp = http.post("/api/v1/get_symbol_price", headers=_auth(ctx), json={})
    assert resp.status_code == 422
    resp = http.post("/api/v1/get_symbol_price", headers=_auth(ctx), json={"symbol": 123})
    assert resp.status_code == 422
    resp = http.post(
        "/api/v1/get_market_spread_history",
        headers=_auth(ctx),
        json={"symbol": "EURUSD", "minutes": 0},
    )
    assert resp.status_code == 422
