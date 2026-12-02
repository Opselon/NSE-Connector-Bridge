"""Unit tests for TradeExecMetrics pre-check accounting (Fix 5a/5b).

Label: unit. No MT5 — exercises nse_bridge.engine.common directly.

Live symptom that motivated this: 4 real operations reported
``orders_sent: 8, done: 8, avg_dispatch_ms: 0.0`` with
``retcodes: {"0": 4, "10009": 4}`` — each operation was counted
twice (a passing order_check retcode 0 + the send retcode 10009),
and every duration was a literal 0.0.
"""

from __future__ import annotations

import pytest

from nse_bridge.engine.common import TradeExecMetrics

pytestmark = pytest.mark.unit


def test_precheck_does_not_count_as_a_dispatch():
    """record_precheck increments only ``prechecks``: orders_sent,
    done, the dispatch-time totals and retcodes are untouched, but
    the check stays visible in ``recent`` with its real duration."""
    metrics = TradeExecMetrics()
    metrics.record_precheck("order_check", 12.5, 0, {"op": "modify_sl_tp", "symbol": "EURUSD"})

    snapshot = metrics.to_dict()
    assert snapshot["orders_sent"] == 0
    assert snapshot["done"] == 0
    assert snapshot["rejected"] == 0
    assert snapshot["unknown"] == 0
    assert snapshot["prechecks"] == 1
    assert snapshot["avg_dispatch_ms"] == 0.0
    assert snapshot["max_dispatch_ms"] == 0.0
    assert snapshot["retcodes"] == {}
    assert len(snapshot["recent"]) == 1
    event = snapshot["recent"][0]
    # As with record(), the detail dict's "op" (the real operation
    # being checked) wins over the "order_check" metric op in the
    # event — the marker that this is a pre-check, not a dispatch,
    # is outcome == "precheck".
    assert event["op"] == "modify_sl_tp"
    assert event["outcome"] == "precheck"
    assert event["retcode"] == 0
    assert event["duration_ms"] == 12.5
    assert event.get("symbol") == "EURUSD"


def test_four_real_operations_count_once():
    """Replay of the live symptom: 4 pre-checks (retcode 0) + 4
    sends (retcode 10009, non-zero durations) must report 4 sent,
    4 done, prechecks 4, retcodes without the check 0s, and a
    non-zero average dispatch time."""
    metrics = TradeExecMetrics()
    for _ in range(4):
        metrics.record_precheck("order_check", 3.0, 0, {"op": "modify_sl_tp", "symbol": "EURUSD"})
        metrics.record("modify_sl_tp", "done", 25.0, 10009, {"ticket": 2001})

    snapshot = metrics.to_dict()
    assert snapshot["orders_sent"] == 4
    assert snapshot["done"] == 4
    assert snapshot["prechecks"] == 4
    assert snapshot["retcodes"] == {"10009": 4}
    assert snapshot["avg_dispatch_ms"] == 25.0
    assert snapshot["max_dispatch_ms"] == 25.0


def test_to_dict_keeps_all_existing_fields():
    """Additive-only: the prechecks field is added, no existing
    metric field is renamed or removed. The rebase onto #53 keeps
    #54's separate ``order_checks`` counter alongside ``prechecks``
    (both counters, both to_dict keys — see common.py)."""
    snapshot = TradeExecMetrics().to_dict()
    assert set(snapshot) == {
        "orders_sent",
        "done",
        "rejected",
        "unknown",
        "prechecks",
        "order_checks",
        "avg_dispatch_ms",
        "max_dispatch_ms",
        "retcodes",
        "recent",
    }
