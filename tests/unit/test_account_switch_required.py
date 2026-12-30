"""409 account_switch_required: pause sync, never dead-letter.

Regression for the 2026-12-28 freeze: the server answered sync batches
with HTTP 409 ``account_switch_required`` (device bound to another MT5
account, switch unconfirmed), the Bridge had no such code, classified
it ``malformed_response`` (terminal) and dead-lettered 505 batches in
one day while trade sync stayed frozen since Dec 25.
"""

from __future__ import annotations

from typing import Any

import pytest

from nse_bridge.server.errors import ServerError, ServerErrorCode, parse_error_response
from nse_bridge.server.rest import SyncAck
from nse_bridge.server.sync import SYNC_MAX_ATTEMPTS, SyncEngine

pytestmark = pytest.mark.unit


def test_parse_409_account_switch_required_is_not_malformed():
    err = parse_error_response(409, {"error": {"code": "account_switch_required", "message": "confirm switch"}})
    assert err.code is ServerErrorCode.ACCOUNT_SWITCH_REQUIRED
    assert err.http_status == 409
    assert err.is_account_switch_required
    assert not err.is_fatal_auth


def test_parse_409_unknown_code_stays_malformed():
    err = parse_error_response(409, {"error": {"code": "something_else"}})
    assert err.code is ServerErrorCode.MALFORMED_RESPONSE
    assert not err.is_account_switch_required


class SwitchRest:
    """Fails with 409 until ``switch_confirmed`` flips, then acks."""

    def __init__(self) -> None:
        self.switch_confirmed = False
        self.sent: list[dict[str, Any]] = []
        self.calls = 0

    async def send_batch(self, batch: dict[str, Any]) -> SyncAck:
        self.calls += 1
        if not self.switch_confirmed:
            raise parse_error_response(
                409,
                {"error": {"code": "account_switch_required", "message": "confirm switch"}},
            )
        self.sent.append(batch)
        return SyncAck(accepted=True, batch_id=batch["batch_id"])


@pytest.mark.asyncio
async def test_409_pauses_without_dead_letter_or_attempt_burn_then_resumes():
    rest = SwitchRest()
    engine = SyncEngine(rest, None)
    batch = engine.enqueue("history_orders", {"orders": [{"ticket": 1}], "deals": []})
    engine.enqueue("account", {"account": {"login": "2"}, "terminal": {}})

    # Far more flushes than the dead-letter bound: nothing may
    # dead-letter, no attempt may burn, order is preserved.
    for _ in range(SYNC_MAX_ATTEMPTS + 3):
        sent, failed = await engine.flush()
        assert (sent, failed) == (0, 1)
    assert engine.dead_letter_count() == 0
    assert engine.attempts_for(batch["batch_id"]) == 0
    assert engine.pending_count() == 2
    assert engine.account_switch_required is True
    state = engine.sync_state()
    assert state["paused"] is True
    assert state["pause_reason"] == "account_switch_required"
    assert state["account_switch_message"] == "confirm switch"

    # User confirms the switch server-side: next probe resumes and
    # drains the queue in order, clearing the visible pause state.
    rest.switch_confirmed = True
    sent, failed = await engine.flush()
    assert (sent, failed) == (2, 0)
    assert engine.pending_count() == 0
    assert engine.dead_letter_count() == 0
    assert engine.account_switch_required is False
    assert engine.sync_state()["paused"] is False


@pytest.mark.asyncio
async def test_malformed_still_dead_letters():
    class MalformedRest:
        async def send_batch(self, batch: dict[str, Any]) -> SyncAck:
            raise ServerError(ServerErrorCode.MALFORMED_RESPONSE, "rejected")

    engine = SyncEngine(MalformedRest(), None)
    engine.enqueue("history_orders", {"orders": [], "deals": [{"ticket": 9}]})
    sent, failed = await engine.flush()
    assert (sent, failed) == (0, 1)
    assert engine.dead_letter_count() == 1
    assert engine.account_switch_required is False
