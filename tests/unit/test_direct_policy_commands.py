"""Unit tests for the §14.2 direct policy commands (GAP-3 follow-up).

``trade_trailing_stop`` / ``trade_break_even`` wire the v2 command
path to the EXISTING policy service: a direct command installs a
ticket-scoped rule, the 2 s poll executor performs the (tighten-only)
moves, and every executed move lands in the policy-move ledger. No
MT5 — the same fake-MT5 harness as ``test_policy_move_reporting.py``.

Fail-closed contract under test: an un-installable rule (unknown
ticket, non-positive distance, negative offset, missing policy
service) is a REJECTED command — never an ack promising a rule that
will not run. Label: unit.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.engine.registry import all_commands, find
from nse_bridge.errors import BridgeError, ErrorCode
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.server.commands import (
    SERVER_ALLOWLIST_V2,
    SOURCE_TOOL,
    V2_ONLY_OPERATIONS,
    CommandExecutor,
    CommandState,
    CommandValidator,
    parse_envelope,
)
from nse_bridge.server.policy import PolicyService
from nse_bridge.server.queue import BoundedPendingQueue
from nse_bridge.server.rest import Entitlements
from nse_bridge.server.uuid7 import new_uuid7_str

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
DEVICE = "dev-1"
ACCOUNT = "12345678901"


# ---------------------------------------------------------------------------
# allowlist / source-tool / registry coverage
# ---------------------------------------------------------------------------
def test_v2_allowlist_and_source_tool_cover_direct_ops():
    for op in ("trailing_stop", "break_even"):
        assert op in SERVER_ALLOWLIST_V2
        assert op in V2_ONLY_OPERATIONS  # refused under v1
    assert SOURCE_TOOL["trailing_stop"] == "trade_trailing_stop"
    assert SOURCE_TOOL["break_even"] == "trade_break_even"


def test_registry_lists_direct_policy_tools():
    """The registry entries are what the manifest advertises — the
    server's manifest gate matches trade_trailing_stop /
    trade_break_even against the stored device manifest (§17.4)."""
    names = {c.name for c in all_commands()}
    for tool in ("trade_trailing_stop", "trade_break_even"):
        assert tool in names
        spec = find(tool)
        assert spec is not None and spec.number in (92, 93)
        assert spec.request_model is not None


# ---------------------------------------------------------------------------
# envelope parsing (§6.3 step 1 — shape violations are malformed)
# ---------------------------------------------------------------------------
def _frame(op: dict, protocol: str = "2") -> dict:
    issued = NOW - timedelta(minutes=1)
    return {
        "type": "command",
        "command_id": new_uuid7_str(),
        "account_id": ACCOUNT,
        "device_id": DEVICE,
        "protocol_version": protocol,
        "operation": op,
        "issued_at": issued.isoformat().replace("+00:00", "Z"),
        "expires_at": (issued + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "idempotency_key": "same-as-command-id",
    }


def test_parse_envelope_trailing_stop_carries_distance():
    env = parse_envelope(_frame({"type": "trailing_stop", "ticket": "9000001", "trailing_distance": 0.0020}))
    assert env.operation_type == "trailing_stop"
    assert env.trailing_distance == 0.0020


def test_parse_envelope_trailing_stop_requires_positive_distance():
    with pytest.raises(ValueError):
        parse_envelope(_frame({"type": "trailing_stop", "ticket": "9000001"}))
    with pytest.raises(ValueError):
        parse_envelope(_frame({"type": "trailing_stop", "ticket": "9000001", "trailing_distance": 0}))


def test_parse_envelope_break_even_offset_rules():
    env = parse_envelope(_frame({"type": "break_even", "ticket": "9000001", "break_even_offset": 0.0002}))
    assert env.break_even_offset == 0.0002
    # 0 is legal: SL exactly to entry.
    env0 = parse_envelope(_frame({"type": "break_even", "ticket": "9000001", "break_even_offset": 0}))
    assert env0.break_even_offset == 0.0
    with pytest.raises(ValueError):
        parse_envelope(_frame({"type": "break_even", "ticket": "9000001", "break_even_offset": -0.001}))


# ---------------------------------------------------------------------------
# fake MT5 harness (same shape as test_policy_move_reporting.py)
# ---------------------------------------------------------------------------
class _FakeMt5:
    TRADE_ACTION_DEAL = 0
    TRADE_ACTION_PENDING = 1
    TRADE_ACTION_SLTP = 2
    TRADE_ACTION_MODIFY = 3
    TRADE_ACTION_REMOVE = 4
    TRADE_ACTION_CLOSE_BY = 5
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_TIME_SPECIFIED = 1

    def __init__(self, positions=None):
        self.positions = {p.ticket: p for p in (positions or [])}
        self.sent_requests: list[dict] = []

    def positions_get(self, ticket=None, symbol=None):
        if ticket is not None:
            p = self.positions.get(int(ticket))
            return [p] if p is not None else []
        return list(self.positions.values())

    def symbol_info(self, name):
        return SimpleNamespace(name=name, point=0.00001, digits=5, trade_tick_size=0.00001, filling_mode=3)

    def symbol_info_tick(self, symbol):
        return SimpleNamespace(time=int(time.time()), bid=1.1050, ask=1.1052, last=1.1051, volume=10, flags=0)

    def account_info(self):
        return SimpleNamespace(login=123456, trade_mode=0, margin_mode=2)

    def terminal_info(self):
        return SimpleNamespace(trade_allowed=True)

    def last_error(self):
        return (0, "")

    def shutdown(self):
        pass

    def order_check(self, request):
        return SimpleNamespace(
            retcode=0,
            balance=1.0,
            equity=1.0,
            profit=0.0,
            margin=0.0,
            margin_free=1.0,
            margin_level=0.0,
            comment="Done",
            request=dict(request),
        )

    def order_send(self, request):
        self.sent_requests.append(dict(request))
        if request.get("action") == self.TRADE_ACTION_SLTP:
            self.positions[request["position"]].sl = float(request["sl"])
            self.positions[request["position"]].tp = float(request["tp"])
        return SimpleNamespace(retcode=10009, order=0, deal=0, price=0.0, volume=0.0, comment="")


def _position(ticket=9000001, symbol="EURUSD", type_=0, volume=0.1, sl=0.0, tp=0.0):
    return SimpleNamespace(
        ticket=ticket,
        symbol=symbol,
        type=type_,
        volume=volume,
        price_open=1.1000,
        price_current=1.1050,
        sl=sl,
        tp=tp,
        profit=0.0,
        swap=0.0,
        commission=0.0,
        magic=888101,
        comment="",
        time=int(time.time()) - 60,
    )


def _ctx(fake, tmp_path) -> BridgeContext:
    settings = BridgeSettings(_env_file=None, data_dir=tmp_path, log_dir=str(tmp_path / "logs"), magic=888101)
    driver = Mt5Driver(settings)
    driver._mt5 = fake
    driver._connected = True
    return BridgeContext(settings=settings, driver=driver)


def _service(ctx) -> PolicyService:
    return PolicyService(ctx, telemetry=None, move_store=None)


# ---------------------------------------------------------------------------
# install + executor behaviour
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_install_trailing_rule_and_executor_moves_stop(tmp_path):
    fake = _FakeMt5(positions=[_position(sl=0.0)])
    ctx = _ctx(fake, tmp_path)
    service = _service(ctx)
    installed = service.install_direct_rule(
        9000001, "trailing", rule_id="direct-test-trailing", trailing_distance=0.0020
    )
    # The result says what was installed — ticket, kind, and the
    # price→points conversion (0.0020 price / 0.00001 point = 200).
    assert installed["installed"] is True
    assert installed["ticket"] == 9000001
    assert installed["kind"] == "trailing"
    assert installed["symbol"] == "EURUSD"
    assert installed["point"] == pytest.approx(0.00001)
    assert installed["params"]["distance_points"] == pytest.approx(200.0)

    position = fake.positions[9000001]
    records = await service.poll_once([position])
    assert len(records) == 1 and records[0].status == "executed"
    assert records[0].envelope_version == 0  # direct rule — no envelope
    # bid 1.1050 - 0.0020 = 1.1030 (tightens over sl 0.0).
    assert fake.positions[9000001].sl == pytest.approx(1.1030)
    # Trailing persists: at the SAME tick the second poll is a no-op
    # (no_tighter_stop refusals are the steady state — never appended).
    records2 = await service.poll_once([fake.positions[9000001]])
    assert records2 == []
    assert (9000001, "trailing") in service.executor._direct_rules
    # Price runs: bid 1.1070 → the next poll tightens again
    # (1.1070 - 0.0020 = 1.1050 > 1.1030).
    fake.symbol_info_tick = lambda symbol: SimpleNamespace(
        time=int(time.time()), bid=1.1070, ask=1.1072, last=1.1071, volume=10, flags=0
    )
    records3 = await service.poll_once([fake.positions[9000001]])
    assert records3 and records3[0].status == "executed"
    assert fake.positions[9000001].sl == pytest.approx(1.1050)


@pytest.mark.asyncio
async def test_install_breakeven_rule_is_one_shot(tmp_path):
    fake = _FakeMt5(positions=[_position(sl=0.0)])
    ctx = _ctx(fake, tmp_path)
    service = _service(ctx)
    installed = service.install_direct_rule(
        9000001, "breakeven", rule_id="direct-test-breakeven", break_even_offset=0.0
    )
    assert installed["params"]["offset_points"] == 0.0
    assert installed["params"]["trigger_points"] == 1.0

    position = fake.positions[9000001]
    records = await service.poll_once([position])
    # bid 1.1050 vs entry 1.1000 → in profit; SL lands exactly on entry.
    assert records[0].status == "executed"
    assert fake.positions[9000001].sl == pytest.approx(1.1000)
    # One-shot: the rule retires after its move executes.
    assert (9000001, "breakeven") not in service.executor._direct_rules
    records2 = await service.poll_once([fake.positions[9000001]])
    assert records2 == []  # nothing left to do


def test_uninstallable_rules_rejected_not_acked(tmp_path):
    fake = _FakeMt5(positions=[_position(sl=0.0)])
    ctx = _ctx(fake, tmp_path)
    service = _service(ctx)
    # Unknown ticket: fetch_position raises TICKET_NOT_FOUND — the
    # command is rejected, never acknowledged.
    with pytest.raises(BridgeError) as excinfo:
        service.install_direct_rule(424242, "trailing", rule_id="direct-x", trailing_distance=0.0020)
    assert excinfo.value.code is ErrorCode.TICKET_NOT_FOUND
    # Non-positive distance is a validation failure.
    with pytest.raises(BridgeError) as excinfo:
        service.install_direct_rule(9000001, "trailing", rule_id="direct-x", trailing_distance=0.0)
    assert excinfo.value.code is ErrorCode.VALIDATION
    # Negative offset is a validation failure.
    with pytest.raises(BridgeError) as excinfo:
        service.install_direct_rule(9000001, "breakeven", rule_id="direct-x", break_even_offset=-0.001)
    assert excinfo.value.code is ErrorCode.VALIDATION
    # Nothing was installed by any of the failed attempts.
    assert service.executor._direct_rules == {}


# ---------------------------------------------------------------------------
# command-path wiring (dispatch → ctx policy service)
# ---------------------------------------------------------------------------
def _validator():
    return CommandValidator(
        DEVICE,
        get_account_id=lambda: ACCOUNT,
        entitlements=Entitlements(position_manager=True, auto_trade=True),
        clock=lambda: NOW,
    )


def _executor(ctx):
    return CommandExecutor(
        ctx, _validator(), results_queue=BoundedPendingQueue(16, "test/direct-results"), clock=lambda: NOW
    )


def test_dispatch_trailing_stop_installs_rule_through_ctx_policy(tmp_path):
    fake = _FakeMt5(positions=[_position(sl=0.0)])
    ctx = _ctx(fake, tmp_path)
    ctx.policy_service = _service(ctx)
    executor = _executor(ctx)
    execution, result = executor.execute(
        _frame(
            {
                "type": "trailing_stop",
                "ticket": "9000001",
                "trailing_distance": 0.0020,
            }
        )
    )
    assert execution.state is CommandState.COMPLETED
    assert result["status"] == "executed"
    assert result["source_tool"] == "trade_trailing_stop"
    payload = result["payload"]
    assert payload["installed"] is True and payload["ticket"] == 9000001
    assert payload["params"]["distance_points"] == pytest.approx(200.0)
    # The rule is live in the executor's poll store.
    assert (9000001, "trailing") in ctx.policy_service.executor._direct_rules


def test_dispatch_without_policy_service_fails_closed(tmp_path):
    ctx = _ctx(_FakeMt5(positions=[_position(sl=0.0)]), tmp_path)
    # No ctx.policy_service — the dispatch must refuse, not ack.
    executor = _executor(ctx)
    execution, result = executor.execute(_frame({"type": "break_even", "ticket": "9000001", "break_even_offset": 0.0}))
    assert execution.state is CommandState.FAILED
    assert result["error"]["code"] == "VALIDATION_ERROR"
    assert "policy service is not available" in result["error"]["cause"]


def test_dispatch_rejects_missing_distance_at_parse(tmp_path):
    """A missing/non-positive trailing_distance is a SHAPE violation:
    parse_envelope refuses it as Malformed (§6.3 step 1) — the command
    never reaches dispatch, let alone MT5."""
    ctx = _ctx(_FakeMt5(positions=[_position(sl=0.0)]), tmp_path)
    ctx.policy_service = _service(ctx)
    executor = _executor(ctx)
    execution, result = executor.execute(_frame({"type": "trailing_stop", "ticket": "9000001"}))
    assert execution.state is CommandState.FAILED
    assert result["error"]["code"] == "Malformed"
    assert ctx.policy_service.executor._direct_rules == {}
