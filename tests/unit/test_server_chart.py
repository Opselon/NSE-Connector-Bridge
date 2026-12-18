"""Unit tests for the chart protocol (CONTRACT v1 §17.1).

Label: unit. No MT5 — fetchers are fakes; shapes, limits, error
codes, deltas and the rate budget are pure.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nse_bridge.server.chart import (
    CHART_MAX_COUNT,
    CHART_MAX_SUBSCRIPTIONS,
    ChartError,
    ChartErrorCode,
    ChartRateLimiter,
    ChartService,
    build_chart_data_frame,
    build_chart_error_frame,
    build_chart_tick_frame,
    validate_chart_request,
)
from nse_bridge.server.uuid7 import new_uuid7_str
from nse_bridge.symbols.inventory import SymbolInventory
from nse_bridge.symbols.resolver import SymbolResolver

pytestmark = pytest.mark.unit


def _candles(n=3):
    return [
        {
            "time": f"2026-11-16T00:{15 * i:02d}:00",
            "open": 1.10,
            "high": 1.11,
            "low": 1.09,
            "close": 1.105,
            "tick_volume": 100 + i,
        }
        for i in range(n)
    ]


def _service(**overrides):
    calls: dict[str, int] = {"candles": 0}

    def fetch_candles(symbol, timeframe, count, from_, to):
        calls["candles"] += 1
        if symbol == "UNKNOWN":
            raise ChartError(ChartErrorCode.SYMBOL_NOT_FOUND, "no such symbol")
        return _candles(min(count, 3))

    def fetch_ticks(symbol, count, from_, to):
        return [{"time_ms": "2026-11-16T19:53:00.034", "bid": 1.10042, "ask": 1.10043}]

    def ensure_market_watch(symbol):
        if symbol == "UNKNOWN":
            raise ChartError(ChartErrorCode.SYMBOL_NOT_FOUND, "no such symbol")

    kwargs = {
        "fetch_candles": fetch_candles,
        "fetch_ticks": fetch_ticks,
        "ensure_market_watch": ensure_market_watch,
    }
    kwargs.update(overrides)
    service = ChartService(**kwargs)
    service._calls = calls  # type: ignore[attr-defined]
    return service


@pytest.mark.unit
def test_validate_chart_request_ok_and_normalized():
    # Symbol case is PRESERVED (broker names can be case-sensitive,
    # frames echo the requested symbol verbatim); only stripped.
    # Timeframe is uppercased (contract enum).
    assert validate_chart_request(" eurusd ", "m15", 100) == ("eurusd", "M15", 100)
    assert validate_chart_request("Gold#", "M15", 100) == ("Gold#", "M15", 100)


@pytest.mark.unit
def test_validate_chart_request_bad_timeframe():
    with pytest.raises(ChartError) as excinfo:
        validate_chart_request("EURUSD", "M99", 100)
    assert excinfo.value.code == ChartErrorCode.UNSUPPORTED_TIMEFRAME


@pytest.mark.unit
def test_validate_chart_request_count_clamped_to_1000():
    # §17.1.3 batching limit; the server pages larger ranges itself.
    assert validate_chart_request("EURUSD", "M15", 5000)[2] == CHART_MAX_COUNT
    assert validate_chart_request("EURUSD", "M15", 0)[2] == 1


@pytest.mark.unit
def test_chart_timeframes_m1_to_mn1():
    for tf in ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1"):
        assert validate_chart_request("EURUSD", tf, 10)[1] == tf


@pytest.mark.unit
def test_handle_request_returns_contract_chart_data():
    service = _service()
    request_id = new_uuid7_str()
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": request_id,
            "symbol": "EURUSD",
            "timeframe": "M15",
            "count": 3,
        }
    )
    assert len(frames) == 1
    frame = frames[0]
    assert frame["type"] == "chart.data"
    assert frame["request_id"] == request_id
    assert frame["subscription_id"] is None
    assert frame["symbol"] == "EURUSD"
    assert frame["complete"] is True and frame["status"] == "ok"
    assert len(frame["candles"]) == 3
    assert frame["candles"][0]["time"] == "2026-11-16T00:00:00"
    assert "received_at" in frame and "broker_time" in frame


@pytest.mark.unit
def test_handle_request_duplicate_id_answered_from_cache():
    service = _service()
    request_id = new_uuid7_str()
    frame = {"type": "chart.request", "request_id": request_id, "symbol": "EURUSD", "timeframe": "M15", "count": 3}
    service.handle_request(frame)
    service.handle_request(frame)
    assert service._calls["candles"] == 1  # never a second MT5 call (§17.1.3)


@pytest.mark.unit
def test_handle_request_unknown_symbol_error_frame():
    service = _service()
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "UNKNOWN",
            "timeframe": "M15",
            "count": 3,
        }
    )
    assert frames[0]["status"] == "error"
    assert frames[0]["error_code"] == "symbol_not_found"
    assert frames[0]["complete"] is False


@pytest.mark.unit
def test_handle_request_with_ticks_returns_tick_frame():
    service = _service()
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "EURUSD",
            "timeframe": "M15",
            "count": 3,
            "include_ticks": True,
        }
    )
    assert len(frames) == 2
    assert frames[1]["type"] == "chart.tick"
    assert frames[1]["ticks"][0]["bid"] == 1.10042


@pytest.mark.unit
def test_subscribe_limit_20_then_subscription_limit_error():
    service = _service()
    for _ in range(CHART_MAX_SUBSCRIPTIONS):
        assert (
            service.handle_subscribe(
                {
                    "type": "chart.subscribe",
                    "subscription_id": new_uuid7_str(),
                    "symbol": "EURUSD",
                    "timeframe": "M15",
                }
            )
            is None
        )
    error = service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": new_uuid7_str(),
            "symbol": "EURUSD",
            "timeframe": "M15",
        }
    )
    assert error is not None
    assert error["error_code"] == "subscription_limit"


@pytest.mark.unit
def test_subscribe_poll_interval_clamped_5_to_3600_default_15():
    service = _service()
    service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "s-low",
            "symbol": "EURUSD",
            "timeframe": "M15",
            "poll_interval_s": 1,
        }
    )
    service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "s-high",
            "symbol": "EURUSD",
            "timeframe": "M15",
            "poll_interval_s": 9999,
        }
    )
    service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "s-default",
            "symbol": "EURUSD",
            "timeframe": "M15",
        }
    )
    subs = service._subscriptions
    assert subs["s-low"].poll_interval_s == 5
    assert subs["s-high"].poll_interval_s == 3600
    assert subs["s-default"].poll_interval_s == 15


@pytest.mark.unit
def test_unsubscribe_unknown_id_is_noop():
    service = _service()
    service.handle_unsubscribe({"type": "chart.unsubscribe", "subscription_id": "nope"})
    assert service.subscription_count == 0


@pytest.mark.unit
def test_build_delta_only_new_and_forming_candles():
    service = _service()
    service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "s1",
            "symbol": "EURUSD",
            "timeframe": "M15",
        }
    )
    sub = service._subscriptions["s1"]
    first = service.build_delta(sub, _candles(3))
    assert len(first) == 3
    # Same candles again: only the still-forming last candle is re-sent.
    again = service.build_delta(sub, _candles(3))
    assert len(again) == 1
    assert again[0]["time"] == "2026-11-16T00:30:00"
    # A new candle arrives: it plus the forming one are sent.
    extended = _candles(3) + [
        {
            "time": "2026-11-16T00:45:00",
            "open": 1.10,
            "high": 1.11,
            "low": 1.09,
            "close": 1.105,
            "tick_volume": 103,
        }
    ]
    third = service.build_delta(sub, extended)
    assert [c["time"] for c in third] == ["2026-11-16T00:30:00", "2026-11-16T00:45:00"]


@pytest.mark.unit
def test_rate_limiter_60_per_minute():
    limiter = ChartRateLimiter(limit_per_minute=60)
    now = 1000.0
    assert all(limiter.allow(now=now) for _ in range(60))
    assert limiter.allow(now=now) is False  # 61st within the minute
    assert limiter.allow(now=now + 61.0) is True  # window slid past


@pytest.mark.unit
def test_rate_limiter_would_allow_does_not_consume():
    # Codex P2: the subscription poll pre-checked with allow() and the
    # enqueue charged the same frame again — one poll consumed 2 budget
    # entries per frame (4 for data+ticks). would_allow() is the
    # non-consuming pre-check; only allow() (inside _enqueue_chart)
    # records a frame.
    limiter = ChartRateLimiter(limit_per_minute=60)
    now = 1000.0
    assert limiter.would_allow(now=now) is True
    assert limiter.would_allow(now=now) is True  # repeated pre-checks cost nothing
    assert all(limiter.allow(now=now) for _ in range(60))
    assert limiter.would_allow(now=now) is False  # budget exhausted
    assert limiter.would_allow(now=now + 61.0) is True  # window slid past
    assert limiter.allow(now=now + 61.0) is True


@pytest.mark.unit
def test_chart_error_frame_shape():
    frame = build_chart_error_frame(
        request_id="r1",
        subscription_id=None,
        symbol="EURUSD",
        timeframe="M15",
        code="market_closed",
        message="market closed",
    )
    assert frame["status"] == "error"
    assert frame["error_code"] == "market_closed"
    assert frame["request_id"] == "r1"
    assert frame["complete"] is False


@pytest.mark.unit
def test_retry_uses_a_new_request_id():
    # §17.1.3: a retry MUST NOT reuse the old request_id.
    assert new_uuid7_str() != new_uuid7_str()


@pytest.mark.unit
def test_chart_data_frame_builder_shape():
    frame = build_chart_data_frame(
        request_id="r1",
        subscription_id=None,
        symbol="EURUSD",
        timeframe="M15",
        candles=_candles(1),
        broker_time="2026-11-16T00:00:00",
    )
    assert frame["type"] == "chart.data"
    assert frame["candles"][0]["tick_volume"] == 100
    tick = build_chart_tick_frame(
        subscription_id="s1",
        request_id=None,
        symbol="EURUSD",
        ticks=[{"time_ms": "2026-11-16T19:53:00.034", "bid": 1.1, "ask": 1.11}],
        broker_time="2026-11-16T19:53:00.034",
    )
    assert tick["type"] == "chart.tick"
    assert tick["ticks"][0]["time_ms"] == "2026-11-16T19:53:00.034"


# ----------------------------------------------------------------------
# canonical → broker symbol resolution (gold alias)
# ----------------------------------------------------------------------
def _broker_row(name, *, base, quote, contract_size):
    return SimpleNamespace(
        name=name,
        currency_base=base,
        currency_profit=quote,
        trade_contract_size=contract_size,
        digits=2,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        trade_mode=4,
        trade_calc_mode=3,
    )


class _FakeSymbolSource:
    def __init__(self, rows):
        self.rows = list(rows)

    def symbols_get(self):
        return list(self.rows)

    def symbol_info(self, name):
        for row in self.rows:
            if row.name.upper() == name.upper():
                return row
        return None

    def symbol_select(self, name, enable=True):
        return True


def _alias_service(*rows, mt5_known=None):
    """ChartService with a REAL resolver over a fake inventory.

    Records every symbol the fetchers/Market-Watch prerequisite were
    called with — MT5 must only ever see the exact broker name.
    ``ensure_market_watch`` simulates MT5 ``symbol_info``: it raises
    ``symbol_not_found`` for names the terminal does not know
    (``mt5_known``, defaulting to the inventory row names; pass a
    superset to model hidden symbols ``symbols_get()`` omits).
    """
    calls = {"ensure": [], "candles": [], "ticks": []}
    known = {row.name for row in rows} if mt5_known is None else set(mt5_known)

    def fetch_candles(symbol, timeframe, count, from_, to):
        calls["candles"].append(symbol)
        return _candles(min(count, 3))

    def fetch_ticks(symbol, count, from_, to):
        calls["ticks"].append(symbol)
        return [{"time_ms": "2026-11-16T19:53:00.034", "bid": 2640.0, "ask": 2640.5}]

    def ensure_market_watch(symbol):
        calls["ensure"].append(symbol)
        if symbol not in known:
            raise ChartError(
                ChartErrorCode.SYMBOL_NOT_FOUND,
                f"symbol {symbol!r} does not exist on this broker/terminal",
            )

    service = ChartService(
        fetch_candles=fetch_candles,
        fetch_ticks=fetch_ticks,
        ensure_market_watch=ensure_market_watch,
        symbol_resolver=SymbolResolver(SymbolInventory(_FakeSymbolSource(rows))),
    )
    service._alias_calls = calls  # type: ignore[attr-defined]
    return service


def _gold_row(name="GOLD#", contract_size=100.0):
    return _broker_row(name, base="XAU", quote="USD", contract_size=contract_size)


@pytest.mark.unit
def test_chart_request_xauusd_resolves_to_gold_alias():
    service = _alias_service(_gold_row())
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
            "include_ticks": True,
        }
    )
    # MT5 saw only the exact broker name...
    assert service._alias_calls == {"ensure": ["GOLD#"], "candles": ["GOLD#"], "ticks": ["GOLD#"]}
    # ...while frames echo the requested canonical symbol verbatim.
    assert frames[0]["symbol"] == "XAUUSD"
    assert frames[0]["broker_symbol"] == "GOLD#"
    assert frames[0]["status"] == "ok" and len(frames[0]["candles"]) == 3
    assert frames[1]["type"] == "chart.tick"
    assert frames[1]["symbol"] == "XAUUSD"
    assert frames[1]["broker_symbol"] == "GOLD#"


@pytest.mark.unit
def test_chart_request_xauusd_resolves_to_suffixed_variant():
    service = _alias_service(_gold_row("XAUUSDm", contract_size=10.0))
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
        }
    )
    # Sole mini candidate is accepted (preference is not a hard gate).
    assert service._alias_calls["candles"] == ["XAUUSDm"]
    assert frames[0]["symbol"] == "XAUUSD"
    assert frames[0]["broker_symbol"] == "XAUUSDm"


@pytest.mark.unit
def test_chart_subscribe_stores_broker_symbol_for_poll():
    service = _alias_service(_gold_row())
    error = service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "sub-gold",
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "include_ticks": True,
        }
    )
    assert error is None
    sub = service._subscriptions["sub-gold"]
    assert sub.symbol == "XAUUSD"  # echoed in frames
    assert sub.broker_symbol == "GOLD#"  # used for every MT5 poll
    # No fetch at subscribe time.
    assert service._alias_calls == {"ensure": [], "candles": [], "ticks": []}


@pytest.mark.unit
def test_chart_ambiguous_without_discriminator_fails_closed():
    # Both variants carry the canonical contract size, so even the
    # canonical preference cannot separate them.
    service = _alias_service(
        _gold_row("XAUUSD.a", contract_size=100.0),
        _gold_row("XAUUSDm", contract_size=100.0),
    )
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert frames[0]["status"] == "error"
    assert frames[0]["error_code"] == "symbol_not_found"
    assert frames[0]["symbol"] == "XAUUSD"
    assert "XAUUSD.a" in frames[0]["error_message"]
    assert "XAUUSDm" in frames[0]["error_message"]
    assert "broker_symbol" not in frames[0]
    # Fail-closed: no MT5 fetch was attempted with a guessed name.
    assert service._alias_calls == {"ensure": [], "candles": [], "ticks": []}
    # Subscribe refuses the same way and registers nothing.
    error = service.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "sub-amb",
            "symbol": "XAUUSD",
            "timeframe": "M5",
        }
    )
    assert error is not None
    assert error["error_code"] == "symbol_not_found"
    assert service.subscription_count == 0


@pytest.mark.unit
def test_chart_ambiguous_canonical_preference_picks_standard_contract():
    # Standard (100) + mini (10), server sent no discriminator: the
    # canonical preference resolves exactly the standard variant.
    service = _alias_service(
        _gold_row("XAUUSD.a", contract_size=100.0),
        _gold_row("XAUUSDm", contract_size=10.0),
    )
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert service._alias_calls["candles"] == ["XAUUSD.a"]
    assert frames[0]["symbol"] == "XAUUSD"
    assert frames[0]["broker_symbol"] == "XAUUSD.a"


@pytest.mark.unit
def test_chart_expected_contract_size_disambiguates_and_is_hard():
    service = _alias_service(
        _gold_row("XAUUSD.a", contract_size=100.0),
        _gold_row("XAUUSDm", contract_size=10.0),
    )
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
            "expected_contract_size": 10,
        }
    )
    assert service._alias_calls["candles"] == ["XAUUSDm"]
    assert frames[0]["broker_symbol"] == "XAUUSDm"
    # Explicit expectation matching nothing: hard failure, no fetch.
    service2 = _alias_service(_gold_row("GOLD#", contract_size=10.0))
    frames2 = service2.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
            "expected_contract_size": 100,
        }
    )
    assert frames2[0]["error_code"] == "symbol_not_found"
    assert "GOLD#" in frames2[0]["error_message"]
    assert service2._alias_calls["candles"] == []


@pytest.mark.unit
def test_chart_not_found_symbol_readable_error_no_candle_fetch():
    service = _alias_service(_broker_row("EURUSD", base="EUR", quote="USD", contract_size=100000.0))
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert frames[0]["status"] == "error"
    assert frames[0]["error_code"] == "symbol_not_found"
    assert frames[0]["symbol"] == "XAUUSD"
    assert "does not exist" in frames[0]["error_message"]
    # The verbatim name is probed once via Market Watch (hidden-symbol
    # caveat); MT5 symbol_info refuses it, so no candle/tick fetch.
    assert service._alias_calls == {"ensure": ["XAUUSD"], "candles": [], "ticks": []}


@pytest.mark.unit
def test_chart_hidden_exact_broker_name_absent_from_inventory_is_served():
    # symbols_get() omits GOLD# but MT5 symbol_info knows it: the
    # exact requested name must be probed, not rejected sight unseen.
    service = _alias_service(
        _broker_row("EURUSD", base="EUR", quote="USD", contract_size=100000.0),
        mt5_known={"EURUSD", "GOLD#"},
    )
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "GOLD#",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert service._alias_calls["ensure"] == ["GOLD#"]
    assert service._alias_calls["candles"] == ["GOLD#"]
    assert frames[0]["status"] == "ok"
    assert frames[0]["symbol"] == "GOLD#"
    assert frames[0]["broker_symbol"] == "GOLD#"
    # Same for a hidden bare canonical/exact name, via subscribe+poll
    # storage: subscription registers with the verbatim broker name.
    service2 = _alias_service(mt5_known={"EURUSD"})
    error = service2.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "sub-hidden",
            "symbol": "EURUSD",
            "timeframe": "M15",
        }
    )
    assert error is None
    assert service2._subscriptions["sub-hidden"].broker_symbol == "EURUSD"


@pytest.mark.unit
def test_chart_verbatim_eurusd_unchanged():
    service = _alias_service(
        _broker_row("EURUSD", base="EUR", quote="USD", contract_size=100000.0),
        _broker_row("EURUSDm", base="EUR", quote="USD", contract_size=10000.0),
    )
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "EURUSD",
            "timeframe": "M15",
            "count": 3,
        }
    )
    # Verbatim inventory match wins over the suffixed variant.
    assert service._alias_calls["candles"] == ["EURUSD"]
    assert frames[0]["symbol"] == "EURUSD"
    assert frames[0]["broker_symbol"] == "EURUSD"


@pytest.mark.unit
def test_chart_case_sensitive_broker_name_preserved():
    service = _alias_service(_gold_row("Gold#"))
    frames = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert service._alias_calls["ensure"] == ["Gold#"]
    assert service._alias_calls["candles"] == ["Gold#"]
    assert frames[0]["broker_symbol"] == "Gold#"
    # Exact broker name requested directly also survives verbatim.
    frames2 = service.handle_request(
        {
            "type": "chart.request",
            "request_id": new_uuid7_str(),
            "symbol": "Gold#",
            "timeframe": "M5",
            "count": 3,
        }
    )
    assert frames2[0]["symbol"] == "Gold#"
    assert frames2[0]["broker_symbol"] == "Gold#"
