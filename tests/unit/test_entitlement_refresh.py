"""Unit tests for entitlement refresh (2026-12-30 incident).

Label: unit. No MT5, no network — httpx.MockTransport answers.

Incident: enrolment ran 11 s BEFORE the demo MT5 account bound, so
the enrol-time validate-key snapshot had auto_trade/position_manager
=false (the demo carve-out needs a bound demo account) while the
server resolved them live as true. The Bridge rejected a
server-authorized SELL locally with AutoTradeNotEnabled until a
manual restart. Entitlements must therefore refresh periodically
while REGISTERED and immediately on account bind/switch, with
fail-closed staleness semantics.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus
from nse_bridge.realtime.channel import ServerChannel
from nse_bridge.server.enrolment import EnrolmentManager
from nse_bridge.server.rest import Entitlements, RestClient

KEY = "nsek_" + "e" * 44

pytestmark = pytest.mark.unit


def _validate_response(*, auto_trade: bool) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "valid": True,
            "user_id": "user-1",
            "subscription": {"active": True, "plan": "demo"},
            "entitlements": {
                "history_sync": True,
                "ai_coach": False,
                "position_manager": auto_trade,
                "auto_trade": auto_trade,
                "max_devices": 3,
                "max_accounts": 2,
            },
        },
    )


class _Server:
    """Mock Platform whose entitlements/failures the test flips live."""

    def __init__(self) -> None:
        self.auto_trade = False
        self.validate_status = 200
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        if request.url.path.endswith("validate-key"):
            if self.validate_status != 200:
                return httpx.Response(
                    self.validate_status,
                    json={"error": {"code": "key_revoked" if self.validate_status in (401, 403) else "internal"}},
                )
            return _validate_response(auto_trade=self.auto_trade)
        if request.url.path.endswith("manifest"):
            return httpx.Response(200, json={"accepted": True, "manifest_hash": "deadbeef"})
        return httpx.Response(200, json={"registered": True, "session_expires_at": "2099-01-01T00:00:00Z"})

    def count(self, suffix: str) -> int:
        return sum(1 for path in self.calls if path.endswith(suffix))


def _manager(server: _Server, **manager_kwargs):
    settings = BridgeSettings(
        _env_file=None,
        server_base_url="http://127.0.0.1:1",
        environment="test",
        server_token=KEY,
        device_id="dev-1",
    )

    async def _no_sleep(_delay: float) -> None:
        return None

    rest = RestClient(settings, "dev-1", transport=httpx.MockTransport(server.handler), sleep=_no_sleep)
    ctx = BridgeContext(settings=settings, driver=Mt5Driver(settings))
    manager = EnrolmentManager(ctx, rest, retry_base_s=0.05, jitter=False, **manager_kwargs)
    return manager, rest, ctx


async def _wait_until(predicate, *, what: str, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_event_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


async def test_refresh_picks_up_entitlements_granted_after_bind():
    """The incident, fixed: enrol before bind (auto_trade=false), the
    account binds, the server now grants auto_trade — one refresh
    must pick it up without a restart or re-registration."""
    server = _Server()  # auto_trade False at enrol (account unbound)
    manager, rest, ctx = _manager(server)
    assert await manager.enrol_once() is True
    await manager.wait_for_manifest()
    assert rest.entitlements.auto_trade is False

    server.auto_trade = True  # account bound → demo carve-out applies
    assert await manager.refresh_entitlements() is True
    assert rest.entitlements.auto_trade is True
    assert rest.entitlements.position_manager is True
    assert ctx.validate_key_result["entitlements"]["auto_trade"] is True
    assert manager.to_dict()["entitlements"]["auto_trade"] is True
    # Refresh is validate-key only — the device session is untouched.
    assert server.count("register-device") == 1
    assert manager.state == "registered"
    await rest.close()


async def test_periodic_refresh_while_registered():
    """The supervisor re-resolves entitlements on its own cadence —
    no event trigger, no restart."""
    server = _Server()
    manager, rest, _ctx = _manager(server, entitlement_refresh_s=0.05)
    assert await manager.enrol_once() is True
    stop = asyncio.Event()
    task = asyncio.create_task(manager.run(stop))
    try:
        server.auto_trade = True
        await _wait_until(lambda: rest.entitlements.auto_trade, what="periodic entitlement refresh")
        assert server.count("validate-key") >= 2
        assert server.count("register-device") == 1
        assert manager.state == "registered"
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5.0)
    await rest.close()


async def test_request_entitlement_refresh_wakes_supervisor_immediately():
    """Account bind/switch trigger: with a 1 h periodic interval the
    request alone must drive the refresh."""
    server = _Server()
    manager, rest, _ctx = _manager(server, entitlement_refresh_s=3600.0)
    # Not honoured before REGISTERED (enrolment resolves fresh values).
    assert manager.request_entitlement_refresh("account_bind") is False
    assert await manager.enrol_once() is True
    stop = asyncio.Event()
    task = asyncio.create_task(manager.run(stop))
    try:
        await asyncio.sleep(0.1)  # supervisor parked in REGISTERED
        server.auto_trade = True
        assert manager.request_entitlement_refresh("account_bind") is True
        await _wait_until(lambda: rest.entitlements.auto_trade, what="triggered entitlement refresh")
        assert server.count("register-device") == 1
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5.0)
    await rest.close()


async def test_transient_refresh_failure_keeps_last_known_within_stale_bound():
    """A 5xx refresh failure must not widen permissions — and inside
    the staleness bound it keeps the last known values rather than
    killing trading on a blip. State stays REGISTERED for retries."""
    server = _Server()
    server.auto_trade = True
    manager, rest, _ctx = _manager(server)
    assert await manager.enrol_once() is True
    assert rest.entitlements.auto_trade is True

    server.validate_status = 503
    assert await manager.refresh_entitlements() is False
    assert rest.entitlements.auto_trade is True  # last known, unchanged
    assert manager.state == "registered"
    await rest.close()


async def test_transient_refresh_failure_past_stale_bound_fails_closed():
    """Past ENTITLEMENT_MAX_STALE_S without a successful refresh the
    cached entitlements reset to secure defaults — the Bridge must
    not keep authorizing trades on possibly-revoked permissions —
    and the next successful refresh restores them."""
    server = _Server()
    server.auto_trade = True
    manager, rest, _ctx = _manager(server, entitlement_max_stale_s=0.0)
    assert await manager.enrol_once() is True
    assert rest.entitlements.auto_trade is True
    manager._entitlements_refreshed_at = time.monotonic() - 10.0  # aged cache

    server.validate_status = 503
    assert await manager.refresh_entitlements() is False
    assert rest.entitlements == Entitlements()  # all disabled
    assert manager.state == "registered"  # refresh keeps retrying

    server.validate_status = 200
    assert await manager.refresh_entitlements() is True
    assert rest.entitlements.auto_trade is True
    await rest.close()


async def test_fatal_auth_refresh_failure_clears_entitlements_and_terminal_fails():
    """401/403 on refresh: entitlements cleared at once, key
    terminal-fails (§3.1 — no retry with the same key)."""
    server = _Server()
    server.auto_trade = True
    manager, rest, ctx = _manager(server)
    assert await manager.enrol_once() is True
    assert rest.entitlements.auto_trade is True

    server.validate_status = 401
    assert await manager.refresh_entitlements() is False
    assert rest.entitlements == Entitlements()
    assert ctx.validate_key_result is None
    assert manager.state == "failed_auth"
    await rest.close()


async def test_reset_for_new_key_clears_entitlements_immediately():
    """The old key's entitlements must not authorize anything under a
    new key before it enrols."""
    server = _Server()
    server.auto_trade = True
    manager, rest, _ctx = _manager(server)
    assert await manager.enrol_once() is True
    assert rest.entitlements.auto_trade is True

    manager.reset_for_new_key()
    assert rest.entitlements == Entitlements()
    assert manager.state == "not_configured"
    await rest.close()


class _FakeEnrolment:
    def __init__(self) -> None:
        self.refresh_reasons: list[str] = []

    def request_entitlement_refresh(self, reason: str = "account_change") -> bool:
        self.refresh_reasons.append(reason)
        return True


async def test_channel_account_bind_and_switch_request_entitlement_refresh():
    """Heartbeat login observation: first bind and switch both ask
    enrolment to re-resolve entitlements; an unchanged login (every
    other heartbeat tick) asks for nothing."""
    settings = BridgeSettings(
        _env_file=None,
        server_base_url="http://127.0.0.1:1",
        environment="test",
        server_token=KEY,
        device_id="dev-1",
    )
    ctx = BridgeContext(settings=settings, driver=Mt5Driver(settings))
    fake = _FakeEnrolment()
    channel = ServerChannel(ctx, EventBus(), enrolment=fake)

    channel._note_bound_login(None)  # no account yet
    assert fake.refresh_reasons == []
    channel._note_bound_login("12345")  # first bind (the incident)
    assert fake.refresh_reasons == ["account_bind"]
    channel._note_bound_login("12345")  # steady-state heartbeat
    channel._note_bound_login("12345")
    assert fake.refresh_reasons == ["account_bind"]
    channel._note_bound_login("67890")  # account switch
    assert fake.refresh_reasons == ["account_bind", "account_switch"]
    channel._note_bound_login(None)  # disconnect: no refresh
    assert fake.refresh_reasons == ["account_bind", "account_switch"]
    channel._note_bound_login("67890")  # rebind after disconnect
    assert fake.refresh_reasons == ["account_bind", "account_switch", "account_bind"]
