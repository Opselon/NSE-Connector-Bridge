"""FastAPI application factory.

Every registered command becomes one POST endpoint: POST /api/v1/{command}.
Swagger UI at /docs, OpenAPI schema at /openapi.json — this schema IS the
contract the NSE Platform server consumes to talk with this bridge.
"""

"""FastAPI application factory.

Every registered command becomes one POST endpoint: POST /api/v1/{command}.
Swagger UI at /docs, OpenAPI schema at /openapi.json — this schema IS the
contract the NSE Platform server consumes to talk with this bridge.

Real-time: /ws/ui (local dashboard) + outbound ServerChannel to the platform.

NOTE: no `from __future__ import annotations` here — dynamic endpoints need
eager annotation evaluation so FastAPI/pydantic can resolve `rm | None`.
"""

import asyncio
import hmac
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Generic, TypeVar

from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import BRIDGE_VERSION
from ..engine.common import BridgeContext
from ..engine.registry import REGISTRY, CommandSpec, all_commands
from ..errors import BridgeError, ErrorCode
from ..gui.dashboard import LOCAL_API_KEY_COOKIE, register_dashboard
from ..logging_setup import redact_text, sanitize_payload
from ..realtime.bus import EventBus, start_streaming, stop_streaming
from ..realtime.channel import ServerChannel
from ..secrets import ensure_local_api_key
from .management import router as management_router

T = TypeVar("T")

TAG_METADATA = [
    {"name": "system", "description": "Bridge identity & status (server-facing)"},
    {"name": "connection", "description": "Commands 1-9: MT5 connection & terminal"},
    {"name": "account", "description": "Commands 10-18: trading account"},
    {"name": "symbols", "description": "Commands 19-27: symbols & market specifications"},
    {"name": "market", "description": "Commands 28-36: real-time market data"},
    {"name": "charts", "description": "Commands 37-45: charts & market history"},
    {"name": "positions", "description": "Commands 46-54: open positions management"},
    {"name": "orders", "description": "Commands 55-63: pending orders & history"},
    {"name": "trading", "description": "Commands 64-72: trade execution (MUTATES account state)"},
    {"name": "risk", "description": "Commands 73-81: risk management & calculations"},
    {"name": "diagnostics", "description": "Commands 82-90: errors, logs, monitoring"},
]


class Envelope(BaseModel, Generic[T]):  # noqa: UP046 — pydantic/FastAPI generic compat; keep Generic[T]
    ok: bool = True
    data: T | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str
    retcode: int | None = None
    retcode_label: str | None = None
    details: dict[str, Any] | None = None


class ErrorEnvelope(BaseModel):
    ok: bool = False
    error: ErrorDetail
    request_id: str | None = None


#: Diagnostics drain cadence (P5a): the periodic drain ships WARN
#: events, which never trigger the ERROR immediate drain. The queue's
#: own retry/backoff/dedup/TTL semantics still govern every attempt —
#: this task only decides WHEN a drain is attempted.
DIAGNOSTICS_DRAIN_INTERVAL_S = 60.0


async def _periodic_diagnostics_drain(telemetry: Any) -> None:
    """Drain the diagnostic queue every minute until cancelled.

    ``telemetry.drain()`` is synchronous (the HTTP sink blocks briefly
    per event), so it runs in a worker thread — never on the event
    loop. Cancellation is the shutdown signal; a drain error is
    already swallowed by the queue (a sink failure never kills the
    drain), so the loop itself cannot die on a failed upload.
    """
    while True:
        await asyncio.sleep(DIAGNOSTICS_DRAIN_INTERVAL_S)
        await asyncio.to_thread(telemetry.drain)


def _error_response(err: BridgeError, request_id: str) -> JSONResponse:
    payload = ErrorEnvelope(
        ok=False,
        error=ErrorDetail(
            code=err.code.value,
            message=redact_text(err.message),
            retcode=err.retcode,
            retcode_label=None,
            details=sanitize_payload(err.details) or None,
        ),
        request_id=request_id,
    )
    if err.retcode is not None:
        from ..retcodes import translate_retcode

        payload.error.retcode_label = translate_retcode(err.retcode)
    return JSONResponse(status_code=err.http_status, content=payload.model_dump())


