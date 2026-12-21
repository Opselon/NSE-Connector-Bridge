"""Unit tests for the tick-history window fix (2026-12-21).

Label: unit. No MT5 — a fake MT5 module is injected into the driver.

Root cause pinned here: count mode used
``copy_ticks_from(symbol, datetime.now(UTC), count, COPY_TICKS_ALL)``,
which returns ticks from now FORWARD and is therefore usually empty.
Live evidence 2026-12-21 (Exness-MT5Trial10, broker offset +0h): a
tick was present in only 1 of 4 decision cycles (spread 0.200 at
19:27:15Z, absent 19:26/19:28/19:29), so the server spread check
starved (``spread_unavailable_no_fresh_tick``) while every layer
reported success — the empty result was also never logged.

The fix fetches a ``copy_ticks_range`` window ending at broker-now
(UTC now + measured broker offset), keeps the most recent ``count``
valid (bid/ask > 0) ticks ascending, falls back to
``symbol_info_tick``, and WARNs on an empty/failed result. The
channel poll likewise WARNs (throttled) instead of silently
dropping the tick frame, and fetches ticks even when the candle
delta is empty.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from loguru import logger

from nse_bridge.config import BridgeSettings
from nse_bridge.engine.charts import TicksHistoryRequest, get_chart_ticks_history
from nse_bridge.engine.common import BridgeContext
from nse_bridge.errors import BridgeError
from nse_bridge.mt5.driver import Mt5Driver
from nse_bridge.realtime.bus import EventBus
from nse_bridge.realtime.channel import ServerChannel, _OutboundQueue
from nse_bridge.server.chart import ChartError, ChartService, bind_mt5_fetchers, broker_time_str

pytestmark = pytest.mark.unit


@contextmanager
def _capture_warnings():
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink_id)


def _tick(broker_epoch_s: float, bid: float = 2640.0, ask: float = 2640.2):
    msc = int(broker_epoch_s * 1000)
    return SimpleNamespace(time=msc // 1000, time_msc=msc, bid=bid, ask=ask, last=0.0, volume=1.0, flags=0)


class _FakeMt5:
    """Fake MT5 with real copy_ticks_range window semantics."""

    COPY_TICKS_ALL = -1

    def __init__(self, *, ticks=None, live_tick=None, range_fails=False):
        self.ticks = list(ticks or [])
        self.live_tick = live_tick
        self.range_fails = range_fails
        self.range_calls: list[tuple[str, datetime, datetime]] = []
        self.from_calls: list = []
        self.live_calls: list[str] = []

    def symbol_select(self, name, enable=True):
        return True

    def copy_ticks_range(self, symbol, from_dt, to_dt, flags):
        self.range_calls.append((symbol, from_dt, to_dt))
        if self.range_fails:
            return None
        lo, hi = from_dt.timestamp(), to_dt.timestamp()
        return [t for t in self.ticks if lo <= t.time_msc / 1000.0 <= hi]

    def copy_ticks_from(self, symbol, from_dt, count, flags):
        # The old (broken) count-mode call: ticks from `from_dt`
        # forward. Recorded so tests can prove it is never used.
        self.from_calls.append((symbol, from_dt, count))
        return [t for t in self.ticks if t.time_msc / 1000.0 >= from_dt.timestamp()][:count]

    def symbol_info_tick(self, symbol):
        self.live_calls.append(symbol)
        return self.live_tick

    def last_error(self):
        return (0, "")

    def shutdown(self):
        pass


def _make_ctx(tmp_path, fake: _FakeMt5, *, offset_minutes: int = 0):
    settings = BridgeSettings(
        _env_file=None,
        data_dir=tmp_path,
        log_dir=str(tmp_path / "logs"),
        broker_utc_offset_minutes=offset_minutes,
    )
    driver = Mt5Driver(settings)
    driver._mt5 = fake
    driver._connected = True
    return BridgeContext(settings=settings, driver=driver), driver


def test_count_mode_window_ends_at_broker_now_and_returns_latest(tmp_path):
    offset = 120  # broker 2h ahead of UTC: window must shift with it
    broker_now = time.time() + offset * 60
    # Shuffled, with invalid zero-sided rows mixed in; latest valid
    # tick is 5 s before broker-now.
    ticks = [
        _tick(broker_now - 30, bid=2639.0, ask=2639.2),
        _tick(broker_now - 5, bid=2640.0, ask=2640.2),
        _tick(broker_now - 20, bid=0.0, ask=2639.7),  # invalid: bid 0
        _tick(broker_now - 10, bid=2639.5, ask=0.0),  # invalid: ask 0
        _tick(broker_now - 60, bid=2638.0, ask=2638.2),
        _tick(broker_now - 15, bid=2639.8, ask=2640.0),
    ]
    fake = _FakeMt5(ticks=ticks)
    ctx, driver = _make_ctx(tmp_path, fake, offset_minutes=offset)
    try:
        before = datetime.now(UTC) + timedelta(minutes=offset)
        result = get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=3))
        after = datetime.now(UTC) + timedelta(minutes=offset)
    finally:
        driver.disconnect()

    # copy_ticks_from(now, ...) — the root cause — is never used.
    assert fake.from_calls == []
    # One range call (first window already has >= count valid ticks),
    # ending at broker-now (+ the documented 2-minute end buffer for
    # offset rounding), starting 10 minutes before broker-now.
    assert len(fake.range_calls) == 1
    _symbol, from_dt, to_dt = fake.range_calls[0]
    assert before <= to_dt - timedelta(minutes=2) <= after
    assert to_dt - from_dt == timedelta(minutes=12)
    # Most recent 3 valid ticks, ascending; latest tick is last.
    assert result["received"] == 3
    mscs = [t["time_msc"] for t in result["ticks"]]
    assert mscs == sorted(mscs)
    assert result["ticks"][-1]["bid"] == 2640.0
    assert result["ticks"][-1]["ask"] == 2640.2
    assert all(t["bid"] > 0 and t["ask"] > 0 for t in result["ticks"])


def test_count_mode_escalates_window_until_enough_ticks(tmp_path):
    broker_now = time.time()  # offset 0, as on Exness-MT5Trial10
    ticks = [_tick(broker_now - 7200 - i * 10, bid=2600.0 + i, ask=2600.2 + i) for i in range(5)]
    fake = _FakeMt5(ticks=ticks)
    ctx, driver = _make_ctx(tmp_path, fake)
    try:
        result = get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=3))
    finally:
        driver.disconnect()
    # 10m and 1h windows are empty (ticks are 2h old); 24h hits.
    assert len(fake.range_calls) == 3
    widths = [to_dt - from_dt for _s, from_dt, to_dt in fake.range_calls]
    assert widths == sorted(widths)
    assert result["received"] == 3
    assert result["ticks"][-1]["bid"] == 2600.0  # newest of the old ticks


def test_count_mode_falls_back_to_symbol_info_tick(tmp_path):
    broker_now = time.time()
    live = _tick(broker_now - 2, bid=2641.0, ask=2641.2)
    fake = _FakeMt5(ticks=[], live_tick=live)  # tick history empty
    ctx, driver = _make_ctx(tmp_path, fake)
    try:
        result = get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=100))
    finally:
        driver.disconnect()
    assert fake.live_calls == ["XAUUSD"]
    assert result["received"] == 1
    assert result["ticks"][0]["bid"] == 2641.0
    assert result["ticks"][0]["ask"] == 2641.2


def test_empty_tick_result_warns_not_silent(tmp_path):
    fake = _FakeMt5(ticks=[], live_tick=None)
    ctx, driver = _make_ctx(tmp_path, fake)
    try:
        with _capture_warnings() as warnings:
            result = get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=100))
    finally:
        driver.disconnect()
    assert result == {"symbol": "XAUUSD", "received": 0, "ticks": []}
    assert any("tick history empty" in w and "XAUUSD" in w for w in warnings)


def test_mt5_tick_failure_warns_and_raises(tmp_path):
    fake = _FakeMt5(ticks=[], live_tick=None, range_fails=True)
    ctx, driver = _make_ctx(tmp_path, fake)
    try:
        with _capture_warnings() as warnings, pytest.raises(BridgeError):
            get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=100))
    finally:
        driver.disconnect()
    assert any("tick history failed" in w for w in warnings)


def test_range_mode_default_end_is_broker_now(tmp_path):
    offset = 120
    broker_now = time.time() + offset * 60
    ticks = [_tick(broker_now - 30 - i * 10, bid=2640.0 - i, ask=2640.2 - i) for i in range(5)]
    fake = _FakeMt5(ticks=ticks)
    ctx, driver = _make_ctx(tmp_path, fake, offset_minutes=offset)
    from_utc = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    try:
        before = datetime.now(UTC) + timedelta(minutes=offset)
        result = get_chart_ticks_history(ctx, TicksHistoryRequest(symbol="XAUUSD", count=2, from_utc=from_utc))
        after = datetime.now(UTC) + timedelta(minutes=offset)
    finally:
        driver.disconnect()
    assert len(fake.range_calls) == 1
    _symbol, _from_dt, to_dt = fake.range_calls[0]
    # Default end is broker-now (+ buffer), not UTC now — a UTC end
    # would cut off the freshest 2h of ticks on this broker.
    assert before <= to_dt - timedelta(minutes=2) <= after
    # Tail-sliced to count: the latest ticks in range, ascending.
    assert result["received"] == 2
    assert result["ticks"][-1]["bid"] == 2640.0


def test_tick_time_ms_matches_candle_time_construction():
    # time_ms (ticks) and time (candles) share broker_time_str; the
    # tick string is the candle string plus milliseconds. Pinning
    # this so the two can never drift into different conventions.
    epoch = 1763335980.034
    candle = broker_time_str(epoch, 120)
    tick = broker_time_str(epoch, 120, millis=True)
    # Same wall time, same suffix; the tick only inserts ".034"
    # before the suffix.
    assert tick == candle[:-6] + ".034" + candle[-6:]


def test_fetch_ticks_reads_broker_offset_live(tmp_path):
    # Offset detection updates settings after connect; the fetcher
    # must not stamp time_ms with a bind-time snapshot.
    broker_now = time.time() + 120 * 60
    fake = _FakeMt5(ticks=[_tick(broker_now - 5)])
    ctx, driver = _make_ctx(tmp_path, fake, offset_minutes=0)
    try:
        _candles, fetch_ticks, _ensure = bind_mt5_fetchers(ctx)
        ctx.settings.broker_utc_offset_minutes = 120  # detection lands after bind
        ticks = fetch_ticks("XAUUSD", 100, None, None)
    finally:
        driver.disconnect()
    assert len(ticks) == 1
    assert ticks[0]["bid"] == 2640.0
    expected = broker_time_str(fake.ticks[0].time_msc / 1000.0, 120, millis=True)
    assert ticks[0]["time_ms"] == expected


# ----------------------------------------------------------------------
# Channel poll: tick frame must not be dropped silently
# ----------------------------------------------------------------------


def _make_channel(tmp_path, chart: ChartService) -> ServerChannel:
    settings = BridgeSettings(
        _env_file=None,
        server_base_url="http://127.0.0.1:1",
        environment="test",
        server_token="test-token",
        server_url="ws://127.0.0.1:1/api/v1/connector/ws",
        device_id="dev-1",
        data_dir=tmp_path,
        heartbeat_interval_s=15.0,
    )
    ctx = BridgeContext(settings=settings, driver=Mt5Driver(settings))
    return ServerChannel(ctx, EventBus(), chart_service=chart)


def _subscribe(chart: ChartService):
    chart.handle_subscribe(
        {
            "type": "chart.subscribe",
            "subscription_id": "sub-1",
            "symbol": "XAUUSD",
            "timeframe": "M5",
            "include_ticks": True,
        }
    )
    return chart._subscriptions["sub-1"]


async def test_poll_sends_tick_frame_even_when_candle_delta_empty(tmp_path):
    chart = ChartService(
        fetch_candles=lambda *a, **k: [],
        fetch_ticks=lambda *a, **k: [{"time_ms": "2026-12-21T19:27:15.034", "bid": 2640.0, "ask": 2640.2}],
        ensure_market_watch=None,
    )
    ch = _make_channel(tmp_path, chart)
    await ch._poll_subscription(_subscribe(chart))
    assert ch._outbound.total_queued == 1
    frame = await ch._outbound.get()
    assert frame["type"] == "chart.tick"
    assert frame["ticks"][0]["ask"] - frame["ticks"][0]["bid"] == pytest.approx(0.2)


async def test_poll_empty_ticks_warns_not_silent(tmp_path):
    chart = ChartService(
        fetch_candles=lambda *a, **k: [],
        fetch_ticks=lambda *a, **k: [],
        ensure_market_watch=None,
    )
    ch = _make_channel(tmp_path, chart)
    with _capture_warnings() as warnings:
        await ch._poll_subscription(_subscribe(chart))
    assert ch._outbound.total_queued == 0
    assert any("tick fetch empty" in w and "XAUUSD" in w for w in warnings)


async def test_poll_tick_fetch_error_warns_not_silent(tmp_path):
    def fetch_ticks(*a, **k):
        raise ChartError("market_closed", "no fresh tick data")

    chart = ChartService(fetch_candles=lambda *a, **k: [], fetch_ticks=fetch_ticks, ensure_market_watch=None)
    ch = _make_channel(tmp_path, chart)
    with _capture_warnings() as warnings:
        await ch._poll_subscription(_subscribe(chart))
    assert ch._outbound.total_queued == 0
    assert any("tick fetch failed" in w and "market_closed" in w for w in warnings)


def test_outbound_queue_oldest_chart_drop_warns():
    queue = _OutboundQueue(maxsize=2)
    for i in range(2):
        queue.put_chart({"type": "chart.tick", "symbol": "XAUUSD", "subscription_id": f"sub-{i}"})
    with _capture_warnings() as warnings:
        queue.put_chart({"type": "chart.tick", "symbol": "XAUUSD", "subscription_id": "sub-2"})
    assert any("dropped oldest chart frame" in w and "chart.tick" in w for w in warnings)
