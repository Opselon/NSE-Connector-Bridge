"""Outbound secure WebSocket channel to the NSE Platform server
(CONTRACT v1 §5/§6/§17.1) — REPLACED in Phase 2, do not patch the old
protocol back in.

The bridge dials OUT to the server (no inbound ports, firewall
friendly) and authenticates in the upgrade headers. There is NO
``hello`` frame (§5.1, D-WS-2). Sync travels over REST (§3.3);
chart/symbol data travels over this WS (§17.1).

URL (production): ``wss://bridge.nexusverse.space/api/v1/connector/ws``
(``ws://`` only for the local mock in tests). TLS verification is
mandatory; ``ws://`` is accepted only for loopback test endpoints
(see :func:`nse_bridge.config.validate_server_url`).

Frames, server → client (§5.2 ONLY):

- ``command`` — CommandEnvelope (§6.2)
- ``sync_request`` — re-send ``account`` batch then ``positions``
  (also the account-switch trigger, §7.3)
- ``ack`` — with ``command_id``: the Platform ingested that
  command's ``action.result`` (wave 40) — only then is the result
  removed from the durable pending queue. Without ``command_id``
  (batch ack): informational, the REST 200 ack is authoritative
- ``heartbeat`` — server heartbeat reply
- ``chart.request`` / ``chart.subscribe`` / ``chart.unsubscribe`` (§17.1)

Unknown frames are silently ignored, never fatal.

Frames, client → server (§5.3 ONLY, plus §4.1):

- ``heartbeat`` ``{type, device_id, sent_at_ms, client_time,
  rtt_ms?}`` every 15 s (server replies ``heartbeat``; session dead
  after 45 s without one). ``sent_at_ms`` is epoch milliseconds and
  ``client_time`` is ISO-8601 UTC; when the server echoes
  ``sent_at_ms`` back the bridge measures ``rtt_ms`` and includes it
  in the next heartbeat (and in ``server_channel_state.last_rtt_ms``)
  so the server can fill ``connector_devices.last_rtt_ms`` / its
  adaptive TTL — with no echo in the reply no RTT is fabricated.
- ``action.result`` (§6.5)
- ``chart.data``, ``chart.tick`` (§17.1)
- ``manifest.update`` envelope (``event_type: "manifest.update"``,
  §4.1) when the manifest changes mid-session; the server treats it
  the same as the REST manifest POST

No ``ping``, no ``tick``, no ``account_update``/``positions_update``/
``orders_update``/``status_update``/``trade_event``,
``request_full_state`` or ``subscribe``/``unsubscribe`` frames exist
in v1 — snapshots/events go over REST batches, and command
acknowledgement IS the ``action.result`` envelope.

Outbound (§5.3/§5.4): bound 128 messages; results first, chart frames
second; the oldest unsent chart frame is dropped with a warning when
full (chart data is re-derivable by re-request, command results are
not). A result leaves the durable pending queue ONLY on the
Platform's ``ack`` for its ``command_id`` (wave 40) — a successful
socket send proves nothing about ingest, and deleting on send lost
the result whenever the Platform crashed after the send but before
ingest. Unacknowledged results are re-sent on reconnect and again
when no ack arrives within ``RESULT_ACK_TIMEOUT_S`` of a send;
the Platform dedupes duplicate results and acks duplicates too,
so re-sends are safe. Chart frames additionally pass the §17.1.3 budget (60/min
sustained, see ``_enqueue_chart``): the budget is adaptive — a burst
allowance covers the connect warm-up when the server sends 20+
subscriptions at once, and a newer pending delta for the same
subscription coalesces (replaces) the older one instead of consuming
budget or being dropped. A frame is only dropped once burst +
sustained budget are both exhausted, and the drop is logged at
warning with the frame identity, rate-limited so the log cannot
flood. A full outbound channel MUST NOT block the heartbeat loop —
heartbeats bypass the queue entirely. Results persist in the bounded
pending queue across reconnects and are re-sent on reconnect — never
dropped silently.

Reconnect (§5.4): fresh session, no resume payload; backoff 500 ms
doubling → 30 s + jitter (0–100 ms), reset on a successful session;
clean ``close()`` on shutdown. The server re-sends only ``pending``
commands on reconnect, never ``executed``/``rejected``/``expired``;
the client ALSO dedups (replay cache, §6.2).

WS state machine (B2 — the dashboard reads this, never a bare
"RETRY"): ``ctx.server_channel_state`` carries ``ws_state``
(``disconnected`` / ``connecting`` / ``connected`` / ``retrying`` /
``auth_failed`` / ``blocked_enrolment`` / ``stopped``),
``last_error_kind`` (``ws_auth`` / ``ws_transport`` / ``enrolment`` /
``config``), ``last_error_detail`` (the exact failure, verbatim where
the server supplied it — e.g. ``WS handshake failed: HTTP 401
key_revoked — key revoked``), and ``next_attempt_at`` (ISO-8601 UTC
of the next reconnect attempt). A WS-auth failure (HTTP 401/403 on
the handshake) is a DIFFERENT failure from an enrolment failure:
the key can validate over REST while the WS handshake 401s (stale
device session). After ``MAX_WS_AUTH_FAILURES`` consecutive WS-auth
failures the channel asks enrolment to revalidate once
(``request_revalidation``) instead of hammering the handshake with
the same key; if the key itself is bad that revalidation lands in
FAILED_AUTH and the channel stays down with the reason exposed.

Heartbeats (B2 — the dashboard must never show "—" for a heartbeat
that happened): every heartbeat SENT and every heartbeat RECEIVED is
recorded in ``ctx.server_channel_state`` as an epoch
(``last_heartbeat_at`` / ``last_server_heartbeat_at``, the fields the
dashboard already reads) AND as ISO-8601 UTC + local timestamps
(``last_heartbeat_sent_at`` / ``last_heartbeat_received_at`` and
their ``_local`` twins), with ``heartbeat_via`` (``"ws"`` or
``"rest"``). The REST heartbeat (§3.4) is a heartbeat too: while the
WS is down it is the keep-alive the server records, so it updates
the same fields — the 2026-11-26 incident showed "Last heartbeat —"
while the server recorded heartbeats in the same minute, because
only WS heartbeats were ever recorded.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from starlette.concurrency import run_in_threadpool

from .. import BRIDGE_VERSION
from ..config import validate_server_url
from ..engine.common import BridgeContext, get_symbol_resolver
from ..mt5.driver import MT5_PRIORITY_BACKGROUND, mt5_priority_scope
from ..reliability import DurableResultQueue, DurableResultStore
from ..reliability.self_healing import HealingContext, Scenario
from ..server.chart import (
    CHART_REQUEST_TIMEOUT_S,
    ChartError,
    ChartService,
    build_chart_data_frame,
    build_chart_error_frame,
    build_chart_tick_frame,
)
from ..server.commands import (
    CommandExecutor,
    CommandValidator,
    modify_pending_gate_open,
)
from ..server.manifest import ManifestTracker, build_manifest, build_manifest_update_envelope
from ..server.policy import POLICY_FRAME_TYPE
from ..server.queue import BoundedPendingQueue
from ..server.rest import RestClient
from ..server.sync import SyncEngine
from ..server.sync_checkpoint import CHECKPOINT_FILENAME, SyncCheckpointStore

__all__ = ["ServerChannel", "backoff_delay", "backoff_with_jitter", "classify_ws_connect_error"]

HEARTBEAT_DEAD_S = 45.0  # §5.3: session dead after 45 s without a frame
#: Wave 40: an ``action.result`` sent but not acked by the Platform
#: within this window is re-sent (checked on each heartbeat tick).
#: 30 s = two heartbeat intervals — long enough that a healthy
#: ingest+ack round-trip never triggers a spurious re-send, short
#: enough that a lost ack heals inside the 45 s session-liveness
#: window instead of waiting for a reconnect.
RESULT_ACK_TIMEOUT_S = 30.0
OUTBOUND_MAX = 128  # §5.3/§5.4: bounded channels, 128 messages each way
BACKOFF_INITIAL_S = 0.5  # §5.4: initial 500 ms
BACKOFF_CAP_S = 30.0  # §5.4: capped at 30 s
BACKOFF_FACTOR = 2.0  # §5.4: doubling
JITTER_MAX_S = 0.1  # §5.4: jitter of subsec_nanos % 100 ms
#: Consecutive WS-handshake auth failures (HTTP 401/403) after which
#: the channel asks enrolment to revalidate once instead of hammering
#: the handshake with the same key. N = 5: enough to rule out a
#: transient handshake glitch, small enough that a stale session is
#: re-registered within ~a minute of backoff. The count resets on any
#: successful session or non-auth failure.
MAX_WS_AUTH_FAILURES = 5
#: How often the channel re-checks the enrolment gate while blocked
#: (wave 25): FAILED enrolment slow-retries every 60 s and a new key
#: can revive FAILED_AUTH at any moment, so the gate is re-polled
#: wakeably instead of the supervisor exiting for good.
ENROLMENT_BLOCKED_RECHECK_S = 15.0
#: §17.1.3 chart frame budget, adaptive (Fix 7): the sustained rate
#: stays the 60/min sliding window owned by ``ChartRateLimiter`` in
#: ``nse_bridge.server.chart`` — this file must not second-guess it —
#: but a fresh (re)connect legitimately bursts: the server sends 20+
#: chart subscriptions + warm-up requests at once, and a hard 60/min
#: cap drops those frames silently. Each session therefore gets a
#: burst allowance of extra frames, usable only inside the warm-up
#: window after connect. 60 extra frames over the first 120 s covers
#: a full 20-subscription warm-up (data + ticks) while the sustained
#: 60/min still bounds steady state; the allowance does not refill
#: until the next (re)connect.
CHART_BURST_FRAMES = 60
CHART_BURST_WINDOW_S = 120.0
#: Rate limit for the "chart frame budget exceeded" drop warning:
#: drops are counted always, but the warning is emitted at most once
#: per interval so a sustained overload cannot flood bridge.log.
CHART_DROP_LOG_INTERVAL_S = 10.0
#: Rate limit for subscription-poll tick warnings (empty tick fetch,
#: tick fetch error, budget-headroom skip): the first occurrence
#: warns immediately, repeats inside the interval are counted and
#: reported with the next warning — a persistent empty-tick state
#: (market closed all weekend, 20 subscriptions polling) must be
#: visible in bridge.log without flooding it. Never silent: the
#: 2026-12-21 spread starvation was invisible precisely because
#: every layer swallowed the empty tick result.
CHART_TICK_WARN_INTERVAL_S = 60.0


def backoff_delay(
    attempt: int, *, initial_s: float = BACKOFF_INITIAL_S, cap_s: float = BACKOFF_CAP_S, factor: float = BACKOFF_FACTOR
) -> float:
    """§5.4 reconnect backoff: initial, doubling, capped at 30 s.

    ``attempt`` counts consecutive failed sessions (0 = first retry).
    """
    return min(initial_s * (factor**attempt), cap_s)


def backoff_with_jitter(delay_s: float) -> float:
    """Add the §5.4 jitter: a uniform 0–100 ms on top of the delay."""
    return delay_s + random.uniform(0, JITTER_MAX_S)


def classify_ws_connect_error(exc: BaseException) -> dict[str, Any]:
    """Classify a WS connect failure for the state machine + UI.

    Returns ``{"kind", "http_status", "code", "message", "detail"}``:

    - ``kind == "ws_auth"`` — the handshake got HTTP 401/403. The
      server's reason is carried verbatim where the handshake
      response body had one (``error.code`` / ``error.message``,
      e.g. ``key_revoked``) — a WS-auth failure is NOT an enrolment
      failure and must not be displayed as one.
    - ``kind == "ws_transport"`` — handshake timeout, refused
      connection, or any non-HTTP failure.
    - ``kind == "config"`` is never produced here (start-time config
      errors are recorded by ``start()`` directly).

    Duck-typed on ``exc.response.status_code`` /
    ``exc.response.body`` (``websockets.exceptions.InvalidStatus``)
    so fakes can drive it in tests without a socket.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        code: str | None = None
        message: str | None = None
        body = getattr(response, "body", b"") or b""
        if isinstance(body, (bytes, bytearray)):
            try:
                payload = json.loads(body.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                payload = None
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    if isinstance(error.get("code"), str):
                        code = error["code"]
                    if isinstance(error.get("message"), str):
                        message = error["message"]
                elif isinstance(payload.get("code"), str):
                    code = payload["code"]
                elif isinstance(payload.get("message"), str):
                    message = payload["message"]
        detail = f"WS handshake failed: HTTP {status}"
        if code:
            detail += f" {code}"
        if message:
            detail += f" — {message}"
        return {
            "kind": "ws_auth" if status in (401, 403) else "ws_transport",
            "http_status": status,
            "code": code,
            "message": message,
            "detail": detail,
        }
    if isinstance(exc, TimeoutError):
        return {
            "kind": "ws_transport",
            "http_status": None,
            "code": "handshake_timeout",
            "message": None,
            "detail": "WS handshake timed out (no response from server)",
        }
    return {
        "kind": "ws_transport",
        "http_status": None,
        "code": None,
        "message": None,
        "detail": f"{type(exc).__name__}: {exc}"[:200],
    }


def _chart_coalesce_key(frame: dict[str, Any]) -> tuple[str, str] | None:
    """Coalescing key for a chart frame (Fix 7), or None if the frame
    must never coalesce.

    Only live subscription deltas coalesce: ``chart.data`` with
    ``status == "ok"`` and ``chart.tick`` frames carrying a
    ``subscription_id`` — a newer delta for the same subscription
    supersedes the pending one. Error frames (``status == "error"``,
    same ``type`` as data frames) and one-shot ``chart.request``
    answers (``subscription_id`` is None) return None: each is a
    distinct answer the server must receive.
    """
    if frame.get("type") not in ("chart.data", "chart.tick"):
        return None
    if frame.get("status") not in (None, "ok"):
        return None
    subscription_id = frame.get("subscription_id")
    if not isinstance(subscription_id, str) or not subscription_id:
        return None
    return (str(frame["type"]), subscription_id)


class _OutboundQueue:
    """Priority outbound queue (§5.3): results first, chart frames second.

    Two FIFO deques sharing one 128-message bound, drained through a
    single consumer wake-up event. When full, the oldest unsent CHART
    frame is dropped with a warning (chart data is re-derivable); a
    result is dropped from the wire only when the queue holds no chart
    frame at all — and it stays in the pending results queue for
    redelivery on reconnect, so it is never lost silently. Heartbeats
    bypass this queue entirely.

    The deque+event shape (instead of racing two asyncio.Queue gets
    with FIRST_COMPLETED) makes priority draining exact: an item is
    popped only by the consumer, so a completing waiter can never
    silently swallow a chart frame while a result is returned.
    """

    def __init__(self, maxsize: int = OUTBOUND_MAX) -> None:
        self.maxsize = maxsize
        self._results: deque[dict[str, Any]] = deque()
        self._charts: deque[dict[str, Any]] = deque()
        # Coalescing side table (Fix 7): coalesce key → the queued
        # chart frame object for that key. Identity-keyed: a replaced
        # frame is swapped in the deque and the table together, and a
        # frame leaving the queue (sent / dropped / cleared) removes
        # its entry so a later replace can never resurrect it.
        self._chart_coalesce: dict[Any, dict[str, Any]] = {}
        self._item_ready = asyncio.Event()

    def _forget_chart(self, frame: dict[str, Any]) -> None:
        """Remove ``frame`` from the coalescing side table, if present."""
        for key, queued in list(self._chart_coalesce.items()):
            if queued is frame:
                del self._chart_coalesce[key]
                return

    def _total(self) -> int:
        return len(self._results) + len(self._charts)

    @property
    def total_queued(self) -> int:
        """Messages currently queued (results + charts) — surfaced in
        the channel state so health can show the bounded queue depth
        instead of letting it grow invisibly while sending is gated."""
        return self._total()

    def put_result(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        """Enqueue a result frame; return the frame dropped to make
        room (chart or result), or None. The caller tracks which
        results are queued on the wire (wave 40 ack bookkeeping), so
        a dropped result must be reported, never silent."""
        dropped: dict[str, Any] | None = None
        if self._total() >= self.maxsize:
            if self._charts:
                dropped = self._charts.popleft()
                self._forget_chart(dropped)
                logger.warning(
                    "[CHANNEL] outbound full — dropped oldest chart frame "
                    "(symbol={}) to make room for a command result",
                    dropped.get("symbol"),
                )
            else:
                dropped = self._results.popleft()
                logger.warning(
                    "[CHANNEL] outbound full of results — dropped oldest result "
                    "frame (correlation_id={}); it stays in the pending queue "
                    "for redelivery on reconnect",
                    dropped.get("correlation_id"),
                )
        self._results.append(frame)
        self._item_ready.set()
        return dropped

    def remove_result(self, correlation_id: str) -> bool:
        """Drop a still-queued result frame by correlation id (wave
        40: its ack arrived, a queued re-send is now pointless).
        Returns True when a frame was removed."""
        for index, queued in enumerate(self._results):
            if queued.get("correlation_id") == correlation_id:
                del self._results[index]
                return True
        return False

    def replace_chart(self, frame: dict[str, Any], key: Any) -> bool:
        """Coalesce: replace a still-queued chart frame with ``key``.

        Returns True when a pending frame was replaced in place (the
        queue does not grow, so this succeeds even when the queue is
        full — a newer delta for the same subscription supersedes the
        older one, it never waits behind it). The replaced frame is
        never sent; the newest delta is what the server needs. The
        key lives in a side table, never inside the frame — nothing
        internal is ever sent on the wire.
        """
        existing = self._chart_coalesce.get(key)
        if existing is None:
            return False
        for index, queued in enumerate(self._charts):
            if queued is existing:
                self._charts[index] = frame
                self._chart_coalesce[key] = frame
                self._item_ready.set()
                return True
        # Side table stale (frame left the queue another way) — drop it.
        del self._chart_coalesce[key]
        return False

    def put_chart(self, frame: dict[str, Any], *, coalesce_key: Any = None) -> bool:
        """Enqueue a chart frame. Returns False when the frame was
        dropped (queue full of results — chart data is re-derivable)."""
        if coalesce_key is not None:
            self._chart_coalesce[coalesce_key] = frame
        if self._total() >= self.maxsize:
            if self._charts:
                dropped = self._charts.popleft()
                self._forget_chart(dropped)
                # Never silent (a dropped chart.tick frame starves
                # the server spread check): same warning put_result
                # emits for the identical drop.
                logger.warning(
                    "[CHANNEL] outbound full — dropped oldest chart frame "
                    "(type={}, symbol={}, subscription_id={}) to make room for a newer chart frame",
                    dropped.get("type"),
                    dropped.get("symbol"),
                    dropped.get("subscription_id"),
                )
                self._charts.append(frame)
                self._item_ready.set()
                return True
            if coalesce_key is not None:
                del self._chart_coalesce[coalesce_key]
            logger.warning(
                "[CHANNEL] outbound full of results — dropping chart frame "
                "(symbol={}); chart data is re-derivable by re-request",
                frame.get("symbol"),
            )
            return False
        self._charts.append(frame)
        self._item_ready.set()
        return True

    def clear(self) -> None:
        """Drop everything queued. Chart frames are re-derivable; any
        result dropped here MUST still live in the pending results
        queue (callers re-enqueue from there)."""
        self._results.clear()
        self._charts.clear()
        self._chart_coalesce.clear()
        self._item_ready.clear()

    async def get(self) -> dict[str, Any]:
        """Pop the highest-priority frame, waiting when empty.

        Wake-up discipline: the event is cleared BEFORE the emptiness
        check and every producer sets it after appending, so an item
        that arrives between the check and the wait can never be
        missed.
        """
        while True:
            self._item_ready.clear()
            if self._results:
                return self._results.popleft()
            if self._charts:
                frame = self._charts.popleft()
                self._forget_chart(frame)
                return frame
            await self._item_ready.wait()


class ServerChannel:
    """CONTRACT v1 WebSocket channel (command/ack + chart-data)."""

    def __init__(
        self,
        ctx: BridgeContext,
        bus: Any,
        *,
        rest_client: RestClient | None = None,
        sync_engine: SyncEngine | None = None,
        chart_service: ChartService | None = None,
        executor: CommandExecutor | None = None,
        policy_service: Any | None = None,
        enrolment: Any | None = None,
        manifest_tracker: ManifestTracker | None = None,
        dead_after_s: float = HEARTBEAT_DEAD_S,
        result_ack_timeout_s: float = RESULT_ACK_TIMEOUT_S,
    ) -> None:
        self.ctx = ctx
        self.bus = bus  # kept for the local dashboard bus; the server channel no longer consumes it
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # Set by _request_ws_open() to interrupt a reconnect backoff
        # immediately (§3.4: pending_commands > 0 with no WS live must
        # open/refresh the WS now, not after the backoff expires).
        self._wake = asyncio.Event()
        self._ws: Any = None
        self.dead_after_s = dead_after_s
        self._outbound = _OutboundQueue()
        # Lifecycle mutual exclusion: start()/stop() are reachable from
        # concurrent callers (app startup, PUT /settings channel
        # restart, POST /server_channel/restart, §3.4 wake) — without a
        # lock two supervisors could run at once and the first would be
        # orphaned when self._task is overwritten.
        self._lifecycle_lock = asyncio.Lock()
        # Set by the receive loop on the first frame of the CURRENT
        # session (a plain attribute, not a task-stashed flag: the
        # session can end via the sender/heartbeat while the receiver
        # is still running, and a flag read from a not-yet-finished
        # task reported healthy sessions as failed — backoff never
        # reset).
        self._session_got_frame = False
        # One account-switch sync at a time (§7.3): the heartbeat loop
        # detects a login change every tick — without a guard two
        # consecutive heartbeats during a long sync each spawn a
        # concurrent history sync (double fetch, duplicate batches).
        self._account_switch_sync_task: asyncio.Task[None] | None = None
        # Chart subscriptions with a poll already executing (their MT5
        # fetch can take seconds; without this guard a slow fetch
        # stacks a new task per 1 s scheduler tick for the same sub).
        self._chart_poll_inflight: set[str] = set()
        # §5.3 client-side liveness: the session is dead when the
        # server stops REPLYING to heartbeats — any other server frame
        # does not prove the heartbeat path is alive (contract §5.3:
        # the server MUST reply to each client heartbeat). Updated on
        # session start and on every server ``heartbeat`` frame.
        self._last_heartbeat_reply_at: float = 0.0
        # Fix 7 (§17.1.3 adaptive chart budget): burst allowance for
        # the connect warm-up, armed per session in _session().
        self._chart_burst_remaining = 0
        self._chart_burst_deadline = 0.0  # time.monotonic() deadline
        # Fix 7 accounting: frames dropped / coalesced (published in
        # server_channel_state by _refresh_queue_state; the drop
        # warning is rate-limited, the counts are not).
        self._chart_dropped = 0
        self._chart_coalesced = 0
        self._chart_dropped_since_log = 0
        self._chart_last_drop_log_at = 0.0
        # Subscription-poll tick warnings, throttled (see
        # CHART_TICK_WARN_INTERVAL_S): last warn time + suppressed
        # count since, per warning kind.
        self._chart_tick_warn_at: dict[str, float] = {}
        self._chart_tick_warn_suppressed: dict[str, int] = {}
        # Fix 8 (heartbeat RTT): timing of the last WS heartbeat SENT,
        # so a server echo of sent_at_ms / client_time can be turned
        # into rtt_ms. _last_rtt_ms is None until such an echo arrives
        # — no RTT is fabricated from an unsolicited server frame.
        self._last_heartbeat_sent_at_ms: int | None = None
        self._last_heartbeat_client_time: str | None = None
        self._last_rtt_ms: int | None = None
        # Pending results are DURABLE (§6.5 + reliability phase): an
        # in-memory-only queue loses acknowledged results on a Bridge
        # restart mid-operation. The store file is created lazily on
        # the first persisted result; construction only reads it.
        self._durable_store = DurableResultStore(ctx.settings.data_dir / "pending_results.jsonl")
        self._pending_results: BoundedPendingQueue[dict[str, Any]] = DurableResultQueue(
            32, "channel/results", self._durable_store
        )
        # Wave 40 result-ack bookkeeping: correlation_id → monotonic
        # time of the last successful socket send still awaiting the
        # Platform's ack, and the set of correlation ids with a copy
        # currently queued on the outbound wire queue. A pending
        # result is removed ONLY by its ack; the sent-at stamp drives
        # the ack-timeout re-send, the queued set prevents duplicate
        # wire copies piling up behind a slow send loop.
        self.result_ack_timeout_s = result_ack_timeout_s
        self._result_sent_at: dict[str, float] = {}
        self._result_queued: set[str] = set()
        self._record_restart_recovery()
        # Consecutive WS-handshake auth failures (HTTP 401/403).
        # At MAX_WS_AUTH_FAILURES the channel asks enrolment to
        # revalidate once instead of hammering the handshake; the
        # count resets on any success or non-auth failure.
        self._ws_auth_failures = 0
        # In-flight chart.request tasks (latency hot spot 1): chart
        # fetches run off the receive loop so a slow MT5 fetch can
        # never delay the next incoming command. Tracked so session
        # teardown can cancel them (like the other session tasks) and
        # so a finished task is never GC'd mid-flight.
        self._chart_request_tasks: set[asyncio.Task[None]] = set()
        self._last_server_frame_at: float = 0.0
        self._last_hb_sent_mono: float = 0.0
        self._last_history_sync_at: float = 0.0
        self._history_sync_task: asyncio.Task[Any] | None = None
        self._last_login: str | None = None
        self._rest = rest_client
        self._sync = sync_engine
        self._chart = chart_service
        self._executor = executor
        # W6: policy-envelope gate + trailing/breakeven executor (built
        # in _ensure_components; injectable for tests via the kwarg).
        self._policy: Any = policy_service
        # Enrolment state machine (§5.1: device enrolled first via
        # REST — the channel must not open the WS until REGISTERED).
        # Falls back to ctx.enrolment when not injected (app startup
        # wires it on the context); None = ungated (legacy callers).
        self._enrolment = enrolment if enrolment is not None else getattr(ctx, "enrolment", None)
        # Manifest tracker (§4.1), shared with the enrolment manager
        # when it has one so REST + WS agree on what the server has.
        self._manifest_tracker = (
            manifest_tracker or getattr(self._enrolment, "manifest_tracker", None) or ManifestTracker()
        )
        self._rest_heartbeat_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def rest_client(self) -> RestClient | None:
        return self._rest

    @property
    def sync_engine(self) -> SyncEngine | None:
        return self._sync

    def recent_command_executions(self, limit: int = 50) -> dict[str, Any]:
        """Recent server-channel command lifecycle for the C4 GUI.

        ``executions`` is the executor's bounded in-memory history
        (true local lifecycle states, newest first); ``pending_results``
        is the count of ``action.result`` frames still queued for
        delivery to the server (§6.5, durable across restarts). When
        the executor has never been created (channel never opened) the
        history is empty — never a fabricated entry.
        """
        executor = self._executor
        return {
            "executions": executor.recent_executions(limit) if executor is not None else [],
            "pending_results": len(self._pending_results),
            "executor_available": executor is not None,
        }

    def _device_id(self) -> str:
        return self.ctx.get_or_create_device_id()

    def _telemetry(self):  # TelemetryEmitter | None (ARCHITECTURE-CONTRACT §8)
        return getattr(self.ctx, "telemetry", None)

    def _healing(self):  # SelfHealingRegistry | None (§8)
        return getattr(self.ctx, "self_healing", None)

    def _record_restart_recovery(self) -> None:
        """Bridge restart mid-operation (§8): persisted
        unacknowledged results were re-queued from the durable store
        at construction — record it in the self-healing matrix so the
        diagnostics summary shows the recovery."""
        healing = self._healing()
        if healing is None or len(self._pending_results) == 0:
            return
        healing.handle(
            Scenario.BRIDGE_RESTART_MID_OPERATION,
            HealingContext(persisted_results=len(self._pending_results)),
        )

    def _bound_account_id(self) -> str | None:
        login = self.ctx.driver.connection_state_dict().get("login")
        return str(login) if login is not None else None

    def _note_bound_login(self, login: str | None) -> None:
        """React to the bound MT5 login observed on a heartbeat tick.

        - First bind (None → login) or switch (login A → B): the
          server resolves entitlements against the bound account
          (e.g. the demo carve-out), so ask enrolment to re-resolve
          them immediately. Enrolment can legitimately run BEFORE
          the account binds — without this trigger the enrol-time
          snapshot (auto_trade=false) rejected server-authorized
          trades until a manual restart (2026-12-30 incident). The
          periodic entitlement refresh is the backstop.
        - Switch only (§7.3): invalidate pending old-account
          commands and trigger a fresh sync (account → positions →
          history), one sync at a time — the check runs on EVERY
          heartbeat tick, and two ticks during a long sync must not
          spawn concurrent history fetches.
        """
        if login is not None and login != self._last_login:
            if self._last_login is None:
                logger.info("[CHANNEL] MT5 account bound ({}) — refreshing entitlements", login)
                reason = "account_bind"
            else:
                logger.warning("[CHANNEL] MT5 account switched {} → {} — fresh sync (§7.3)", self._last_login, login)
                reason = "account_switch"
                if self._sync is not None:
                    self._sync.reset_for_account_switch()
                    if self._account_switch_sync_task is None or self._account_switch_sync_task.done():
                        self._account_switch_sync_task = asyncio.create_task(self._sync.handle_sync_request())
            request_refresh = getattr(self._enrolment, "request_entitlement_refresh", None)
            if callable(request_refresh):
                request_refresh(reason)
        self._last_login = login

    # ------------------------------------------------------------------
    # B2 state machine: heartbeat timestamps + queue/send-gate state.
    # Every heartbeat — WS or REST — is recorded here, as an epoch
    # (the fields the dashboard already reads) AND as ISO-8601 UTC +
    # local timestamps, with ``heartbeat_via`` naming the transport.
    # A heartbeat the server recorded must never display as "—".
    # ------------------------------------------------------------------
    @staticmethod
    def _iso_now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _iso_local_now() -> str:
        return datetime.now().astimezone().isoformat()

    def _note_heartbeat_sent(self, via: str) -> None:
        state = self.ctx.server_channel_state
        state["last_heartbeat_at"] = time.time()
        state["last_heartbeat_sent_at"] = self._iso_now()
        state["last_heartbeat_sent_at_local"] = self._iso_local_now()
        state["heartbeat_via"] = via

    def _note_heartbeat_received(self, via: str, *, server_time: str | None = None, rtt_ms: int | None = None) -> None:
        state = self.ctx.server_channel_state
        state["last_server_heartbeat_at"] = time.time()
        state["last_heartbeat_received_at"] = self._iso_now()
        state["last_heartbeat_received_at_local"] = self._iso_local_now()
        state["heartbeat_via"] = via
        if via == "ws" and self._last_hb_sent_mono > 0.0:
            # Local send→receive diagnostic (E2E sync fixes): time
            # from our last heartbeat send to this server heartbeat.
            # Deliberately separate from _last_rtt_ms — only a server
            # echo of our sent_at_ms / client_time ever feeds the
            # echo RTT (Fix 8); this value never enters the heartbeat
            # payload and never shadows the rtt_ms parameter below.
            ws_rtt_ms = round(max(0.0, (time.monotonic() - self._last_hb_sent_mono) * 1000.0), 2)
            state["ws_rtt_ms"] = ws_rtt_ms
        if server_time is not None:
            # The server's own clock at the heartbeat (§3.4 response).
            state["last_heartbeat_server_time"] = server_time
        if rtt_ms is not None:
            # Fix 8: measured round-trip (only ever from a server echo
            # of our own sent_at_ms / client_time — see
            # _heartbeat_rtt_from_reply); the dashboard and the next
            # heartbeat payload read it from here.
            state["last_rtt_ms"] = rtt_ms

    # ------------------------------------------------------------------
    # Fix 8 — heartbeat RTT fields (§5.3).
    # ------------------------------------------------------------------
    def _build_heartbeat_payload(self) -> dict[str, Any]:
        """WS heartbeat payload (§5.3).

        ``sent_at_ms`` (epoch milliseconds) + ``client_time`` (ISO-8601
        UTC) let the server fill ``connector_devices.last_rtt_ms``
        and its adaptive TTL; ``rtt_ms`` is included only once this
        bridge has actually measured one from a server echo (see
        ``_heartbeat_rtt_from_reply``) — it is omitted, never null,
        until then. The send timestamps are remembered so an echo can
        be matched to the heartbeat it answers.
        """
        sent_at_ms = int(time.time() * 1000)
        client_time = self._iso_now()
        self._last_heartbeat_sent_at_ms = sent_at_ms
        self._last_heartbeat_client_time = client_time
        # Monotonic send timestamp for the local send→receive RTT
        # diagnostic in _note_heartbeat_received (state["ws_rtt_ms"]);
        # it never feeds the echo RTT above.
        self._last_hb_sent_mono = time.monotonic()
        payload: dict[str, Any] = {
            "type": "heartbeat",
            "device_id": self._device_id(),
            "sent_at_ms": sent_at_ms,
            "client_time": client_time,
        }
        if self._last_rtt_ms is not None:
            payload["rtt_ms"] = self._last_rtt_ms
        return payload

    def _heartbeat_rtt_from_reply(self, msg: dict[str, Any]) -> int | None:
        """Round-trip ms from a server heartbeat reply, or None.

        Only an ECHO of timing this bridge sent counts: the reply's
        ``sent_at_ms`` (preferred — unambiguous, clock-independent),
        or its ``client_time`` matching the last heartbeat sent (then
        the RTT is measured against that send's local timestamp).
        A bare ``{"type": "heartbeat"}`` reply — what the current
        server and all test mocks send — carries no echo, so this
        returns None and ``last_rtt_ms`` stays unset: no RTT is
        fabricated, and ``rtt_ms`` awaits a server-side echo. A
        ``server_time`` field is the server's clock, not an echo, and
        is deliberately NOT used (clock skew would corrupt the RTT).
        Out-of-range values (negative, or older than the 45 s session
        death) are rejected as stale/corrupt rather than recorded.
        """
        now_ms = int(time.time() * 1000)
        echoed = msg.get("sent_at_ms")
        if isinstance(echoed, (int, float)) and not isinstance(echoed, bool):
            rtt = now_ms - int(echoed)
            if 0 <= rtt <= int(self.dead_after_s * 1000):
                return rtt
            return None
        client_time = msg.get("client_time")
        if (
            isinstance(client_time, str)
            and client_time == self._last_heartbeat_client_time
            and self._last_heartbeat_sent_at_ms is not None
        ):
            rtt = now_ms - self._last_heartbeat_sent_at_ms
            if 0 <= rtt <= int(self.dead_after_s * 1000):
                return rtt
        return None

    def _refresh_queue_state(self) -> None:
        """Publish bounded-queue depth + send-gate state.

        Data sending is gated on enrolment (§5.1: the channel must
        not open, and sync must not send, before REGISTERED). While
        gated the outbound queue is BOUNDED (128) and the pending
        results queue is BOUNDED (32, durable) — they cannot grow
        without bound — but health must say so honestly instead of
        letting a stuck queue look like a healthy idle: ``send_gated``
        names the gate and ``send_gated_reason`` the exact enrolment
        state + server reason behind it.
        """
        state = self.ctx.server_channel_state
        state["outbound_queued"] = self._outbound.total_queued
        state["pending_results"] = len(self._pending_results)
        # Fix 7: chart budget accounting — drops/coalesces are visible
        # in the state instead of only in the log.
        state["chart_frames_dropped"] = self._chart_dropped
        state["chart_frames_coalesced"] = self._chart_coalesced
        state["chart_burst_remaining"] = self._chart_burst_remaining
        if self._last_rtt_ms is not None:
            state["last_rtt_ms"] = self._last_rtt_ms
        if self._enrolment is not None:
            enrol = self._enrolment.to_dict()
            gated = enrol.get("state") != "registered"
            state["send_gated"] = gated
            if gated:
                reason = enrol.get("last_error_message") or enrol.get("last_error") or enrol.get("state")
                state["send_gated_reason"] = f"enrolment {enrol.get('state')}: {reason}"
            else:
                state["send_gated_reason"] = None
        else:
            state["send_gated"] = False
            state["send_gated_reason"] = None

    # ------------------------------------------------------------------
    # REST heartbeat → WS (§3.4) + manifest (§4.1)
    # ------------------------------------------------------------------
    def _is_ws_live(self) -> bool:
        """True when a WS session is currently up."""
        return self._ws is not None and bool(self.ctx.server_channel_state.get("connected"))

    def _request_ws_open(self) -> bool:
        """Open/refresh the WS now (§3.4: ``pending_commands > 0`` and
        no WS live). Returns True when an open was (re)triggered.

        - WS live → nothing to do.
        - The ``_run`` supervisor is alive (connecting, or backing
          off between attempts) → wake it so it reconnects
          immediately instead of sleeping out the backoff.
        - The supervisor is not running at all (and the channel is
          not stopping) → ``start()`` it, provided enrolment allows
          a connection (REGISTERED, or ungated legacy callers).
        """
        if self._is_ws_live():
            return False
        if self._task is not None and not self._task.done():
            self._wake.set()
            logger.info("[CHANNEL] pending commands with no WS live — waking reconnect (§3.4)")
            return True
        if self._stop.is_set():
            return False
        if self._enrolment is not None and self._enrolment.to_dict().get("state") != "registered":
            return False
        logger.info("[CHANNEL] pending commands with no WS live — (re)opening the channel (§3.4)")
        self.start()
        return True

    async def _wait_backoff(self, delay: float) -> None:
        """Sleep ``delay`` unless stopped or woken (``_request_ws_open``).

        A wake interrupts the backoff immediately; the wait consumes
        the wake event so a stale wake cannot skip a later backoff.
        """
        stop_task = asyncio.create_task(self._stop.wait())
        wake_task = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait(
                {stop_task, wake_task},
                timeout=delay,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (stop_task, wake_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)
            self._wake.clear()

    def _maybe_send_manifest_update(self) -> bool:
        """Send the §4.1 ``manifest.update`` WS envelope if the
        manifest changed since the server last saw it.

        Returns True when a frame was enqueued. The frame is a
        ``MessageEnvelope`` with ``event_type: "manifest.update"``
        (contract §4.1) carrying the same payload the REST POST
        carries; the server treats it the same as the REST post. The
        hash is marked sent once enqueued — the REST post at
        enrolment is the authoritative delivery, so a frame dropped
        later by a full outbound queue loses nothing the server does
        not already have.
        """
        manifest = build_manifest(self._device_id(), driver=self.ctx.driver)
        if not self._manifest_tracker.is_changed(manifest):
            return False
        envelope = build_manifest_update_envelope(
            manifest,
            user_id=self._rest.user_id if self._rest is not None else None,
        )
        self._outbound.put_result(envelope)
        self._manifest_tracker.mark_sent(manifest)
        logger.info("[CHANNEL] manifest changed — sent manifest.update (hash {})", manifest["manifest_hash"])
        return True

    async def _maybe_publish_manifest_rest(self) -> None:
        """POST the §4.1 manifest over REST when the WS is down.

        Best-effort: a failure is logged and retried on the next
        change / heartbeat — it must never kill the heartbeat loop.
        """
        if self._rest is None:
            return
        try:
            manifest = build_manifest(self._device_id(), driver=self.ctx.driver)
            await self._manifest_tracker.send_via_rest(self._rest, manifest)
        except Exception as exc:  # noqa: BLE001 — manifest must never break the loop
            logger.warning("[CHANNEL] manifest REST post failed ({}); will retry", type(exc).__name__)

    def _ensure_components(self) -> None:
        """Build the REST/sync/chart/command components (unless injected)."""
        device_id = self._device_id()
        if self._rest is None:
            self._rest = RestClient(self.ctx.settings, device_id, enrolment=self._enrolment)
            self.ctx.rest_client = self._rest
        elif self._enrolment is not None and getattr(self._rest, "enrolment", None) is None:
            # Injected REST client (app lifespan) — attach the state
            # machine so 401 re-enrolments are reflected in it (§3.2).
            self._rest.enrolment = self._enrolment
        if self._sync is None:
            self._sync = SyncEngine(
                self._rest,
                self.ctx,
                checkpoint_store=SyncCheckpointStore(self.ctx.settings.data_dir / CHECKPOINT_FILENAME),
            )
            self.ctx.sync_engine = self._sync
        if self._sync.journal is None:
            from ..journal.collector import JournalCollector

            self._sync.journal = JournalCollector(
                checkpoint=self._sync.checkpoint,
                persist_checkpoint=self._sync._persist_checkpoint,
                broker_offset_minutes=self.ctx.settings.broker_utc_offset_minutes,
            )
        if self._chart is None:
            from ..server.chart import bind_mt5_fetchers

            fetch_candles, fetch_ticks, ensure_market_watch = bind_mt5_fetchers(self.ctx)
            self._chart = ChartService(
                fetch_candles=fetch_candles,
                fetch_ticks=fetch_ticks,
                ensure_market_watch=ensure_market_watch,
                # Canonical → broker resolution for chart frames
                # (server sends XAUUSD, broker may call it GOLD#).
                # Shared with the order path: one cached inventory.
                symbol_resolver=get_symbol_resolver(self.ctx),
            )
        if self._executor is None:
            rest = self._rest
            # B3 (P3 v2): the v2 flag is the flag half of the
            # open_order gate — the other half is the negotiated v2
            # envelope, checked per command in the validator. The
            # flag defaults ON (``BridgeSettings.enable_v2_open_order``;
            # opt-out via ``NSE_BRIDGE_ENABLE_V2_OPEN_ORDER=0``).
            # The flag alone never opens an open; without it, v2 opens
            # stay UnsupportedOperation.
            # §17.4 (P0-1): the modify_pending gate is the same shape
            # with the opposite default — explicit opt-in
            # (``BridgeSettings.enable_modify_pending``; opt-in via
            # ``NSE_BRIDGE_ENABLE_MODIFY_PENDING=1``) AND a qualifying
            # local version (>= MODIFY_PENDING_MIN_VERSION "1.4.1").
            # No wire channel carries the minimum version (the Platform
            # never sends one), so the version floor is checked
            # locally against this Bridge's own version; the Platform
            # enforces the same floor server-side before sending.
            # P1-5 symbol allowlist: the operator's configured
            # ``allowed_symbols`` (config.json /
            # ``NSE_BRIDGE_ALLOWED_SYMBOLS``; empty = unconfigured, no
            # restriction). The validator enforces it at step 5c,
            # before dispatch and before any MT5 call.
            # P2-1: BOTH gates are passed as live-reading callables,
            # not process-start snapshots — the validator re-reads the
            # settings on every command, so toggling either flag
            # (PUT /settings, or config.json + channel restart) takes
            # effect on the NEXT command with no channel rebuild and
            # no process restart. The v2 negotiation half is untouched
            # (still per-frame, fail-closed) and the startup defaults
            # are unchanged.
            validator = CommandValidator(
                device_id,
                get_account_id=self._bound_account_id,
                entitlements=lambda: rest.entitlements,
                modify_pending_proven=lambda: modify_pending_gate_open(
                    enabled=self.ctx.settings.enable_modify_pending,
                    bridge_version=BRIDGE_VERSION,
                ),
                open_order_authorized=lambda: self.ctx.settings.enable_v2_open_order,
                allowed_symbols=self.ctx.settings.allowed_symbols_set,
            )
            self._executor = CommandExecutor(
                self.ctx,
                validator,
                results_queue=self._pending_results,
                user_id=rest.user_id,
                telemetry=getattr(self.ctx, "telemetry", None),
            )
        if self._policy is None:
            # W6 (D-5): the policy-envelope gate + trailing/breakeven
            # executor. Dormant until a valid, fresh ``policy.envelope``
            # frame arrives (CONTRACT v1 §5.2, defined by the Platform
            # slice 8); unknown frames are ignored, so the service
            # stays dormant in production until the Platform sends one.
            # Executed/failed moves persist in the durable policy-move
            # store (P1-8) when the app wired one onto the context.
            from ..server.policy import PolicyService

            self._policy = PolicyService(
                self.ctx,
                telemetry=getattr(self.ctx, "telemetry", None),
                move_store=getattr(self.ctx, "policy_move_store", None),
            )
            # Publish the handle onto the context so the command path
            # (direct trade_trailing_stop / trade_break_even v2
            # commands, §14.2) can install ticket-scoped rules into
            # the SAME service the poll executor consumes. The dispatch
            # fails closed when the handle is absent (no channel yet).
            self.ctx.policy_service = self._policy

    def start(self) -> None:
        """Start the supervised channel exactly once.

        A second start() while a supervisor is alive is a no-op —
        callers race (app startup, settings PUT, restart endpoint, §3.4
        wake), and an unconditional create_task would orphan the first
        supervisor while overwriting ``self._task`` (double connections
        to the Platform, duplicated results).
        """
        if self.running:
            logger.debug("[CHANNEL] start() while already running — no-op")
            return
        url = self.ctx.settings.resolved_server_ws_url
        try:
            validate_server_url(url)
        except ValueError as exc:
            logger.error("[CHANNEL] refusing to connect: {}", exc)
            state = self.ctx.server_channel_state
            state["enabled"] = False
            state["ws_state"] = "stopped"
            state["last_error_kind"] = "config"
            state["last_error_detail"] = str(exc)
            state["last_error"] = str(exc)
            return
        if not self.ctx.settings.server_token:
            logger.warning("[CHANNEL] server_token missing — outbound channel disabled")
            state = self.ctx.server_channel_state
            state["ws_state"] = "stopped"
            state["last_error_kind"] = "config"
            state["last_error_detail"] = "server_token missing — outbound channel disabled"
            state["last_error"] = state["last_error_detail"]
            return
        self._ensure_components()
        self._stop.clear()
        self._task = asyncio.create_task(self._supervise(), name="nse-server-channel")
        self._start_rest_heartbeat()
        state = self.ctx.server_channel_state
        state["enabled"] = True
        state["url"] = url
        state["ws_state"] = "connecting"

    def _start_rest_heartbeat(self) -> None:
        """Start the REST heartbeat loop (§3.4), if not already running."""
        if self._rest_heartbeat_task is not None and not self._rest_heartbeat_task.done():
            return
        self._rest_heartbeat_task = asyncio.create_task(self._rest_heartbeat_loop(), name="nse-rest-heartbeat")

    async def _rest_heartbeat_loop(self) -> None:
        """REST heartbeat (§3.4) as the keep-alive when the WS is down.

        NOT a WS heartbeat substitute: it only proves REST reachability
        and reports ``pending_commands``. While a WS session is LIVE
        the loop idles — the WS application heartbeat is the liveness
        mechanism and the server already stamps the session row from
        it (§5.3); the REST heartbeat would be a redundant round-trip.
        It never runs unconfigured or after a terminal auth failure
        (FAILED_AUTH — the key is dead, heartbeat would just 401).
        While enrolment is retrying it keeps running, so the server
        still sees liveness. If ``pending_commands > 0`` and no WS is
        live, it wakes the WS supervisor immediately via
        ``_request_ws_open`` (§3.4) — the ``_run`` loop on its own
        only retries on its backoff schedule, so without the wake a
        pending command could wait up to 30 s. A 401 here re-enrols
        through the REST client (§3.2).
        """
        interval = max(1.0, self.ctx.settings.heartbeat_interval_s)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except TimeoutError:
                pass
            if self._stop.is_set():
                return
            if self._is_ws_live():
                continue  # WS heartbeat owns liveness while a session is up
            if self._enrolment is not None and self._enrolment.to_dict()["state"] in ("not_configured", "failed_auth"):
                continue
            rest = self._rest
            if rest is None or not self.ctx.settings.server_token:
                continue
            try:
                # The REST heartbeat is a real heartbeat: the server
                # records it while the WS is down, so it updates the
                # same last-heartbeat fields the dashboard reads —
                # otherwise the dashboard shows "—" while the server
                # recorded heartbeats in the same minute (2026-11-26).
                self._note_heartbeat_sent("rest")
                result = await rest.heartbeat()
            except Exception as exc:  # noqa: BLE001 — a failed heartbeat never kills the loop
                logger.debug("[CHANNEL] REST heartbeat failed: {}", type(exc).__name__)
                continue
            self._note_heartbeat_received("rest", server_time=result.server_time)
            self._refresh_queue_state()
            logger.debug("[CHANNEL] REST heartbeat ok (pending_commands={})", result.pending_commands)
            # §3.4 (verified behaviour — see _request_ws_open): the
            # server says commands are waiting and no WS is live, so
            # open/refresh the WS now instead of waiting out the
            # reconnect backoff. The WS loop on its own only retries
            # on its backoff schedule; without this wake a pending
            # command could sit undelivered for up to 30 s.
            if result.pending_commands > 0 and not self._is_ws_live():
                self._request_ws_open()
            elif (
                not self._is_ws_live()
                and (self._task is None or self._task.done())
                and not self._stop.is_set()
                and self.ctx.server_channel_state.get("enabled")
                and self.ctx.server_channel_state.get("last_error_kind") != "config"
            ):
                # Wave 25: supervisor dead (crash / enrolment gate)
                # while REST + enrolment are alive — restart it even
                # with no commands pending, instead of waiting for a
                # command to notice the Bridge is offline.
                # _request_ws_open re-checks enrolment REGISTERED.
                self._request_ws_open()
            # §4.1: while the WS is down, a changed manifest still
            # reaches the server over REST (the WS frame is the
            # mid-session path; the REST post is the offline path).
            if not self._is_ws_live():
                await self._maybe_publish_manifest_rest()

    async def stop(self) -> None:
        """Clean shutdown (§5.4: close() frame; the supervisor exits).

        Serialized against start()/restarts via the lifecycle lock so
        a concurrent restart cannot interleave a stop with a fresh
        supervisor's task creation.
        """
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._stop.set()
        heartbeat_task, self._rest_heartbeat_task = self._rest_heartbeat_task, None
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 — shutdown must never raise
                logger.debug("[CHANNEL] REST heartbeat task await during stop failed: {}", type(exc).__name__)
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close(code=1000, reason="shutdown")
            except Exception as exc:  # noqa: BLE001 — shutdown must never raise
                logger.debug("[CHANNEL] ws.close during stop failed: {}", type(exc).__name__)
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 — shutdown must never raise
                    logger.debug("[CHANNEL] channel task await during stop failed: {}", type(exc).__name__)
            self._task = None
        if self._rest is not None:
            await self._rest.close()
        state = self.ctx.server_channel_state
        state["enabled"] = False
        state["connected"] = False
        state["ws_state"] = "stopped"
        state["next_attempt_at"] = None

    # ------------------------------------------------------------------
    async def _supervise(self) -> None:
        """Watchdog around ``_run`` (wave 25 auto-recover).

        ``_run`` already reconnects forever across transport drops,
        but any exception OUTSIDE its connect try-block (enrolment
        gate, backoff bookkeeping, a future refactor) used to kill
        the supervisor task permanently: the Bridge stayed offline
        until a manual restart even though the process, REST
        heartbeat and enrolment were all alive. The watchdog
        restarts ``_run`` after a backoff whenever it exits or
        raises while the channel is not stopping, and exposes the
        reason in the channel state instead of dying silently.
        """
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._run()
                if self._stop.is_set():
                    return
                detail = "channel supervisor exited unexpectedly — restarting"
                logger.error("[CHANNEL] {}", detail)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — watchdog must never die with _run
                if self._stop.is_set():
                    return
                detail = f"channel supervisor crashed: {type(exc).__name__}: {exc}"[:200]
                logger.exception("[CHANNEL] {} — restarting", detail)
            state = self.ctx.server_channel_state
            state["connected"] = False
            state["ws_state"] = "retrying"
            state["last_error"] = detail
            state["last_error_detail"] = detail
            state["last_error_kind"] = "ws_transport"
            state["supervisor_restarts"] = int(state.get("supervisor_restarts", 0)) + 1
            delay = backoff_with_jitter(
                backoff_delay(
                    attempt,
                    initial_s=self.ctx.settings.reconnect_initial_ms / 1000.0,
                    cap_s=self.ctx.settings.reconnect_max_ms / 1000.0,
                )
            )
            attempt += 1
            state["next_attempt_at"] = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
            await self._wait_backoff(delay)

    async def _run(self) -> None:
        url = self.ctx.settings.resolved_server_ws_url
        attempt = 0
        last_blocked_detail: str | None = None
        while not self._stop.is_set():
            # §5.1 gate: identity is established by the prior
            # register-device call — never open the WS before the
            # device is REGISTERED. While enrolment is still retrying
            # this waits; on FAILED_AUTH the channel stays down with
            # the reason exposed (no retry with the same key, §3.1).
            if self._enrolment is not None:
                enrolled = await self._enrolment.wait_until_registered(self._stop)
                if not enrolled:
                    state = self.ctx.server_channel_state
                    state["connected"] = False
                    status = self._enrolment.to_dict()
                    # WS-auth failure and enrolment failure are
                    # different failures with different fixes: name
                    # the enrolment state AND the server's verbatim
                    # reason (e.g. key_revoked — key revoked).
                    detail = f"enrolment {status['state']}"
                    if status.get("last_error"):
                        detail += f": {status['last_error']}"
                    if status.get("last_error_message"):
                        detail += f" — {status['last_error_message']}"
                    state["last_error"] = detail
                    state["last_error_detail"] = detail
                    state["last_error_kind"] = "enrolment"
                    state["ws_state"] = "blocked_enrolment"
                    state["next_attempt_at"] = status.get("next_retry_at")
                    if detail != last_blocked_detail:
                        logger.error("[CHANNEL] not connecting — {}", detail)
                        last_blocked_detail = detail
                    if self._stop.is_set():
                        break
                    # Wave 25 auto-recover: do NOT return here. FAILED
                    # enrolment slow-retries (60 s) and a new key
                    # relaunches enrolment after FAILED_AUTH — both
                    # can reach REGISTERED later, but a returned
                    # supervisor never noticed and the Bridge stayed
                    # offline until a manual restart (REST heartbeat
                    # only restarted the channel when commands were
                    # already pending). Wait wakeably and re-check the
                    # gate; _request_ws_open() can cut the wait short.
                    await self._wait_backoff(ENROLMENT_BLOCKED_RECHECK_S)
                    continue
                last_blocked_detail = None
            try:
                logger.info("[CHANNEL] connecting to {}", url)
                self.ctx.server_channel_state["ws_state"] = "connecting"
                import websockets  # lazy import keeps startup fast

                headers = {
                    "Authorization": f"Bearer {self.ctx.settings.server_token}",
                    "X-NSE-Device-Id": self._device_id(),
                }
                async with websockets.connect(
                    url,
                    additional_headers=headers,
                    ping_interval=None,  # §5: no ping frames — the 15 s app heartbeat is liveness
                    max_size=16 * 1024 * 1024,
                    # Explicit proxy route (settings.network_proxy):
                    # same sanctioned route the REST client uses. SOCKS
                    # proxies require the python-socks extra (bundled).
                    proxy=self.ctx.settings.network_proxy or None,
                ) as ws:
                    self._ws = ws
                    self._last_server_frame_at = time.monotonic()
                    state = self.ctx.server_channel_state
                    state["connected"] = True
                    state["ws_state"] = "connected"
                    state["last_connected_at"] = time.time()
                    state["last_error"] = None
                    state["last_error_kind"] = None
                    state["last_error_detail"] = None
                    state["last_error_http_status"] = None
                    state["next_attempt_at"] = None
                    self._ws_auth_failures = 0
                    state["ws_auth_failures"] = 0
                    logger.info("[CHANNEL] connected to {}", url)
                    telemetry = self._telemetry()
                    if telemetry is not None:
                        telemetry.info(
                            "channel.connected",
                            component="realtime.channel",
                            details={"reconnect": attempt > 0, "attempt": attempt},
                        )
                    got_frame = await self._session(ws)
                    # Backoff resets on a SUCCESSFUL session (§5.4): a
                    # session that exchanged at least one frame counts.
                    attempt = 0 if got_frame else attempt + 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — any disconnect error restarts the loop
                info = classify_ws_connect_error(exc)
                state = self.ctx.server_channel_state
                state["connected"] = False
                state["reconnects"] = int(state.get("reconnects", 0)) + 1
                # Never report a bare exception type name ("InvalidStatus")
                # as the error: the dashboard must show the exact failure
                # — HTTP status + the server's verbatim reason.
                state["last_error_kind"] = info["kind"]
                state["last_error_detail"] = info["detail"]
                state["last_error"] = info["detail"]
                state["last_error_http_status"] = info["http_status"]
                if info["kind"] == "ws_auth":
                    self._ws_auth_failures += 1
                    state["ws_state"] = "auth_failed"
                    state["ws_auth_failures"] = self._ws_auth_failures
                    if self._ws_auth_failures >= MAX_WS_AUTH_FAILURES:
                        # The key validates over REST but the WS
                        # handshake keeps 401ing — the device session
                        # is stale. Ask enrolment to re-register once
                        # per threshold crossing instead of hammering
                        # the handshake with the same key; if the key
                        # itself is bad the revalidation lands in
                        # FAILED_AUTH and the channel stays down.
                        self._ws_auth_failures = 0
                        state["ws_auth_failures"] = 0
                        enrolment = self._enrolment
                        if enrolment is not None and hasattr(enrolment, "request_revalidation"):
                            enrolment.request_revalidation()
                else:
                    self._ws_auth_failures = 0
                    state["ws_auth_failures"] = 0
                    state["ws_state"] = "retrying"
                logger.warning("[CHANNEL] disconnected: {} — reconnecting", info["detail"])
                telemetry = self._telemetry()
                if telemetry is not None:
                    telemetry.warn(
                        "channel.disconnected",
                        component="realtime.channel",
                        error_code=type(exc).__name__,
                        details={"reconnects": state["reconnects"]},
                    )
                healing = self._healing()
                if healing is not None:
                    healing.handle(
                        Scenario.WS_DROP,
                        HealingContext(ws_connected=False, ws_was_connected=True),
                    )
                attempt += 1
            finally:
                self._ws = None
                state = self.ctx.server_channel_state
                state["connected"] = False
                if state.get("ws_state") == "connected":
                    # The session ended without an exception (e.g. the
                    # heartbeat loop declared it dead) — a reconnect
                    # follows unless stopping, so say retrying, not
                    # connected.
                    state["ws_state"] = "retrying"
            if self._stop.is_set():
                break
            delay = backoff_with_jitter(
                backoff_delay(
                    attempt,
                    initial_s=self.ctx.settings.reconnect_initial_ms / 1000.0,
                    cap_s=self.ctx.settings.reconnect_max_ms / 1000.0,
                )
            )
            self.ctx.server_channel_state["next_attempt_at"] = (
                datetime.now(UTC) + timedelta(seconds=delay)
            ).isoformat()
            logger.info("[CHANNEL] reconnect in {:.2f}s (attempt {})", delay, attempt)
            await self._wait_backoff(delay)

    # ------------------------------------------------------------------
    async def _session(self, ws: Any) -> bool:
        """One WS session. Returns True when at least one frame was
        received from the server (a successful session, §5.4)."""
        self._last_server_frame_at = time.monotonic()
        self._last_heartbeat_reply_at = time.monotonic()
        self._session_got_frame = False
        # Fix 7: arm the connect warm-up burst (§17.1.3 adaptive
        # budget) — a fresh session is when the server sends 20+
        # subscriptions at once. The allowance is per session: a
        # reconnect re-arms it, steady state never refills it.
        self._chart_burst_remaining = CHART_BURST_FRAMES
        self._chart_burst_deadline = time.monotonic() + CHART_BURST_WINDOW_S
        # Fresh session: publish the bounded-queue depth + send-gate
        # state so health never shows a stale queue picture.
        self._refresh_queue_state()
        # Re-send any results that never made it out (§6.5: results
        # persist in the bounded pending queue across reconnects).
        # Clear the wire queue first: anything still queued from the
        # previous session is either a chart frame (re-derivable) or a
        # result that is ALSO in the pending queue — re-enqueueing
        # from the pending queue alone avoids duplicates.
        self._outbound.clear()
        # Fresh session: every unacked result is re-sent below, so
        # last session's send stamps / queued marks are stale.
        self._result_sent_at.clear()
        self._result_queued.clear()
        for result in self._pending_results.snapshot():
            self._put_result_outbound(result)
        # §4.1: a manifest the server has not seen yet goes out as a
        # manifest.update frame on (re)connect — e.g. after enrolment
        # posted it over REST the hash is already known and this is a
        # no-op; after a registry change mid-session this is the
        # delivery.
        self._maybe_send_manifest_update()
        receiver = asyncio.create_task(self._receive_loop(ws), name="nse-channel-recv")
        heartbeat = asyncio.create_task(self._heartbeat_loop(ws), name="nse-channel-hb")
        sender = asyncio.create_task(self._send_loop(ws), name="nse-channel-send")
        chart_poll = asyncio.create_task(self._chart_poll_loop(), name="nse-channel-chart")
        policy_poll = asyncio.create_task(self._policy_poll_loop(), name="nse-channel-policy")
        got_frame = False
        try:
            done, _pending = await asyncio.wait(
                {receiver, heartbeat, sender, chart_poll, policy_poll},
                return_when=asyncio.FIRST_COMPLETED,
            )
            # Read the session flag from the shared attribute, not from
            # a task-stashed value: when the session ends via the
            # sender or heartbeat loop the receiver is still running
            # and its finally-block has not executed — a stashed flag
            # read at this point misreports a frame-exchanging session
            # as failed, so the reconnect backoff never reset.
            got_frame = self._session_got_frame
            for task in done:
                if task is receiver:
                    exc = task.exception()
                    if exc is not None:
                        raise exc
        finally:
            for task in (receiver, heartbeat, sender, chart_poll, policy_poll):
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 — teardown must never raise
                    logger.debug("[CHANNEL] session task teardown failed: {}", type(exc).__name__)
            # In-flight chart.request tasks end with the session too:
            # the fetch was abandoned with the old receive loop, and a
            # late frame would be cleared by the next session's
            # outbound reset anyway — the server re-requests.
            for task in list(self._chart_request_tasks):
                task.cancel()
            if self._chart_request_tasks:
                await asyncio.gather(*self._chart_request_tasks, return_exceptions=True)
            if self._chart is not None:
                # Subscriptions die with the WS session (§17.1.3); the
                # server re-subscribes on reconnect with fresh ids.
                self._chart.drop_all_subscriptions()
        return got_frame

    async def _receive_loop(self, ws: Any) -> None:
        async for raw in ws:
            self._session_got_frame = True
            self._last_server_frame_at = time.monotonic()
            await self._handle_server_message(raw)

    async def _heartbeat_loop(self, ws: Any) -> None:
        """Send the 15 s app heartbeat (§5.3); declare the session dead
        after 45 s without a server HEARTBEAT REPLY.

        Reply-based, not any-frame-based (contract §5.3: the server
        MUST reply to each client heartbeat): command/chart/policy
        frames are server-originated pushes and do not prove the
        heartbeat path is alive. Server-side, the mirror image holds
        since Platform PR #144 — the server's liveness timer counts
        only client-originated frames.
        """
        interval = max(1.0, self.ctx.settings.heartbeat_interval_s)
        while True:
            await asyncio.sleep(interval)
            if time.monotonic() - self._last_heartbeat_reply_at > self.dead_after_s:
                logger.warning(
                    "[CHANNEL] no server heartbeat reply for {:.0f}s — session dead (§5.3), reconnecting",
                    self.dead_after_s,
                )
                telemetry = self._telemetry()
                if telemetry is not None:
                    telemetry.warn(
                        "channel.session_dead",
                        component="realtime.channel",
                        error_code="heartbeat_timeout",
                        details={"dead_after_s": self.dead_after_s},
                    )
                healing = self._healing()
                if healing is not None:
                    healing.handle(
                        Scenario.WS_DROP,
                        HealingContext(ws_connected=False, ws_was_connected=True),
                    )
                try:
                    await ws.close(code=1000, reason="heartbeat timeout")
                except Exception as exc:  # noqa: BLE001 — close failure still ends the session
                    logger.debug("[CHANNEL] ws.close after heartbeat timeout failed: {}", type(exc).__name__)
                return
            # Account bind/switch detection (§7.3 + entitlement
            # refresh): see _note_bound_login.
            self._note_bound_login(self._bound_account_id())
            # §4.1: the registry can only change mid-session if the
            # command set changes under the running bridge — check
            # each heartbeat tick and send a manifest.update frame
            # when it did. Unchanged hash = no-op (tracker).
            self._maybe_send_manifest_update()
            self._refresh_queue_state()
            # Wave 40: re-send results whose Platform ack is overdue
            # (or that never reached the wire this session).
            self._resend_unacked_results()
            # Keep history & journal synchronized on a 60 s cadence while registered.
            now_mono = time.monotonic()
            if (
                self._sync is not None
                and self.ctx.driver.connected
                and not self.ctx.server_channel_state.get("send_gated")
                and (self._account_switch_sync_task is None or self._account_switch_sync_task.done())
                and (self._history_sync_task is None or self._history_sync_task.done())
                and now_mono - self._last_history_sync_at >= 60.0
            ):
                self._last_history_sync_at = now_mono
                self._history_sync_task = asyncio.create_task(self._sync.sync_history())
            try:
                await ws.send(json.dumps(self._build_heartbeat_payload()))
                self._note_heartbeat_sent("ws")
            except Exception as exc:  # noqa: BLE001 — a failed send ends the session
                logger.debug("[CHANNEL] heartbeat send failed: {}", type(exc).__name__)
                return

    async def _send_loop(self, ws: Any) -> None:
        while True:
            frame = await self._outbound.get()
            if frame.get("event_type") == "action.result" and frame.get("correlation_id"):
                self._result_queued.discard(str(frame["correlation_id"]))
            try:
                await ws.send(json.dumps(frame, default=str))
            except Exception as exc:  # noqa: BLE001 — a failed send ends the session
                logger.debug("[CHANNEL] frame send failed: {}", type(exc).__name__)
                # Re-queue results (they persist in the pending queue
                # anyway); chart frames are dropped — re-derivable.
                if frame.get("event_type") == "action.result":
                    self._put_result_outbound(frame)
                return
            self._refresh_queue_state()
            if frame.get("event_type") == "action.result" and frame.get("correlation_id"):
                # Wave 40: a socket send is NOT delivery. The result
                # stays in the durable pending queue until the
                # Platform acks its command_id after ingest; the
                # stamp drives the ack-timeout re-send. Deleting on
                # send (the old behaviour) lost the result whenever
                # the Platform crashed between send and ingest.
                self._result_sent_at[str(frame["correlation_id"])] = time.monotonic()

    async def _chart_poll_loop(self) -> None:
        """Poll due chart subscriptions (§17.1) and enqueue deltas.

        One poll per subscription at a time: the scheduler ticks every
        second, but an MT5 fetch can take seconds (or hit the 30 s
        chart timeout) — without the in-flight guard a slow fetch
        stacked a new task per tick for the same subscription.
        """
        while True:
            await asyncio.sleep(1.0)
            if self._chart is None or self._ws is None:
                continue
            now = time.monotonic()
            for sub in self._chart.poll_due(now):
                if sub.subscription_id in self._chart_poll_inflight:
                    continue
                self._chart_poll_inflight.add(sub.subscription_id)
                task = asyncio.create_task(self._poll_subscription(sub))
                task.add_done_callback(self._chart_poll_done(sub.subscription_id))

    def _chart_poll_done(self, subscription_id: str) -> Callable[[asyncio.Task[Any]], None]:
        """Done-callback factory: release the subscription's in-flight slot."""

        def _release(_task: asyncio.Task[Any]) -> None:
            self._chart_poll_inflight.discard(subscription_id)

        return _release

    async def _policy_poll_loop(self) -> None:
        """W6: evaluate the policy envelope's trailing/breakeven rules
        against the open positions every 2 s.

        The loop is the ONLY caller of the executor; every move is
        authorized at move time (fresh envelope + healthy WS), runs on
        the serialized MT5 worker via threadpool, and is recorded with
        rule_id/decision_id/envelope version. No envelope, no moves.
        """
        while True:
            await asyncio.sleep(2.0)
            if self._policy is None or self._ws is None:
                continue
            if not self._policy.executor.ws_connected():
                continue  # fail closed: no WS, no autonomous moves
            from ..engine.trading import fetch_positions

            try:
                # P1-3: the policy poll's position read runs in the
                # BACKGROUND lane (the move itself runs in the
                # COMMAND lane — see PolicyMoveExecutor._attempt_move).
                with mt5_priority_scope(MT5_PRIORITY_BACKGROUND):
                    positions = await run_in_threadpool(fetch_positions, self.ctx)
            except Exception as exc:  # noqa: BLE001 — a poll failure must not kill the session
                logger.warning("[POLICY] position read for policy evaluation failed: {}", type(exc).__name__)
                continue
            try:
                await self._policy.poll_once(positions)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[POLICY] policy evaluation failed: {}", type(exc).__name__)

    def _warn_chart_tick(self, kind: str, message: str, *args: Any) -> None:
        """WARN a subscription-poll tick problem, throttled per kind.

        First occurrence warns immediately; repeats within
        ``CHART_TICK_WARN_INTERVAL_S`` are counted and reported with
        the next warning. The drop/empty/error itself is never
        silent — only its log repetition is bounded.
        """
        now = time.monotonic()
        last = self._chart_tick_warn_at.get(kind, 0.0)
        if last and now - last < CHART_TICK_WARN_INTERVAL_S:
            self._chart_tick_warn_suppressed[kind] = self._chart_tick_warn_suppressed.get(kind, 0) + 1
            return
        suppressed = self._chart_tick_warn_suppressed.pop(kind, 0)
        self._chart_tick_warn_at[kind] = now
        if suppressed:
            logger.warning(
                message + " ({} more suppressed in the last {:.0f}s)", *args, suppressed, CHART_TICK_WARN_INTERVAL_S
            )
        else:
            logger.warning(message, *args)

    async def _poll_subscription(self, sub: Any) -> None:
        if self._chart is None:
            return
        # Keep burst headroom inside the 60/min chart budget so on-demand
        # chart.request warmups aren't choked by background subscription polls.
        limiter = self._chart.rate_limiter
        if limiter.used >= max(1, limiter.limit - 10):
            self._warn_chart_tick(
                "budget_headroom",
                "[CHANNEL] subscription poll skipped for {} (id {}) — chart budget headroom "
                "reserved for chart.request ({} / {} frames used); no chart.data/chart.tick this cycle",
                sub.symbol,
                str(sub.subscription_id)[:8],
                limiter.used,
                limiter.limit,
            )
            return
        # MT5 sees the exact broker name resolved at subscribe time;
        # frames keep echoing the requested (canonical) symbol.
        broker_symbol = getattr(sub, "broker_symbol", "") or sub.symbol
        try:
            candles = await run_in_threadpool(
                self._chart._fetch_with_prerequisite,
                broker_symbol,
                sub.timeframe,
                100,
                None,
                None,
            )
        except ChartError as exc:
            frame = build_chart_error_frame(
                request_id=None,
                subscription_id=sub.subscription_id,
                symbol=sub.symbol,
                timeframe=sub.timeframe,
                code=exc.code,
                message=exc.message,
                broker_symbol=broker_symbol,
            )
            self._enqueue_chart(frame)
            return
        delta = self._chart.build_delta(sub, candles)
        if delta:
            # No would_allow() pre-check here: _enqueue_chart is the single
            # choke point (§17.1.3) — it applies the sustained budget, the
            # connect burst, coalescing, and the rate-limited drop log.
            # The old pre-check sent a rate_limited error frame instead of
            # the data, and that error frame was then dropped by the same
            # exhausted budget in _enqueue_chart anyway, so the server saw
            # nothing either way; the data frame now gets its chance at
            # the burst allowance instead of being pre-empted.
            data = build_chart_data_frame(
                request_id=None,
                subscription_id=sub.subscription_id,
                symbol=sub.symbol,
                timeframe=sub.timeframe,
                candles=delta,
                broker_time=delta[-1]["time"],
                broker_symbol=broker_symbol,
            )
            self._enqueue_chart(data)
        # Ticks are fetched even when the candle delta is empty: the
        # tick frame carries spread/freshness, which the server
        # needs every cycle regardless of candle movement. The old
        # early return on an empty delta silently dropped the tick
        # frame for that cycle.
        if sub.include_ticks and self._chart.fetch_ticks is not None:
            try:
                ticks = await run_in_threadpool(self._chart.fetch_ticks, broker_symbol, 100, None, None)
            except ChartError as exc:
                self._warn_chart_tick(
                    "tick_fetch_error",
                    "[CHANNEL] tick fetch failed for {} (broker {}, id {}): {} — {} — no chart.tick frame this cycle",
                    sub.symbol,
                    broker_symbol,
                    str(sub.subscription_id)[:8],
                    exc.code,
                    exc.message,
                )
                return
            if not ticks:
                self._warn_chart_tick(
                    "tick_empty",
                    "[CHANNEL] tick fetch empty for {} (broker {}, id {}) "
                    "— no chart.tick frame this cycle; server spread check will see no fresh tick",
                    sub.symbol,
                    broker_symbol,
                    str(sub.subscription_id)[:8],
                )
                return
            self._enqueue_chart(
                build_chart_tick_frame(
                    subscription_id=sub.subscription_id,
                    request_id=None,
                    symbol=sub.symbol,
                    ticks=ticks,
                    broker_time=ticks[-1]["time_ms"],
                    broker_symbol=broker_symbol,
                )
            )

    # ------------------------------------------------------------------
    def _enqueue_result(self, result: dict[str, Any]) -> None:
        self._put_result_outbound(result)

    def _put_result_outbound(self, result: dict[str, Any]) -> None:
        """Queue a result on the wire, tracking queued correlation
        ids for the wave-40 ack bookkeeping. A frame dropped to make
        room loses its queued mark — it stays in the pending queue
        and the ack-timeout sweep re-queues it."""
        dropped = self._outbound.put_result(result)
        if dropped is not None and dropped.get("correlation_id"):
            self._result_queued.discard(str(dropped["correlation_id"]))
        if result.get("correlation_id"):
            self._result_queued.add(str(result["correlation_id"]))

    def _handle_result_ack(self, command_id: str) -> None:
        """Platform ack for an ingested ``action.result`` (wave 40):
        the ONLY event that removes the result from the durable
        pending queue. A duplicate ack (the Platform acks duplicate
        deliveries too) removes nothing and is harmless."""
        removed = self._pending_results.remove(lambda r, command_id=command_id: r.get("correlation_id") == command_id)
        self._result_sent_at.pop(command_id, None)
        if self._outbound.remove_result(command_id):
            self._result_queued.discard(command_id)
        if removed:
            logger.debug("[CHANNEL] action.result acked by Platform: command_id={}", command_id)
        self._refresh_queue_state()

    def _resend_unacked_results(self, now: float | None = None) -> int:
        """Re-queue pending results that still owe the Platform a
        delivery (wave 40): sent longer than ``result_ack_timeout_s``
        ago with no ack, or never sent this session and not already
        queued on the wire (dropped from a full outbound queue).
        Returns how many were re-queued. Duplicate deliveries are
        safe — the Platform dedupes and acks duplicates."""
        now = time.monotonic() if now is None else now
        resent = 0
        pending_ids: set[str] = set()
        for result in self._pending_results.snapshot():
            correlation = result.get("correlation_id")
            if not correlation:
                continue
            correlation = str(correlation)
            pending_ids.add(correlation)
            if correlation in self._result_queued:
                continue
            sent_at = self._result_sent_at.get(correlation)
            if sent_at is not None and now - sent_at < self.result_ack_timeout_s:
                continue
            if sent_at is not None:
                logger.warning(
                    "[CHANNEL] no Platform ack for action.result command_id={} after {:.0f}s — re-sending",
                    correlation,
                    now - sent_at,
                )
            self._put_result_outbound(result)
            resent += 1
        # Prune stamps for results no longer pending (acked/evicted).
        for correlation in list(self._result_sent_at):
            if correlation not in pending_ids:
                del self._result_sent_at[correlation]
        return resent

    def _enqueue_chart(self, frame: dict[str, Any]) -> None:
        """Enqueue a chart frame under the §17.1.3 budget, adaptive.

        Order of preference — coalesce, sustained budget, burst,
        drop (never silently):

        1. Coalesce: a newer pending delta for the same subscription
           replaces the older one in the queue (no budget consumed,
           no frame lost — the server only ever needed the newest
           delta). Error frames and one-shot ``chart.request`` answers
           (no ``subscription_id``) never coalesce.
        2. Sustained budget: the 60/min sliding window in
           ``ChartRateLimiter.allow()`` — the single choke point that
           records a frame; pre-checks elsewhere must use the
           non-consuming ``would_allow()`` or nothing at all.
        3. Burst: inside the warm-up window after (re)connect, up to
           ``CHART_BURST_FRAMES`` extra frames go out on top of the
           sustained budget (the 20+ subscription warm-up).
        4. Drop, logged at warning with the frame identity — but
           rate-limited (one warning per
           ``CHART_DROP_LOG_INTERVAL_S``) so a sustained overload
           cannot flood bridge.log; every drop is still counted in
           ``server_channel_state.chart_frames_dropped``.
        """
        key = _chart_coalesce_key(frame)
        if key is not None and self._outbound.replace_chart(frame, key):
            self._chart_coalesced += 1
            self._refresh_queue_state()
            return
        if self._chart is None or self._chart.rate_limiter.allow():
            self._outbound.put_chart(frame, coalesce_key=key)
            return
        now = time.monotonic()
        if self._chart_burst_remaining > 0 and now <= self._chart_burst_deadline:
            self._chart_burst_remaining -= 1
            self._outbound.put_chart(frame, coalesce_key=key)
            logger.debug(
                "[CHANNEL] chart frame budget exceeded — using connect burst allowance ({} left, §17.1.3)",
                self._chart_burst_remaining,
            )
            return
        self._record_chart_drop(frame, now)

    def _record_chart_drop(self, frame: dict[str, Any], now: float | None = None) -> None:
        """Count a budget-exhausted chart drop; warn, rate-limited."""
        self._chart_dropped += 1
        self._chart_dropped_since_log += 1
        self._refresh_queue_state()
        now = time.monotonic() if now is None else now
        if now - self._chart_last_drop_log_at < CHART_DROP_LOG_INTERVAL_S:
            return
        self._chart_last_drop_log_at = now
        dropped = self._chart_dropped_since_log
        self._chart_dropped_since_log = 0
        logger.warning(
            "[CHANNEL] chart frame budget exceeded — dropping frame (§17.1.3) "
            "(type={}, symbol={}, subscription_id={}, request_id={}; "
            "{} dropped in the last {:.0f}s, {} total; coalesced {} so far)",
            frame.get("type"),
            frame.get("symbol"),
            frame.get("subscription_id"),
            frame.get("request_id"),
            dropped,
            CHART_DROP_LOG_INTERVAL_S,
            self._chart_dropped,
            self._chart_coalesced,
        )

    async def _handle_server_message(self, raw: Any) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            logger.warning("[CHANNEL] non-JSON message from server: {}", str(raw)[:200])
            return
        if not isinstance(msg, dict):
            logger.warning("[CHANNEL] non-object message from server — ignored")
            return
        mtype = msg.get("type")
        if mtype == "command":
            asyncio.create_task(self._handle_command(msg))
        elif mtype == "sync_request":
            logger.info("[CHANNEL] sync_request — re-sending account, positions, history (§5.2)")
            if self._sync is not None:
                asyncio.create_task(self._sync.handle_sync_request())
        elif mtype == "ack":
            if msg.get("command_id"):
                # Wave 40: the Platform ingested this command's
                # action.result — the result may finally leave the
                # durable pending queue.
                self._handle_result_ack(str(msg["command_id"]))
            else:
                # Batch ack: informational only (§5.2); the REST 200
                # ack is authoritative.
                logger.debug("[CHANNEL] server ack for batch {}", msg.get("batch_id"))
        elif mtype == "heartbeat":
            self._last_heartbeat_reply_at = time.monotonic()
            # Fix 8: measure the round-trip when (and only when) the
            # server echoes our timing back; a bare reply yields None
            # and last_rtt_ms stays unset (see _heartbeat_rtt_from_reply).
            rtt_ms = self._heartbeat_rtt_from_reply(msg)
            if rtt_ms is not None:
                self._last_rtt_ms = rtt_ms
            self._note_heartbeat_received("ws", rtt_ms=rtt_ms)
        elif mtype == "chart.request":
            # Latency hot spot 1 (PERFORMANCE-v14-baseline): the
            # receive loop used to AWAIT the chart fetch inline, so a
            # 300 ms MT5 fetch delayed the NEXT incoming command by
            # ~330 ms (ws_in p50 331/367 ms) before the command's own
            # execution even started. Chart requests run on a task
            # now, like commands — the loop keeps receiving. Frames
            # carry request_id, so concurrent fetches cannot confuse
            # the server; the 30 s timeout + the session-teardown
            # cancel in _session() bound every task.
            task = asyncio.create_task(self._handle_chart_request(msg), name="nse-channel-chart-req")
            self._chart_request_tasks.add(task)
            task.add_done_callback(self._chart_request_tasks.discard)
        elif mtype == "chart.subscribe":
            if self._chart is not None:
                # Resolution may block on a cold inventory snapshot
                # (symbols_get) — run it in the threadpool so the
                # event loop (heartbeat/send) never stalls. Awaited
                # inline to preserve subscribe/unsubscribe ordering.
                error_frame = await run_in_threadpool(self._chart.handle_subscribe, msg)
                if error_frame is not None:
                    self._enqueue_chart(error_frame)
        elif mtype == "chart.unsubscribe":
            if self._chart is not None:
                self._chart.handle_unsubscribe(msg)
        elif mtype == POLICY_FRAME_TYPE:
            # W6 (PROPOSED frame type): a fresh policy envelope. The
            # gate validates and stores it; the trailing executor picks
            # it up on the next poll cycle. An invalid/expired envelope
            # is rejected — fail closed.
            if self._policy is not None:
                self._policy.handle_envelope_frame(msg)
            else:
                logger.warning("[CHANNEL] policy.envelope received but policy service is not wired — envelope dropped")
        else:
            # Unknown frames are ignored, never fatal (§5.2) — but
            # never silently: an unhandled server frame type is a
            # contract drift the Platform DB must show.
            logger.warning("[CHANNEL] ignored unknown server message type={}", mtype)

    async def _handle_chart_request(self, msg: dict[str, Any]) -> None:
        """Answer one ``chart.request`` (§17.1.1) on a background task.

        Runs off the receive loop (latency hot spot 1) — so it must
        never raise: an unhandled exception in a fire-and-forget task
        would leave the server with no answer at all. Every failure
        path answers with a chart error frame instead.
        """
        if self._chart is None:
            return
        try:
            frames = await asyncio.wait_for(
                run_in_threadpool(self._chart.handle_request, msg),
                timeout=CHART_REQUEST_TIMEOUT_S,
            )
        except TimeoutError:
            logger.warning(
                "[CHANNEL] chart.request {} timed out after {}s (§17.1.3)",
                msg.get("request_id"),
                CHART_REQUEST_TIMEOUT_S,
            )
            frames = [
                build_chart_error_frame(
                    request_id=msg.get("request_id"),
                    subscription_id=None,
                    symbol=str(msg.get("symbol") or ""),
                    timeframe=str(msg.get("timeframe") or ""),
                    code="chart_timeout",
                    message="MT5 chart call exceeded the 30 s timeout",
                )
            ]
        except Exception as exc:  # noqa: BLE001 — a chart failure must answer, never kill the task silently
            logger.warning("[CHANNEL] chart.request {} failed: {}", msg.get("request_id"), type(exc).__name__)
            frames = [
                build_chart_error_frame(
                    request_id=msg.get("request_id"),
                    subscription_id=None,
                    symbol=str(msg.get("symbol") or ""),
                    timeframe=str(msg.get("timeframe") or ""),
                    code="chart_error",
                    message="chart request failed",
                )
            ]
        for frame in frames:
            self._enqueue_chart(frame)

    async def _handle_command(self, msg: dict[str, Any]) -> None:
        if self._executor is None:
            logger.error(
                "[CHANNEL] command {} received but executor is not wired — command dropped, no result will be sent",
                msg.get("command_id"),
            )
            return
        command_id = str(msg.get("command_id") or "")
        started = datetime.now(UTC)
        try:
            _, result = await run_in_threadpool(self._executor.execute, msg)
        except Exception as exc:  # noqa: BLE001 — a command must never kill the channel
            # Crash OUTSIDE the executor's own handlers: without a
            # fallback the server would hold the command until TTL
            # expiry with no action.result at all. Emit a
            # rejection-shaped result (§6.5) so the outcome is
            # terminal and auditable instead of silent.
            logger.exception("[CHANNEL] command handler crashed: {}", type(exc).__name__)
            if not command_id:
                return
            from ..server.commands import SOURCE_TOOL, build_action_result

            raw_operation = msg.get("operation")
            operation: dict[str, Any] = raw_operation if isinstance(raw_operation, dict) else {}
            op_type = str(operation.get("type") or "unknown")
            result = build_action_result(
                device_id=self._device_id(),
                command_id=command_id,
                account_id=str(msg.get("account_id") or ""),
                status="rejected",
                source_tool=SOURCE_TOOL.get(op_type, op_type),
                started_at=started,
                completed_at=datetime.now(UTC),
                error={"code": "HANDLER_CRASHED", "message": f"command handler crashed: {type(exc).__name__}"},
                user_id=self._rest.user_id if self._rest is not None else None,
            )
            # Wave 40: the crash result bypassed the executor's
            # persist — put it in the durable pending queue too, so
            # it survives until the Platform acks it like every
            # other result (a send failure used to lose it at the
            # next session's outbound clear).
            self._pending_results.put(result, item_id=command_id)
        self._enqueue_result(result)

    # ------------------------------------------------------------------
    def build_manifest_payload(self) -> dict[str, Any]:
        """Current §4.1 manifest payload (sent over REST by the caller)."""
        return build_manifest(self._device_id(), driver=self.ctx.driver)