class SymbolRequest(BaseModel):
    """Single-symbol request body shared by the get_symbol_* /
    get_market_* commands whose handlers read ``params["symbol"]``."""

    symbol: str = Field(..., min_length=1, description="Broker symbol, e.g. EURUSD or XAUUSD")


class SpreadHistoryRequest(BaseModel):
    """Request body for get_market_spread_history (handler reads
    ``params["minutes"]`` / ``params["limit"]`` with the same
    defaults). No upper bound is imposed: the handler clamps
    ``minutes`` to 1440 and caps the series by ``limit`` itself.
    Values below 1 are a 422 now instead of being clamped (minutes)
    or crashing the handler (limit=0 divided by zero)."""

    symbol: str = Field(..., min_length=1, description="Broker symbol, e.g. EURUSD or XAUUSD")
    minutes: int = Field(60, ge=1, description="Lookback window in minutes (default 60)")
    limit: int = Field(500, ge=1, description="Max spread points returned (default 500)")


# Overlay request models for commands whose registry spec has
# request_model=None but whose handlers DO read named fields from a
# dict body — without these, /openapi.json renders their bodies as
# ``additionalProperties: true`` and /docs shows no fields. The
# registry specs live in nse_bridge/engine/*.py and are NOT edited
# here; this overlay only affects the HTTP layer (see build_endpoint).
# The 15 parameterized get_symbol_*/get_market_* commands are typed;
# the remaining untyped endpoints take no parameters (their handlers
# ignore the body), so they stay dict-typed.
_DICT_HANDLER_REQUEST_MODELS: dict[str, type[BaseModel]] = {
    name: SymbolRequest
    for name in (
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
        "get_market_tick_volume",
    )
}
_DICT_HANDLER_REQUEST_MODELS["get_market_spread_history"] = SpreadHistoryRequest


def build_endpoint(spec: CommandSpec, ctx: BridgeContext):
    """Create the async endpoint closure for one command.

    Commands whose registry spec already carries a ``request_model``
    receive the validated model (their handlers read attributes).
    Commands in :data:`_DICT_HANDLER_REQUEST_MODELS` have no registry
    model — their handlers read a plain ``dict`` — so the HTTP layer
    validates against the overlay model here and converts it back to
    a ``dict`` before calling the handler. The registry spec itself
    is never mutated, so the server-channel dispatch path (which
    passes dicts) is untouched.
    """
    rm = _DICT_HANDLER_REQUEST_MODELS.get(spec.name) or spec.request_model
    # True only for the overlay models above: the handler expects a
    # dict, not the validated model instance.
    _passes_dict = spec.name in _DICT_HANDLER_REQUEST_MODELS and spec.request_model is None

    if rm is not None:

        async def endpoint(request: Request, body: rm | None = None):  # type: ignore[valid-type]
            try:
                if body is None:
                    if _passes_dict:
                        result = await run_in_threadpool(spec.handler, ctx, {})
                        return {"ok": True, "data": result}
                    body = rm()
                elif isinstance(body, dict):  # defensive: FastAPI passes validated models,
                    body = rm(**body)  # but keep dict input safe too
            except ValidationError as exc:
                raise BridgeError(
                    ErrorCode.VALIDATION,
                    "Request validation failed",
                    details={"errors": exc.errors(include_url=False)[:20]},
                    http_status=422,
                ) from exc
            if _passes_dict:
                # body is a validated overlay model here (never a dict:
                # FastAPI parses the JSON body into rm first).
                result = await run_in_threadpool(spec.handler, ctx, body.model_dump())
            else:
                result = await run_in_threadpool(spec.handler, ctx, body)
            return {"ok": True, "data": result}

    else:

        async def endpoint(request: Request, body: dict | None = Body(None)):  # type: ignore[misc] # noqa: B008 — FastAPI Body() default is the documented pattern; conditional variant of the typed endpoint above
            result = await run_in_threadpool(spec.handler, ctx, body)
            return {"ok": True, "data": result}

    endpoint.__name__ = spec.name
    return endpoint


