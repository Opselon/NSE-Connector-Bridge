"""Wave 40: durable idempotency + action.result server ack.

Label: unit. No MT5 — driver calls are monkeypatched; the durable
queue is a real JSONL file under tmp_path.

Defects pinned here:
1. Idempotency was in-memory only: a Bridge restart forgot every
   unacknowledged terminal result, the Platform re-delivered the
   command, and it executed a SECOND time. The executor now seeds
   its store (and the replay cache) from the durable pending
   queue snapshot, claims each idempotency key in-flight under a
   lock (concurrent redeliveries wait, then answer deduplicated),
   and rechecks the store after acquiring the fence.
2. ``action.result`` had no server ack: the channel deleted the
   durable pending result on socket send, losing it when the
   Platform crashed between send and ingest. The result now stays
   pending until the Platform's ``{type: ack, command_id}``,
   is re-sent on reconnect, and is re-sent again when the ack is
   overdue (ack-timeout sweep).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.common import BridgeContext
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus
from nse_bridge.realtime.channel import ServerChannel
from nse_bridge.reliability.result_store import DurableResultQueue, DurableResultStore
from nse_bridge.server.commands import CommandExecutor, CommandState, CommandValidator
from nse_bridge.server.rest import Entitlements
from nse_bridge.server.uuid7 import new_uuid7_str

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
DEVICE = "dev-1"
ACCOUNT = "12345678901"


def _frame(**overrides):
    issued = NOW - timedelta(minutes=1)
    command_id = new_uuid7_str()
    frame = {
        "type": "command",
        "command_id": command_id,
        "account_id": ACCOUNT,
        "device_id": DEVICE,
        "operation": {"type": "close_position", "ticket": "9000001"},
        "issued_at": issued.isoformat().replace("+00:00", "Z"),
        "expires_at": (issued + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "idempotency_key": command_id,
    }
    frame.update(overrides)
    return frame


def _validator():
    return CommandValidator(
        DEVICE,
        get_account_id=lambda: ACCOUNT,
        entitlements=Entitlements(position_manager=True, auto_trade=True),
        clock=lambda: NOW,
    )


def _ctx(tmp_path: Path):
    settings = BridgeSettings(_env_file=None, server_token="<redacted>", device_id=DEVICE, data_dir=tmp_path)
    return BridgeContext(settings=settings, driver=Mt5Driver(settings))


def _durable_queue(tmp_path: Path) -> DurableResultQueue:
    return DurableResultQueue(32, "test/results", DurableResultStore(tmp_path / "pending_results.jsonl"))


def _counting_close(monkeypatch, calls: list):
    monkeypatch.setattr(
        "nse_bridge.engine.trading.close_position",
        lambda ctx_, ticket, volume=None: (
            calls.append(ticket) or {"status": "done", "ticket": ticket, "retcode": 10009}
        ),
    )


# ----------------------------------------------------------------------
# 1a. Executor rebuilt over the durable queue: replay = zero MT5 calls
# ----------------------------------------------------------------------
def test_rebuilt_executor_over_durable_queue_replay_never_reexecutes(tmp_path, monkeypatch):
    calls: list[int] = []
    _counting_close(monkeypatch, calls)
    queue = _durable_queue(tmp_path)
    executor = CommandExecutor(_ctx(tmp_path), _validator(), results_queue=queue, clock=lambda: NOW)
    frame = _frame()
    execution, result = executor.execute(frame)
    assert execution.state is CommandState.COMPLETED
    assert result["status"] == "executed"
    assert calls == [9000001]
    # The terminal result is durable-pending (unacked) and carries
    # the stamped idempotency key for the restart seed.
    pending = queue.snapshot()
    assert len(pending) == 1
    assert pending[0]["idempotency_key"] == frame["idempotency_key"]

    # Bridge restart: fresh queue object reloaded from the JSONL
    # file, fresh validator + executor (empty in-memory stores).
    queue2 = _durable_queue(tmp_path)
    assert len(queue2) == 1
    executor2 = CommandExecutor(_ctx(tmp_path), _validator(), results_queue=queue2, clock=lambda: NOW)
    # Platform re-delivers the same command (its result was never acked).
    execution2, result2 = executor2.execute(frame)
    assert execution2.state is CommandState.COMPLETED
    assert result2["status"] == "executed"
    assert result2["deduplicated"] is True
    assert calls == [9000001]  # MT5 was never touched a second time


def test_rebuilt_executor_distinct_key_new_command_id_deduplicates(tmp_path, monkeypatch):
    calls: list[int] = []
    _counting_close(monkeypatch, calls)
    queue = _durable_queue(tmp_path)
    executor = CommandExecutor(_ctx(tmp_path), _validator(), results_queue=queue, clock=lambda: NOW)
    executor.execute(_frame(idempotency_key="key-distinct"))
    assert calls == [9000001]

    queue2 = _durable_queue(tmp_path)
    executor2 = CommandExecutor(_ctx(tmp_path), _validator(), results_queue=queue2, clock=lambda: NOW)
    # Same key under a NEW command_id after the restart: the seeded
    # stamped key still deduplicates it.
    execution, result = executor2.execute(_frame(idempotency_key="key-distinct"))
    assert execution.state is CommandState.COMPLETED
    assert result["deduplicated"] is True
    assert calls == [9000001]


# ----------------------------------------------------------------------
# 1b. Concurrent same-key deliveries: one dispatch, one deduplicated
# ----------------------------------------------------------------------
def test_concurrent_same_key_one_dispatch_one_deduplicated(tmp_path, monkeypatch):
    calls: list[int] = []
    entered = threading.Event()
    release = threading.Event()

    def slow_close(ctx_, ticket, volume=None):
        calls.append(ticket)
        entered.set()
        assert release.wait(timeout=10)
        return {"status": "done", "ticket": ticket, "retcode": 10009}

    monkeypatch.setattr("nse_bridge.engine.trading.close_position", slow_close)
    executor = CommandExecutor(_ctx(tmp_path), _validator(), clock=lambda: NOW)
    frame = _frame()
    outcomes: list[tuple] = []

    def run():
        outcomes.append(executor.execute(frame))

    first = threading.Thread(target=run)
    first.start()
    assert entered.wait(timeout=10)  # first execution is inside MT5 dispatch
    second = threading.Thread(target=run)
    second.start()
    time.sleep(0.3)
    # The second delivery is held by the in-flight claim — it has
    # NOT dispatched a second close while the first is running.
    assert calls == [9000001]
    assert second.is_alive()
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert calls == [9000001]  # exactly one dispatch
    assert len(outcomes) == 2
    deduplicated = [bool(result.get("deduplicated")) for _execution, result in outcomes]
    assert sorted(deduplicated) == [False, True]
    assert all(execution.state is CommandState.COMPLETED for execution, _result in outcomes)
    assert all(result["status"] == "executed" for _execution, result in outcomes)


# ----------------------------------------------------------------------
# 2. Channel: send without ack keeps the entry; ack removes it;
#    overdue ack re-sends
# ----------------------------------------------------------------------
class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, payload: str) -> None:
        self.sent.append(payload)


def _channel(tmp_path: Path) -> ServerChannel:
    settings = BridgeSettings(
        _env_file=None,
        server_token="<redacted>",
        device_id=DEVICE,
        data_dir=tmp_path,
        server_url="ws://127.0.0.1:1/api/v1/connector/ws",
    )
    ctx = BridgeContext(settings=settings, driver=Mt5Driver(settings))
    return ServerChannel(ctx, EventBus())


@pytest.mark.unit
async def test_send_without_ack_keeps_pending_entry_ack_removes_it(tmp_path):
    channel = _channel(tmp_path)
    result = {
        "event_type": "action.result",
        "correlation_id": "cmd-ack-1",
        "status": "executed",
        "payload": {"retcode": 10009},
    }
    channel._pending_results.put(result, item_id="cmd-ack-1")
    channel._enqueue_result(result)
    ws = _FakeWs()
    send_task = asyncio.create_task(channel._send_loop(ws))
    try:
        for _ in range(100):
            if ws.sent:
                break
            await asyncio.sleep(0.01)
        assert len(ws.sent) == 1
        assert json.loads(ws.sent[0])["correlation_id"] == "cmd-ack-1"
        # Sent but NOT acked: the durable entry survives (the old
        # behaviour deleted it here and lost the result on a
        # Platform crash between send and ingest).
        assert len(channel._pending_results) == 1

        # Ack not yet overdue: no spurious re-send.
        sent_at = channel._result_sent_at["cmd-ack-1"]
        assert channel._resend_unacked_results(now=sent_at + channel.result_ack_timeout_s - 1) == 0
        # Ack overdue: the sweep re-queues exactly one re-send.
        assert channel._resend_unacked_results(now=sent_at + channel.result_ack_timeout_s + 1) == 1
        for _ in range(100):
            if len(ws.sent) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(ws.sent) == 2
        assert len(channel._pending_results) == 1  # still pending until ack

        # The Platform ack finally removes the entry.
        await channel._handle_server_message(json.dumps({"type": "ack", "command_id": "cmd-ack-1"}))
        assert len(channel._pending_results) == 0
        assert "cmd-ack-1" not in channel._result_sent_at
        # A duplicate ack is harmless.
        await channel._handle_server_message(json.dumps({"type": "ack", "command_id": "cmd-ack-1"}))
        assert len(channel._pending_results) == 0
        # Batch acks (no command_id) stay informational.
        await channel._handle_server_message(json.dumps({"type": "ack", "batch_id": "b-1"}))
    finally:
        send_task.cancel()
        await asyncio.gather(send_task, return_exceptions=True)
