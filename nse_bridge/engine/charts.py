"""Category 5 — charts & market history (37-45)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from ..errors import BridgeError, ErrorCode
from ..mt5.types import TIMEFRAME_NAMES, build_rate_bar_model
from ..mt5.types import f as _field
from ..timeutil import broker_dt
from .common import BridgeContext
from .registry import command

#: Count-mode tick lookback windows, tried in order until at least
#: ``count`` valid ticks are found. The first window covers the live
#: subscription poll (100 ticks of a liquid symbol arrive in well
#: under 10 minutes); escalation only happens when the symbol is
#: illiquid or the market is closed, in which case each wider window
#: still returns few rows, so the extra calls stay cheap. A liquid
#: symbol never reaches the wide windows because the first one
#: already returns far more than ``count``.
TICK_LOOKBACK_WINDOWS = (
    timedelta(minutes=10),
    timedelta(hours=1),
    timedelta(hours=24),
    timedelta(days=7),
)
#: The range end is broker-now plus this buffer. The measured broker
#: offset is rounded to whole minutes (driver offset detection), so
#: broker-now computed from it can lag true broker time by up to
#: ~30 s; without the buffer the freshest ticks — the whole point of
#: the fetch — could fall just past the window end and be excluded.
TICK_WINDOW_END_BUFFER = timedelta(minutes=2)


def resolve_timeframe(ctx: BridgeContext, timeframe: str | None) -> tuple[int, str]:
    """MT5 timeframe enum + canonical name; VALIDATION error on unknown.

    There is no hardcoded default timeframe: the caller must pass one,
    or the operator must set ``default_timeframe`` explicitly as device
    configuration. An absent timeframe in both places is a validation
    error, never a silent fallback.
    """
    name = (timeframe or ctx.settings.default_timeframe or "").strip().upper()
    if not name:
        raise BridgeError(
            ErrorCode.VALIDATION,
            "No timeframe given and no default_timeframe is configured. "
            "Pass a timeframe (e.g. M1) or set default_timeframe in Settings.",
            details={"supported": list(TIMEFRAME_NAMES)},
            http_status=422,
        )

    def job(mt5: Any):
        return getattr(mt5, f"TIMEFRAME_{name}", None)

    tf = ctx.driver.run(job, op="timeframe_resolve")
    if tf is None:
        raise BridgeError(
            ErrorCode.VALIDATION,
            f"Unknown timeframe '{timeframe}'. Supported: {', '.join(TIMEFRAME_NAMES)}",
            details={"supported": list(TIMEFRAME_NAMES)},
            http_status=422,
        )
    return int(tf), name


def validate_ohlc(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """Structural OHLC validation — drops invalid rows, reports loudly (ported)."""
    kept: list[dict[str, Any]] = []
    dropped = 0
    issues: set[str] = set()
    for b in bars:
        o, h, low, c = b["open"], b["high"], b["low"], b["close"]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (o, h, low, c)):
            issues.add("non_finite")
            dropped += 1
            continue
        if min(o, c) <= 0:
            issues.add("non_positive_price")
            dropped += 1
            continue
        if h < low or h < o or h < c or low > o or low > c:
            issues.add("inverted_ohlc")
            dropped += 1
            continue
        kept.append(b)
    return {
        "kept": kept,
        "dropped": dropped,
        "issues": sorted(issues),
    }


class ChartHistoryRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    timeframe: str = Field("M1", description="M1..M30, H1..H12, D1, W1, MN1")
    count: int = Field(500, ge=1, le=100000)
    from_utc: str | None = Field(None, description="ISO/epoch; switches to range mode")


class BarsResponse(BaseModel):
    symbol: str
    timeframe: str
    requested: int
    received: int
    kept: int
    dropped: int
    issues: list[str] = []
    bars: list[dict[str, Any]]


class TicksHistoryResponse(BaseModel):
    symbol: str
    received: int
    ticks: list[dict[str, Any]]


class TimeframeInfoResponse(BaseModel):
    timeframe: str
    source: str


class AvailableTimeframesResponse(BaseModel):
    timeframes: list[str]
    enum_values: dict[str, int]


class OhlcvResponse(BaseModel):
    symbol: str
    timeframe: str
    count: int
    time: list[int]
    time_utc: list[str | None]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    tick_volume: list[int]


class CapabilitiesNoteResponse(BaseModel):
    available: bool
    items: list[str]
    note: str


class ChartActiveInfoResponse(BaseModel):
    symbol: str
    timeframe: str
    symbol_selected: bool
    last_tick_utc: str | None = None
    note: str


class MultiTimeframeResponse(BaseModel):
    symbol: str
    count: int
    series: dict[str, list[dict[str, Any]]]
    dropped_by_timeframe: dict[str, int]


@command(
    "get_chart_history",
    number=37,
    category="charts",
    title="Get Chart History",
    description="Broker candle history (copy_rates). Position mode by count, or range mode via from_utc. "
    "The still-forming current bar is included and marked; invalid OHLC rows are dropped and reported.",
    request_model=ChartHistoryRequest,
    response_model=BarsResponse,
)
def get_chart_history(ctx: BridgeContext, params: ChartHistoryRequest) -> dict[str, Any]:
    symbol = params.symbol.strip()
    tf, tf_name = resolve_timeframe(ctx, params.timeframe)
    offset = ctx.settings.broker_utc_offset_minutes
    ctx.driver.ensure_connected()

    def job(mt5: Any):
        mt5.symbol_select(symbol, True)
        if params.from_utc is not None:
            from_dt = broker_dt(params.from_utc, ctx.settings)
            if from_dt is None:
                return None
            return mt5.copy_rates_range(symbol, tf, from_dt, datetime.now(UTC))
        return mt5.copy_rates_from_pos(symbol, tf, 0, params.count)

    raw = ctx.driver.run(job, op="copy_rates", context={"symbol": symbol, "timeframe": tf_name, "count": params.count})
    if raw is None or len(raw) == 0:
        raise BridgeError(
            ErrorCode.MT5_CALL_FAILED,
            f"No rate history for '{symbol}' ({tf_name}) — market closed or unknown symbol.",
            details={"symbol": symbol, "timeframe": tf_name},
        )
    bars = [build_rate_bar_model(r, offset).model_dump() for r in raw]
    report = validate_ohlc(bars)
    return {
        "symbol": symbol,
        "timeframe": tf_name,
        "requested": params.count if params.from_utc is None else -1,
        "received": len(bars),
        "kept": len(report["kept"]),
        "dropped": report["dropped"],
        "issues": report["issues"],
        "bars": report["kept"],
    }


class TicksHistoryRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    count: int = Field(500, ge=1, le=100000)
    from_utc: str | None = Field(None, description="Range mode start")
    to_utc: str | None = Field(None, description="Range mode end (defaults to now)")


def _valid_ticks(raw: Any) -> list[Any]:
    """Raw MT5 tick rows -> valid rows, ascending by time.

    A row is valid only with a positive ``time_msc`` and finite
    ``bid > 0`` / ``ask > 0``: a zero-sided tick carries no spread
    and must never be reported as the latest tick. Sorting is
    explicit — the caller takes the tail as "most recent", so the
    order must not depend on the terminal's return order.
    """
    rows: list[Any] = []
    if raw is None:
        return rows
    for row in raw:
        msc = _field(row, "time_msc", 0) or 0
        bid = _field(row, "bid", 0.0) or 0.0
        ask = _field(row, "ask", 0.0) or 0.0
        try:
            msc_i, bid_f, ask_f = int(msc), float(bid), float(ask)
        except (TypeError, ValueError):
            continue
        if msc_i <= 0 or not (math.isfinite(bid_f) and math.isfinite(ask_f)) or bid_f <= 0 or ask_f <= 0:
            continue
        rows.append(row)
    rows.sort(key=lambda r: int(_field(r, "time_msc", 0) or 0))
    return rows


def _latest_ticks_job(symbol: str, count: int, offset_minutes: int):
    """MT5 job: the most recent ``count`` ticks, ascending.

    Count mode must NOT use ``copy_ticks_from(symbol, now, count)``:
    that returns ticks from ``now`` FORWARD, so it is empty except
    when a tick happens to land after the call — live evidence
    2026-12-21: a tick was present in only 1 of 4 decision cycles
    (spread 0.200 at 19:27:15Z, absent 19:26/19:28/19:29), starving
    the server's spread/freshness check. Instead, fetch a
    ``copy_ticks_range`` window ENDING at broker-now (UTC now +
    measured broker offset, the same timebase shift
    ``get_market_spread_history`` uses — MT5 resolves range
    boundaries in broker-server time) and keep the tail.

    If every window is empty/insufficient, fall back to
    ``symbol_info_tick`` (the terminal's latest tick, same fields):
    tick history can lag or be unavailable while the live tick
    exists, and one fresh tick is what the spread check needs.
    Returns ``None`` only when MT5 itself failed (range call and
    fallback both ``None``); an empty list means "no valid tick".
    """

    def job(mt5: Any):
        mt5.symbol_select(symbol, True)
        broker_now = datetime.now(UTC) + timedelta(minutes=offset_minutes)
        window_end = broker_now + TICK_WINDOW_END_BUFFER
        best: list[Any] = []
        saw_range_result = False
        for window in TICK_LOOKBACK_WINDOWS:
            raw = mt5.copy_ticks_range(symbol, broker_now - window, window_end, mt5.COPY_TICKS_ALL)
            if raw is None:
                continue
            saw_range_result = True
            valid = _valid_ticks(raw)
            if len(valid) > len(best):
                best = valid
            if len(best) >= count:
                return best[-count:]
        live = _valid_ticks([mt5.symbol_info_tick(symbol)])
        if live and (not best or int(_field(live[0], "time_msc", 0) or 0) > int(_field(best[-1], "time_msc", 0) or 0)):
            best = [*best, live[0]]
        if not best and not saw_range_result:
            return None
        return best[-count:]

    return job


@command(
    "get_chart_ticks_history",
    number=38,
    category="charts",
    title="Get Tick History",
    description="Most recent ticks via copy_ticks_range ending at broker-now (count mode, "
    "symbol_info_tick fallback) or an explicit from/to range. Returned ticks are ascending, "
    "bid/ask > 0, at most count (the latest ones).",
    request_model=TicksHistoryRequest,
    response_model=TicksHistoryResponse,
)
def get_chart_ticks_history(ctx: BridgeContext, params: TicksHistoryRequest) -> dict[str, Any]:
    symbol = params.symbol.strip()
    offset = ctx.settings.broker_utc_offset_minutes
    ctx.driver.ensure_connected()

    if params.from_utc is not None:

        def job(mt5: Any):
            mt5.symbol_select(symbol, True)
            from_dt = broker_dt(params.from_utc, ctx.settings)
            # Default range end is broker-now, not UTC now: MT5
            # resolves the boundary in broker-server time, so a UTC
            # end would cut off the freshest ticks on any broker
            # whose offset is positive (and overshoot on negative).
            to_dt = broker_dt(params.to_utc, ctx.settings) or (
                datetime.now(UTC) + timedelta(minutes=offset) + TICK_WINDOW_END_BUFFER
            )
            if from_dt is None or to_dt < from_dt:
                return None
            return mt5.copy_ticks_range(symbol, from_dt, to_dt, mt5.COPY_TICKS_ALL)

    else:
        job = _latest_ticks_job(symbol, params.count, offset)

    raw = ctx.driver.run(job, op="copy_ticks", context={"symbol": symbol, "count": params.count})
    if raw is None:
        logger.warning(
            "[CHART] tick history failed for {} (count={}, range_mode={}) — MT5 returned no result",
            symbol,
            params.count,
            params.from_utc is not None,
        )
        raise BridgeError(
            ErrorCode.MT5_CALL_FAILED,
            f"No tick history for '{symbol}'.",
            details={"symbol": symbol},
        )
    from ..mt5.types import build_tick_history_model

    rows = _valid_ticks(raw)[-params.count :]
    ticks = [build_tick_history_model(t, offset).model_dump() for t in rows]
    if not ticks:
        # Never silent: an empty tick result is exactly what starved
        # the server spread check on 2026-12-21 while every layer
        # reported success. WARN (ERROR/WARN-only logging rule).
        logger.warning(
            "[CHART] tick history empty for {} (count={}, range_mode={}, broker_offset_minutes={}) "
            "— no valid bid/ask tick; market closed, symbol unknown, or tick history unavailable",
            symbol,
            params.count,
            params.from_utc is not None,
            offset,
        )
    return {"symbol": symbol, "received": len(ticks), "ticks": ticks}


@command(
    "get_chart_current_timeframe",
    number=39,
    category="charts",
    title="Get Current Timeframe",
    description="The bridge's configured chart timeframe (MT5 API cannot read the GUI chart's timeframe).",
    response_model=TimeframeInfoResponse,
)
def get_chart_current_timeframe(ctx: BridgeContext, params: None) -> dict[str, Any]:
    return {
        "timeframe": ctx.settings.default_timeframe,
        "source": "bridge_config",
    }


@command(
    "get_chart_available_timeframes",
    number=40,
    category="charts",
    title="Get Available Timeframes",
    description="All MT5 timeframes with their enum values (21 supported: M1..MN1).",
    response_model=AvailableTimeframesResponse,
)
def get_chart_available_timeframes(ctx: BridgeContext, params: None) -> dict[str, Any]:
    def job(mt5: Any):
        return {
            name: int(getattr(mt5, f"TIMEFRAME_{name}"))
            for name in TIMEFRAME_NAMES
            if hasattr(mt5, f"TIMEFRAME_{name}")
        }

    values = ctx.driver.run(job, op="timeframes_enum")
    return {"timeframes": list(values.keys()), "enum_values": values}


@command(
    "get_chart_ohlcv",
    number=41,
    category="charts",
    title="Get OHLCV Series",
    description="Column-oriented OHLCV arrays for charting (time, open, high, low, close, tick_volume).",
    request_model=ChartHistoryRequest,
    response_model=OhlcvResponse,
)
def get_chart_ohlcv(ctx: BridgeContext, params: ChartHistoryRequest) -> dict[str, Any]:
    result = get_chart_history(ctx, params)
    bars = result["bars"]
    return {
        "symbol": result["symbol"],
        "timeframe": result["timeframe"],
        "count": len(bars),
        "time": [b["time"] for b in bars],
        "time_utc": [b["time_utc"] for b in bars],
        "open": [b["open"] for b in bars],
        "high": [b["high"] for b in bars],
        "low": [b["low"] for b in bars],
        "close": [b["close"] for b in bars],
        "tick_volume": [b["tick_volume"] or 0 for b in bars],
    }


@command(
    "get_chart_indicators",
    number=42,
    category="charts",
    title="Get Chart Indicators",
    description="Indicator availability. The MT5 terminal API does not expose GUI chart indicators — "
    "the bridge reports its own supported indicator set for server-side computation.",
    response_model=CapabilitiesNoteResponse,
)
def get_chart_indicators(ctx: BridgeContext, params: None) -> dict[str, Any]:
    return {
        "available": False,
        "items": ["sma", "ema", "rsi", "atr", "macd", "bollinger"],
        "note": "GUI chart indicators are not exposed by the MT5 Python API. "
        "Series inputs for server-side indicator computation are available via get_chart_ohlcv.",
    }


@command(
    "get_chart_objects",
    number=43,
    category="charts",
    title="Get Chart Objects",
    description="Chart objects availability. The MT5 terminal API does not expose chart objects/drawings.",
    response_model=CapabilitiesNoteResponse,
)
def get_chart_objects(ctx: BridgeContext, params: None) -> dict[str, Any]:
    return {
        "available": False,
        "items": [],
        "note": "Chart objects are not exposed by the MT5 Python API (MQL5-only capability).",
    }


@command(
    "get_chart_active_info",
    number=44,
    category="charts",
    title="Get Active Chart Info",
    description="The bridge's active chart context: configured symbol/timeframe, selection state, tick freshness.",
    response_model=ChartActiveInfoResponse,
)
def get_chart_active_info(ctx: BridgeContext, params: None) -> dict[str, Any]:
    # No default symbol: the chart context needs an explicitly
    # configured bot_symbol (device configuration), otherwise the
    # command cannot know which symbol's tick to report.
    symbol = ctx.settings.bot_symbol
    if not symbol:
        raise BridgeError(
            ErrorCode.VALIDATION,
            "No chart symbol configured: set bot_symbol in Settings "
            "(or pass a symbol to a chart command that takes one).",
            http_status=422,
        )
    from .symbols import _fresh_tick

    tick = _fresh_tick(ctx, symbol)
    return {
        "symbol": symbol,
        "timeframe": ctx.settings.default_timeframe,
        "symbol_selected": True,
        "last_tick_utc": tick.time_utc,
        "note": "MT5 API cannot read the GUI chart selection; this reflects the bridge's configured chart context.",
    }


class MultiTimeframeRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    timeframes: list[str] = Field(..., min_length=1, max_length=21)
    count: int = Field(100, ge=1, le=10000)


@command(
    "get_chart_multi_timeframe_history",
    number=45,
    category="charts",
    title="Get Multi-Timeframe History",
    description="Candle history for several timeframes in one call (server-side MTF analysis support).",
    request_model=MultiTimeframeRequest,
    response_model=MultiTimeframeResponse,
)
def get_chart_multi_timeframe_history(ctx: BridgeContext, params: MultiTimeframeRequest) -> dict[str, Any]:
    series: dict[str, list[dict[str, Any]]] = {}
    dropped: dict[str, int] = {}
    for tf_name in params.timeframes:
        sub = get_chart_history(
            ctx,
            ChartHistoryRequest(symbol=params.symbol, timeframe=tf_name, count=params.count),
        )
        series[sub["timeframe"]] = sub["bars"]
        dropped[sub["timeframe"]] = sub["dropped"]
    return {
        "symbol": params.symbol.strip(),
        "count": params.count,
        "series": series,
        "dropped_by_timeframe": dropped,
    }