def create_app(ctx: BridgeContext) -> FastAPI:
    # Mandatory local API key: auto-generated on first run and stored
    # in the secret store. There is no empty-key = open mode.
    ensure_local_api_key(ctx.settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bus = EventBus()
        app.state.bus = bus
        # Reliability (§8): structured telemetry + self-healing matrix.
        # Created first so every component below can read them off the
        # context. The diagnostics sink is attached below, once the
        # REST client exists (P5a: HttpDiagnosticsSink posts to the
        # Platform diagnostics endpoint); until then the emitter has
        # no sink and queues inertly (NullDiagnosticsSink semantics).
        from ..reliability import (
            DurableDiagnosticQueue,
            DurableDiagnosticStore,
            SelfHealingRegistry,
            TelemetryEmitter,
        )

        # Spec §12/§16 (Phase E N2): WARN/ERROR diagnostics survive a
        # Bridge restart — the emitter's queue is the durable one
        # (bounded JSONL mirror, pending_diagnostics.jsonl in data_dir),
        # not the in-memory default. Persistence preserves events; it
        # does not deliver them — delivery is the attached HTTP sink's
        # job (P5a), draining on ERROR emit + the 60 s periodic drain.
        telemetry = TelemetryEmitter(
            ctx.get_or_create_device_id(),
            diagnostic_mode=ctx.settings.diagnostic_mode,
            queue=DurableDiagnosticQueue(DurableDiagnosticStore(ctx.settings.data_dir / "pending_diagnostics.jsonl")),
        )
        ctx.telemetry = telemetry
        app.state.telemetry = telemetry
        # P1-8: the durable policy-move store — executed/failed
        # autonomous moves persist here (policy_moves.jsonl in the
        # data dir) and are served by GET /api/v1/policy/moves. The
        # channel passes it to the PolicyService; the store file is
        # created lazily on the first persisted move.
        from ..reliability import PolicyMoveStore

        ctx.policy_move_store = PolicyMoveStore(ctx.settings.data_dir / "policy_moves.jsonl")
        app.state.policy_move_store = ctx.policy_move_store
        self_healing = SelfHealingRegistry(telemetry=telemetry)
        ctx.self_healing = self_healing
        app.state.self_healing = self_healing
        # CONTRACT v1 §3: REST client + sync engine (the ONLY sync
        # channel). The server channel reuses them; the pollers enqueue
        # account/positions batches into the engine.
        from ..server.enrolment import EnrolmentManager
        from ..server.rest import RestClient
        from ..server.sync import SyncEngine
        from ..server.sync_checkpoint import CHECKPOINT_FILENAME, SyncCheckpointStore
        from ..updates import Updater

        rest_client = RestClient(ctx.settings, ctx.get_or_create_device_id())
        # P5a (GAP F / D1): attach the HTTP diagnostics sink — the
        # emitter's queue now drains to the Platform endpoint
        # (POST /api/v1/connector/diagnostics, CONTRACT §4.2) instead
        # of ageing out by TTL. Credentials resolve lazily from the
        # REST client: enrolment can reassign `api_key` after startup,
        # and a snapshot taken here would go stale. The GUI Diagnostics
        # screen and the local commands (get_mt5_last_error,
        # get_bridge_logs, get_bridge_health, ...) are untouched — the
        # sink only adds delivery; nothing about local diagnostics
        # changes. The periodic drain below ships WARN events, which
        # never trigger the ERROR immediate drain.
        from ..reliability import HttpDiagnosticsSink

        telemetry.sink = HttpDiagnosticsSink(
            base_url=lambda: rest_client.base_url,
            api_key=lambda: rest_client.api_key,
            device_id=lambda: rest_client.device_id,
            proxy=ctx.settings.network_proxy or None,
        )
        diagnostics_drain_task = asyncio.create_task(
            _periodic_diagnostics_drain(telemetry), name="nse-diagnostics-drain"
        )
        app.state.diagnostics_drain_task = diagnostics_drain_task
        # Log capture: plain ERROR/WARNING log lines ([BOOT] MT5
        # auto-connect FAILED, [API] unhandled error, ...) forward to
        # this emitter as structured log.* events on the same
        # diagnostics endpoint — before this, only explicitly emitted
        # telemetry ever reached the Platform and customer defects
        # stayed local. Attached only now that the HTTP sink exists,
        # so buffered pre-attach boot errors flush straight into
        # delivery; detached at shutdown so a stale emitter never
        # receives records from a later app instance. The status
        # snapshot reads already-maintained state only (no polling,
        # no MT5 IPC): terminal state + server-channel state ride
        # along on every captured event.
        from ..reliability import log_capture

        def _diagnostics_status() -> dict[str, Any]:
            channel = ctx.server_channel_state or {}
            return {
                "mt5_state": getattr(ctx.driver, "state", None),
                "mt5_connected": bool(ctx.driver.connected),
                "broker_connected": getattr(ctx.driver, "broker_connected", None),
                "server_connected": bool(channel.get("connected")),
                "ws_state": channel.get("ws_state"),
            }

        if getattr(ctx.settings, "enable_log_shipping", True):
            log_capture.attach(telemetry, status_provider=_diagnostics_status)
        app.state.log_capture = log_capture
        # Spec §16: the sync checkpoint survives restarts — restored
        # here at startup, persisted on every advance (sync.py).
        sync_engine = SyncEngine(
            rest_client,
            ctx,
            checkpoint_store=SyncCheckpointStore(ctx.settings.data_dir / CHECKPOINT_FILENAME),
        )
        # Spec §8 (Phase C3, Phase E N1): the journal collector is wired
        # into the production sync engine — it is fed from the records
        # the engine already fetches (live snapshots + history), never
        # a second fetch. It shares the engine's checkpoint (advances
        # from event times) and persists through the engine's own
        # callback; broker times use the same UTC-offset basis as the
        # sync checkpoint. account_login stays None until a terminal
        # account is bound; the engine resets the collector on account
        # switch (§7.3), so no account inherits another's dedup state.
        from ..journal.collector import JournalCollector

        journal = JournalCollector(
            checkpoint=sync_engine.checkpoint,
            persist_checkpoint=sync_engine._persist_checkpoint,
            broker_offset_minutes=ctx.settings.broker_utc_offset_minutes,
        )
        sync_engine.journal = journal
        ctx.rest_client = rest_client
        ctx.sync_engine = sync_engine
        app.state.rest_client = rest_client
        app.state.sync_engine = sync_engine
        # Enrolment at startup (§3.1/§3.2, §5.1): validate-key →
        # register-device runs in a BACKGROUND task — app start never
        # blocks on the Platform, and the local GUI + MT5 keep working
        # while the Platform is down. The WS channel gates on it.
        enrolment = EnrolmentManager(ctx, rest_client, telemetry=telemetry)
        rest_client.enrolment = enrolment
        ctx.enrolment = enrolment
        app.state.enrolment = enrolment
        enrolment_stop = asyncio.Event()
        app.state.enrolment_stop = enrolment_stop
        enrolment_task = asyncio.create_task(enrolment.run(enrolment_stop), name="nse-enrolment")
        app.state.enrolment_task = enrolment_task
        # Phase 5 verified updater (CONTRACT v1 §3.5): check/download/
        # stage only; install happens on restart via the staged script.
        app.state.updater = Updater(ctx.settings, rest_client_getter=lambda: ctx.rest_client)
        pollers, stop_event = start_streaming(ctx, bus)
        channel = ServerChannel(
            ctx,
            bus,
            rest_client=rest_client,
            sync_engine=sync_engine,
            enrolment=enrolment,
            manifest_tracker=enrolment.manifest_tracker,
        )
        channel.start()
        app.state.channel = channel
        ctx.bus = bus
        sync_engine.start_flush_loop(interval_s=5.0)  # engine tracks the task itself
        # every order dispatch outcome flows to dashboard + server as trade_event
        ctx.trade_metrics.event_sink = lambda evt: bus.publish("trade_event", evt)
        # The channel connects with the RESOLVED WS URL (explicit
        # server_url, else derived from server_base_url), so the log
        # must use the same resolved URL + token check — with default
        # settings server_url is "" while the channel is live.
        logger.info(
            "[APP] realtime streaming started (server_channel={})",
            bool(ctx.settings.resolved_server_ws_url.startswith(("ws://", "wss://")) and ctx.settings.server_token),
        )
        yield
        # Stop forwarding log lines into this (closing) emitter;
        # capture returns to buffering for the next app instance.
        log_capture.detach()
        await channel.stop()
        diagnostics_drain_task.cancel()
        try:
            await diagnostics_drain_task
        except asyncio.CancelledError:
            pass
        enrolment_stop.set()
        try:
            await asyncio.wait_for(enrolment_task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            enrolment_task.cancel()
            try:
                await enrolment_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 — shutdown must never raise
                pass
        await sync_engine.stop_flush_loop()
        await rest_client.close()
        # A verified staged update installs on restart: launch the
        # staged installer detached (best-effort; it only runs when a
        # verified update is staged AND the bridge runs frozen).
        updater = getattr(app.state, "updater", None)
        if updater is not None:
            try:
                updater.launch_restart_installer()
            except Exception:  # noqa: BLE001, S110 — shutdown hook must never break teardown
                pass
        stop_streaming(pollers, stop_event)
        ctx.trade_metrics.event_sink = None
        ctx.bus = None
        ctx.rest_client = None
        ctx.sync_engine = None
        ctx.enrolment = None
        # Reliability state stays attached to the context (it is cheap
        # diagnostics state, not a live connection), so a summary read
        # after shutdown still reports the last known state.
        logger.info("[APP] realtime streaming stopped")

    app = FastAPI(
        title="NSE MT5 Bridge API",
        version=BRIDGE_VERSION,
        description=(
            "**NSE Platform secure local bridge** — one endpoint per command. "
            "The bridge attaches to the client's local MetaTrader 5 terminal through the "
            "official native C++ IPC driver and exposes exactly the "
            f"{len(all_commands())} NSE bridge commands "
            "documented below. All endpoints are uniform `POST` JSON calls returning "
            "`{ok, data}` envelopes; broker rejections carry the official MT5 retcode.\n\n"
            "*Security:* bind is localhost-only by default; a mandatory `X-API-Key` gate "
            "protects every /api/v1/ endpoint (auto-generated on first run, stored in the "
            "OS secret store); the platform talks to this bridge over an outbound-authenticated "
            "WebSocket channel (no inbound ports).\n\n"
            "*Real-time:* the local Control Center polls the local API; `/ws/ui` also streams ticks + account updates for local tooling."
        ),
        openapi_tags=TAG_METADATA,
        lifespan=lifespan,
    )
    app.state.ctx = ctx
    # NOTE: the local AI Agent product (AgentService + agent routes) was
    # removed in the client-only refactor (Phase 3). The Bridge is
    # communication infrastructure; it never dispatches orders on its
    # own analysis. Local commands stay available; the server channel
    # enforces the contract §6.1 allowlist.
    app.include_router(management_router)
    register_dashboard(app)

    # --- middleware: request id + latency logs + mandatory API key ------
    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        request_id = uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        t0 = time.perf_counter()
        path = request.url.path
        # Mandatory X-API-Key on EVERY local API request. No empty-key =
        # open mode; /health is a plain liveness probe, not an API call.
        if path.startswith("/api/v1/"):
            presented = request.headers.get("X-API-Key") or ""
            if not presented:
                # The loopback GUI (/ui, same app) carries the same key
                # in an HttpOnly + SameSite=Strict cookie set by the
                # server itself — page JS never sees the key, and the
                # credential is still mandatory on every call. No
                # unauthenticated exemption exists for the GUI.
                presented = request.cookies.get(LOCAL_API_KEY_COOKIE) or ""
            expected = ctx.settings.local_api_key or ""
            if not expected or not hmac.compare_digest(presented, expected):
                err = BridgeError(ErrorCode.UNAUTHORIZED, "Missing or invalid X-API-Key header", http_status=401)
                return _error_response(err, request_id)
        try:
            response = await call_next(request)
        except BridgeError as exc:
            response = _error_response(exc, request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[API] unhandled error on {} {}", request.method, path)
            response = _error_response(
                BridgeError(ErrorCode.INTERNAL, f"Internal error: {redact_text(str(exc))}", http_status=500),
                request_id,
            )
        response.headers["X-Request-Id"] = request_id
        if path.startswith("/api/"):
            logger.info(
                "[API] {} {} -> {} ({:.1f}ms) rid={}",
                request.method,
                path,
                response.status_code,
                (time.perf_counter() - t0) * 1000.0,
                request_id,
            )
        return response

    # --- exception handlers ---------------------------------------------
    @app.exception_handler(BridgeError)
    async def bridge_error_handler(request: Request, exc: BridgeError):
        return _error_response(exc, getattr(request.state, "request_id", ""))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        rid = getattr(request.state, "request_id", "")
        return _error_response(
            BridgeError(
                ErrorCode.VALIDATION,
                "Request validation failed",
                details={"errors": exc.errors()[:20]},
                http_status=422,
            ),
            rid,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        rid = getattr(request.state, "request_id", "")
        return _error_response(
            BridgeError(ErrorCode.NOT_FOUND, str(exc.detail), http_status=exc.status_code),
            rid,
        )

    # --- system endpoints -------------------------------------------------
    @app.get("/health", tags=["system"], summary="Plain liveness probe (no auth)")
    async def health(probe: str = "light"):
        # Real-MT5 defect 4 (2026-11-18): the terminal lost its broker
        # link for 4+ minutes while /health still reported
        # mt5_connected:true — that flag only measures the IPC link to
        # the terminal. The response therefore carries the terminal→
        # broker link from the driver's live liveness probe
        # (terminal_info().connected + login), so a dead broker link
        # can never report healthy.
        #
        # The live probe is an MT5 IPC round-trip, and /health is
        # unauthenticated: probing on every call let any local process
        # cheaply starve the serialized MT5 worker. Default is the
        # LIGHT probe — cached driver state only, broker_connected
        # from the driver's last proven broker-link state (the
        # account poller / terminal probe keep it current; ``None``
        # only when never probed, never false-healthy) — and the
        # full IPC probe is opt-in via /health?probe=full. ok/status
        # stay process liveness, not broker health; the authenticated
        # get_bridge_health command remains the authoritative check.
        if probe == "full":
            broker = await run_in_threadpool(ctx.driver.refresh_terminal)
            probe_mode = "full"
        else:
            broker = None
            probe_mode = "light"
        # B2: /health also names the server-link state — enrolment,
        # WS state machine, last heartbeat (either transport), and
        # whether data sending is gated on enrolment. No key material,
        # only states + timestamps; the authenticated get_bridge_health
        # command remains the authoritative check.
        channel_state = ctx.server_channel_state
        enrolment = ctx.enrolment_status()
        enrolment_state = str(enrolment.get("state") or "not_configured")
        return {
            "ok": True,
            "status": "alive",
            "probe": probe_mode,
            "mt5_connected": ctx.driver.connected,
            "broker_connected": broker["connected"] if broker else getattr(ctx.driver, "broker_connected", None),
            "broker": broker,
            "server": {
                "enrolment_state": enrolment_state,
                "enrolment_terminal": bool(enrolment.get("terminal", enrolment_state in ("failed_auth", "failed"))),
                "enrolment_last_error": enrolment.get("last_error"),
                "enrolment_last_error_message": enrolment.get("last_error_message"),
                "ws_state": channel_state.get("ws_state"),
                "ws_connected": bool(channel_state.get("connected", False)),
                "ws_last_error_kind": channel_state.get("last_error_kind"),
                "ws_last_error_detail": channel_state.get("last_error_detail"),
                "ws_next_attempt_at": channel_state.get("next_attempt_at"),
                "last_heartbeat_sent_at": channel_state.get("last_heartbeat_sent_at"),
                "last_heartbeat_received_at": channel_state.get("last_heartbeat_received_at"),
                "heartbeat_via": channel_state.get("heartbeat_via"),
                "send_gated": enrolment_state != "registered",
            },
        }

    @app.get(
        "/api/v1/commands",
        tags=["system"],
        summary="List all bridge commands",
        description="The registry of all NSE bridge commands with categories and mutation flags.",
    )
    async def list_commands():
        # Envelope matches the other list endpoints (policy/moves,
        # journal/events): {"ok": true, "data": {"<items>": [...],
        # "total": N}}. NOTE — response-shape change: this used to
        # return the bare array as `data`; clients must now read
        # `data["commands"]` (and `data["total"]`).
        commands = [
            {
                "number": c.number,
                "name": c.name,
                "category": c.category,
                "title": c.title,
                "description": c.description,
                "mutates": c.mutates,
                # Effective request model: the registry spec's own, or
                # the HTTP-layer overlay for dict-handler commands.
                "request_model": (_DICT_HANDLER_REQUEST_MODELS.get(c.name) or c.request_model).__name__
                if (_DICT_HANDLER_REQUEST_MODELS.get(c.name) or c.request_model)
                else None,
                "response_model": c.response_model.__name__ if c.response_model else None,
            }
            for c in all_commands()
        ]
        return {
            "ok": True,
            "data": {"commands": commands, "total": len(commands)},
        }

    # --- local dashboard WebSocket -----------------------------------------
    @app.websocket("/ws/ui")
    async def ws_ui(websocket: WebSocket):
        """Live feed for the local GUI: ticks, account updates, status snapshots.

        Authenticated like every other local surface: the upgrade must
        carry the API key via the ``X-API-Key`` header or the loopback
        GUI's HttpOnly cookie. Without this check any local process
        could observe account/position/tick events and inject market
        subscriptions — the mandatory-key boundary must not stop at
        HTTP endpoints.
        """
        presented = websocket.headers.get("X-API-Key") or ""
        if not presented:
            presented = websocket.cookies.get(LOCAL_API_KEY_COOKIE) or ""
        expected = ctx.settings.local_api_key or ""
        if not expected or not hmac.compare_digest(presented, expected):
            await websocket.close(code=1008, reason="missing or invalid X-API-Key")
            return
        await websocket.accept()
        bus: EventBus = app.state.bus
        queue = bus.subscribe()
        reader_task = None

        async def reader():
            while True:
                msg = await websocket.receive_json()
                mtype = msg.get("type")
                if mtype == "subscribe":
                    symbol = str(msg.get("symbol", "")).strip()
                    if symbol:
                        ctx.subscriptions.add(symbol, int(msg.get("interval_ms", 250)))
                elif mtype == "unsubscribe":
                    ctx.subscriptions.remove(str(msg.get("symbol", "")).strip())

        try:
            reader_task = asyncio.create_task(reader())
            # initial snapshot so the UI paints instantly
            state = ctx.driver.connection_state_dict()
            await websocket.send_json(
                {
                    "type": "status",
                    "data": {
                        "mt5_state": state["state"],
                        "mt5_connected": ctx.driver.connected,
                        "bridge_version": BRIDGE_VERSION,
                        "device_id": ctx.get_or_create_device_id(),
                        "server_channel": ctx.server_channel_state,
                    },
                }
            )
            while True:
                event = await queue.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            bus.unsubscribe(queue)
            if reader_task:
                reader_task.cancel()
                try:
                    await reader_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 — dashboard socket teardown must never raise
                    pass

    # --- dynamic per-command endpoints ------------------------------------
    for spec in sorted(REGISTRY, key=lambda c: c.number):
        rm = spec.response_model
        # rm is a runtime value, not a static type: Envelope[rm] is
        # correct at runtime; mypy cannot express a variable type arg.
        response_model = Envelope[rm] if (rm and rm is not object) else None  # type: ignore[valid-type]
        app.add_api_route(
            f"/api/v1/{spec.name}",
            build_endpoint(spec, ctx),
            methods=["POST"],
            operation_id=spec.name,
            summary=f"[{spec.number}] {spec.title}",
            description=spec.description,
            tags=[spec.category],
            response_model=response_model,
        )
        if spec.mutates:
            logger.debug("[REGISTRY] mutating command registered: {}", spec.name)

    return app
