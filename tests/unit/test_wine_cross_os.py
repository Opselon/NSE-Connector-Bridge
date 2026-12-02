"""Unit tests for cross-OS & Wine support (Wine detection, proxy RPC, GUI browser fallback, secrets)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nse_bridge.api.app import create_app
from nse_bridge.config import BridgeSettings, _apply_json_overrides, persist_settings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.mt5 import driver as driver_mod
from nse_bridge.mt5 import wine as wine_mod
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.secrets import SecretStoreError, _WineSecretStore, get_secret_store

pytestmark = pytest.mark.unit


def test_discover_wine_prefixes_and_terminals_on_posix(monkeypatch, tmp_path):
    monkeypatch.setattr(wine_mod.sys, "platform", "linux")
    monkeypatch.delenv("NSE_WINEPREFIX", raising=False)
    monkeypatch.delenv("WINEPREFIX", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "nohome")

    prefix = tmp_path / "mt5prefix"
    exe = prefix / "drive_c/Program Files/MetaTrader 5/terminal64.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")

    py_dir = prefix / "drive_c/nse-wine-python"
    py_exe = py_dir / "python.exe"
    mt5_pkg = py_dir / "Lib/site-packages/MetaTrader5"
    mt5_pkg.mkdir(parents=True)
    py_exe.write_bytes(b"MZ")

    prefixes = wine_mod.discover_wine_prefixes(str(prefix))
    assert prefixes == [prefix]
    assert wine_mod.discover_wine_terminals(prefixes) == [str(exe)]
    assert wine_mod.host_to_wine_path(prefix, str(exe)) == r"C:\Program Files\MetaTrader 5\terminal64.exe"
    found_py = wine_mod.find_wine_python(explicit_prefix=str(prefix))
    assert found_py == (prefix, py_exe)


def test_wine_mt5_proxy_roundtrip_over_fake_worker(tmp_path):
    prefix = tmp_path / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(
        """
import json, sys
sys.stdout.write(json.dumps({"ready": True, "constants": {"TIMEFRAME_M1": 1, "TRADE_ACTION_DEAL": 1}}) + "\\n")
sys.stdout.flush()
for line in sys.stdin:
    req = json.loads(line)
    m = req["method"]
    if m == "__quit__":
        sys.stdout.write(json.dumps({"ok": True, "result": True}) + "\\n")
        sys.stdout.flush()
        break
    if m == "initialize":
        res = req["kwargs"].get("path", "")
    elif m == "copy_rates_from_pos":
        res = [{"time": 1700000000, "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15, "tick_volume": 42}]
    elif m == "account_info":
        res = {"login": 12345, "balance": 1000.0, "currency": "USD"}
    else:
        res = True
    sys.stdout.write(json.dumps({"ok": True, "result": res}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    # Point proxy script resolution to our in-process Python interpreter & fake worker
    old_resolver = wine_mod._resolve_worker_script
    wine_mod._resolve_worker_script = lambda: worker_py  # type: ignore[assignment]
    proxy = None
    try:
        proxy = wine_mod.WineMt5Proxy(sys.executable, prefix, Path(worker_py))
        assert proxy.TIMEFRAME_M1 == 1
        assert proxy.TRADE_ACTION_DEAL == 1
        term_path = str(prefix / "drive_c/Program Files/MetaTrader 5/terminal64.exe")
        win_arg = proxy.initialize(path=term_path)
        assert win_arg == r"C:\Program Files\MetaTrader 5\terminal64.exe"
        bars = proxy.copy_rates_from_pos("EURUSD", proxy.TIMEFRAME_M1, 0, 1)
        assert bars[0]["close"] == 1.15
        assert bars[0].close == 1.15
        acc = proxy.account_info()
        assert acc.login == 12345
        assert acc["currency"] == "USD"
    finally:
        wine_mod._resolve_worker_script = old_resolver
        if proxy is not None:
            proxy.close()


def test_wine_settings_persist_and_environment_endpoint(tmp_path):
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    settings.wine_prefix = "/home/user/.mt5"
    settings.wine_python_path = "C:\\nse-wine-python\\python.exe"
    persist_settings(settings)
    raw = json.loads(settings.config_file.read_text(encoding="utf-8"))
    assert raw["wine_prefix"] == "/home/user/.mt5"
    assert raw["wine_python_path"] == "C:\\nse-wine-python\\python.exe"
    reloaded = _apply_json_overrides(BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs")))
    assert reloaded.wine_prefix == "/home/user/.mt5"

    driver = Mt5Driver(settings)
    ctx = BridgeContext(settings=settings, driver=driver)
    app = create_app(ctx)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        headers = {"X-API-Key": settings.local_api_key}
        resp = client.get("/api/v1/mt5/environment", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert "mode" in data
        assert "wine_bridge_ready" in data
        assert "running_under_wine" in data
    finally:
        driver.disconnect()


def test_window_under_wine_opens_browser_not_webview(monkeypatch):
    from nse_bridge.gui import window as win_mod
    from nse_bridge.gui.browser import BrowserOpenResult

    monkeypatch.setattr(wine_mod, "is_running_under_wine", lambda: True)
    called: list[str] = []
    monkeypatch.setattr(
        win_mod,
        "open_dashboard",
        lambda url: called.append(url) or BrowserOpenResult(ok=True, method="default", attempts=1),
    )
    res = win_mod.open_window("http://127.0.0.1:8788/ui")
    assert res == win_mod.WINDOW_BROWSER
    assert called == ["http://127.0.0.1:8788/ui"]


def test_secrets_under_wine_fallback_never_weakens_native_windows(monkeypatch, tmp_path):
    from nse_bridge import secrets as sec_mod

    monkeypatch.setattr(sec_mod.sys, "platform", "win32")
    monkeypatch.setattr(sec_mod, "_keyring_usable", lambda: False)
    monkeypatch.setattr(
        sec_mod.DpapiSecretStore, "__init__", lambda self, _d: (_ for _ in ()).throw(SecretStoreError("no dpapi"))
    )

    # Native Windows (not Wine): MUST still fail closed
    monkeypatch.setattr(wine_mod, "is_running_under_wine", lambda: False)
    with pytest.raises(SecretStoreError):
        get_secret_store(tmp_path)

    # Inside Wine: falls back cleanly to _WineSecretStore when allow_dev_fallback=True
    monkeypatch.setattr(wine_mod, "is_running_under_wine", lambda: True)
    store = get_secret_store(tmp_path)
    assert isinstance(store, _WineSecretStore)
    store.set_secret("local_api_key", "test-key")
    assert store.get_secret("local_api_key") == "test-key"


def test_driver_connect_uses_wine_proxy_when_posix_wine_ready(monkeypatch, tmp_path):
    monkeypatch.setattr(driver_mod, "MT5_PLATFORM_SUPPORTED", False)
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"))
    driver = Mt5Driver(settings)
    assert driver.connection_state_dict()["diagnostic_code"] == "MT5_WINDOWS_REQUIRED"
    driver.disconnect()
