"""Structured telemetry pipeline (ARCHITECTURE-CONTRACT §8, PLAN addendum §2).

A telemetry event is one structured JSON object with exactly these
fields (no more, no less — the future Platform endpoint will be
specified against this shape)::

    timestamp, severity, event_type, device_id, correlation_id,
    command_id, component, error_code, sanitized_details

Level rules (binding):

- ERROR — report immediately when possible (queued AND an immediate
  delivery attempt is made when a sink is attached).
- WARN — important operational problems; queued for delivery.
- INFO — only meaningful lifecycle events (connect, enrolment,
  command terminal state, ...). INFO events are logged locally and
  are NOT queued for delivery, EXCEPT command/policy audit events
  (``command.*`` / ``policy.*``): every server command's terminal
  outcome must reach the Platform DB (owner order 2026-12-31 — a
  risk-free command that silently did not apply left no log).
- DEBUG — local diagnostic mode only, disabled by default
  (``BridgeSettings.diagnostic_mode``, env
  ``NSE_BRIDGE_DIAGNOSTIC_MODE``). Dropped silently when off.

Secrets: every event's details pass through the Phase 1 redaction
(:func:`nse_bridge.logging_setup.sanitize_payload` /
:func:`nse_bridge.logging_setup.redact_text`) BEFORE the event is
built, queued, or delivered. A secret value can never appear in an
emitted event (proven by ``tests/unit/test_telemetry.py``).

DELIVERY (P5a, GAP F / D1 — CLOSED): the Platform now defines the
diagnostics upload endpoint — ``POST /api/v1/connector/diagnostics``
(Platform ``connector::diagnostics``, migration 0095) — and the real
adapter is :class:`HttpDiagnosticsSink`: same auth headers as every
other device call (``Authorization: Bearer <api_key>`` +
``X-NSE-Device-Id``), batch envelope ``{"events": [event, ...]}``
with exactly the nine fields below, durable §2.5 budget
``diagnostics`` 30/min per device. The queue's durable backing is
:mod:`nse_bridge.reliability.diagnostic_store` (bounded JSONL, same
pattern as the result store): queued events survive a Bridge restart
and keep draining by TTL. :class:`NullDiagnosticsSink` remains the
default when no sink is attached — inert by design — but the app
attaches the HTTP sink at startup (``api/app.py`` lifespan), so
delivery is live: ERROR drains immediately on emit, WARN/ERROR drain
on the 60 s periodic drain, and the queue's retry/backoff/dedup/TTL
semantics still govern every attempt.

The adapter for that endpoint is :class:`DiagnosticsSink`:
a protocol with a single method, ``send(event) -> bool``.
"""

from __future__ import annotations

import json
import platform
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from loguru import logger

from .. import BRIDGE_VERSION
from ..logging_setup import sanitize_payload

__all__ = [
    "DEBUG",
    "ERROR",
    "INFO",
    "WARN",
    "DiagnosticQueue",
    "DiagnosticsSink",
    "HttpDiagnosticsSink",
    "NullDiagnosticsSink",
    "TelemetryEmitter",
    "TelemetryEvent",
]

#: Platform diagnostics upload endpoint (P5a, CONTRACT §4.2):
#: ``POST <server_base_url>/api/v1/connector/diagnostics``.
PATH_DIAGNOSTICS = "/api/v1/connector/diagnostics"

#: Tight per-request budget for one diagnostics upload (same shape as
#: the ``releases/latest`` read in ``server/rest.py``): a half-dead
#: server must not stall the emit/drain path for the full 30 s client
#: default. Drains run on the calling thread, so this also bounds how
#: long an ERROR emit can block the event loop.
DIAGNOSTICS_TIMEOUT_S = 10.0
DIAGNOSTICS_CONNECT_TIMEOUT_S = 5.0

ERROR = "ERROR"
WARN = "WARN"
INFO = "INFO"
DEBUG = "DEBUG"

#: Queue defaults (ARCHITECTURE-CONTRACT §8: bounded, retry,
#: backoff, dedup, limits, expiration, safe cleanup after delivery).
TELEMETRY_QUEUE_MAX_ITEMS = 128
TELEMETRY_QUEUE_TTL_S = 3600.0  # an undelivered event ages out after 1 h
TELEMETRY_MAX_ATTEMPTS = 5
TELEMETRY_BACKOFF_BASE_S = 1.0
TELEMETRY_BACKOFF_CAP_S = 60.0


@dataclass(frozen=True)
class TelemetryEvent:
    """One structured JSON telemetry event — exactly the nine
    contract fields (ARCHITECTURE-CONTRACT §8)."""

    timestamp: str
    severity: str  # ERROR | WARN | INFO | DEBUG
    event_type: str
    device_id: str | None
    correlation_id: str | None
    command_id: str | None
    component: str
    error_code: str | None
    sanitized_details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "severity": self.severity,
            "event_type": self.event_type,
            "device_id": self.device_id,
            "correlation_id": self.correlation_id,
            "command_id": self.command_id,
            "component": self.component,
            "error_code": self.error_code,
            "sanitized_details": self.sanitized_details,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, default=str)


class DiagnosticsSink(Protocol):
    """Adapter interface for the diagnostics/events upload endpoint
    (CONTRACT §4.2, P5a — see the module docstring).

    A single method, on purpose: the endpoint's transport is the
    Platform's to define, and the adapter must not assume it. ``send``
    returns True only when the event was accepted by the sink; False
    means "keep it queued" (retry/backoff/expiry apply). The adapter
    MUST NOT invent a production URL or payload shape — the live one
    is :class:`HttpDiagnosticsSink`, built from the contract.
    """

    def send(self, event: TelemetryEvent) -> bool: ...


class NullDiagnosticsSink:
    """INERT sink — the default when no sink is attached.

    ``send`` always returns False and transmits nothing. It is what
    an emitter has before the app attaches the real sink at startup;
    events queued against it age out by TTL (see
    :class:`DiagnosticQueue`); nothing is lost silently — expiry is
    counted and exposed in the diagnostics summary.
    """

    def send(self, event: TelemetryEvent) -> bool:
        return False


def _resolve(value: str | Callable[[], str]) -> str:
    """Resolve a sink credential: a plain value, or a zero-arg callable
    read at send time (the app passes callables bound to the
    ``RestClient`` because enrolment can reassign ``api_key`` after
    startup — a snapshot taken at construction would go stale)."""
    return value() if callable(value) else value


class HttpDiagnosticsSink:
    """HTTP diagnostics sink (P5a, GAP F / D1): POSTs each event to the
    Platform diagnostics endpoint.

    One event per request — ``{"events": [event]}`` — because the sink
    protocol is ``send(event) -> bool`` and the queue drains one entry
    at a time; the endpoint accepts up to 100 events per request, so
    a batching sink stays possible without changing the wire shape.
    Auth is the same pair every other device call uses
    (``Authorization: Bearer <api_key>`` + ``X-NSE-Device-Id``).
    A fresh :class:`httpx.Client` is built per send (the ``cli.py``
    precedent): drains run from both the event-loop thread (ERROR
    immediate drain) and the periodic-drain thread, and a per-send
    client keeps no shared transport state across threads. The
    explicit ``proxy`` is the Bridge's configured network proxy only
    (``trust_env=False`` — never an ambient env proxy, same as
    ``RestClient``).

    Return contract (the queue's retry/backoff/dedup semantics ride
    on it — see :meth:`DiagnosticQueue.drain`):

    - True: HTTP 2xx AND the server acked ``{"accepted": 1}``.
    - False: anything else — transport error, timeout, 4xx, 5xx, or
      a 2xx that did not ack the event. 401/403 (bad/revoked key) and
      429 (server budget) are NOT retried here: the queue backs off
      and drops the entry after its attempts, exactly like any other
      failed send; re-enrolment stays the REST client's job (§3.2).
      An empty API key (never enrolled) returns False without ever
      sending a request.
    """

    def __init__(
        self,
        *,
        base_url: str | Callable[[], str],
        api_key: str | Callable[[], str],
        device_id: str | Callable[[], str],
        proxy: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._api_key = api_key
        self._device_id = device_id
        self._proxy = proxy
        # Test seam only (httpx.MockTransport): production passes None
        # and gets a real transport.
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=_resolve(self._base_url).rstrip("/"),
            transport=self._transport,
            headers={
                "Authorization": f"Bearer {_resolve(self._api_key)}",
                "X-NSE-Device-Id": _resolve(self._device_id),
            },
            timeout=httpx.Timeout(DIAGNOSTICS_TIMEOUT_S, connect=DIAGNOSTICS_CONNECT_TIMEOUT_S),
            proxy=self._proxy or None,
            trust_env=False,
        )

    def send(self, event: TelemetryEvent) -> bool:
        if not _resolve(self._api_key):
            logger.debug("[TELEMETRY] diagnostics sink has no API key — event kept queued")
            return False
        try:
            with self._client() as client:
                response = client.post(PATH_DIAGNOSTICS, json={"events": [event.to_dict()]})
        except httpx.TransportError as exc:
            logger.warning(
                "[TELEMETRY] diagnostics upload transport error: {}",
                type(exc).__name__,
            )
            return False
        if not 200 <= response.status_code < 300:
            if response.status_code in (401, 403):
                logger.warning(
                    "[TELEMETRY] diagnostics upload refused ({}): key invalid or revoked — event kept queued",
                    response.status_code,
                )
            elif response.status_code == 429:
                logger.warning("[TELEMETRY] diagnostics upload rate-limited (429) — event kept queued")
            else:
                logger.warning(
                    "[TELEMETRY] diagnostics upload failed (HTTP {}) — event kept queued",
                    response.status_code,
                )
            return False
        try:
            accepted = response.json().get("accepted")
        except ValueError:
            logger.warning("[TELEMETRY] diagnostics upload returned a non-JSON 2xx — event kept queued")
            return False
        if accepted != 1:
            logger.warning(
                "[TELEMETRY] diagnostics upload acked accepted={} for one event — event kept queued",
                accepted,
            )
            return False
        return True


@dataclass
class _QueuedEvent:
    event: TelemetryEvent
    dedup_key: str
    attempts: int = 0
    next_attempt_at: float = 0.0


class DiagnosticQueue:
    """Bounded local diagnostic queue: retry, backoff, dedup, limits,
    expiration, safe cleanup after delivery.

    - Bound: ``max_items``; when full the OLDEST entry is evicted
      WITH a warning log (never silently discarded).
    - Dedup: events sharing a dedup key (event_type + error_code +
      correlation/command id) collapse into one queued entry — a
      flapping fault does not fill the queue with copies.
    - Expiry: entries older than ``ttl_s`` are purged (counted).
    - Retry: failed sends back off (base doubling, capped) up to
      ``max_attempts``; then the entry is dropped (counted).
    - Delivery: :meth:`drain` attempts due entries against a sink and
      removes only entries the sink accepted.
    """

    def __init__(
        self,
        *,
        max_items: int = TELEMETRY_QUEUE_MAX_ITEMS,
        ttl_s: float = TELEMETRY_QUEUE_TTL_S,
        max_attempts: int = TELEMETRY_MAX_ATTEMPTS,
        backoff_base_s: float = TELEMETRY_BACKOFF_BASE_S,
        backoff_cap_s: float = TELEMETRY_BACKOFF_CAP_S,
        clock: Any | None = None,
    ) -> None:
        if max_items < 1:
            raise ValueError("max_items must be >= 1")
        self.max_items = max_items
        self.ttl_s = ttl_s
        self.max_attempts = max_attempts
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self._clock = clock or time.monotonic
        self._items: deque[_QueuedEvent] = deque()
        # Entries claimed by a drain whose send is in flight: out of
        # _items (so no second drain sends them) but still queued
        # for bound/dedup/durable-record purposes until finalized.
        self._inflight: list[_QueuedEvent] = []
        self._keys: set[str] = set()
        self._lock = threading.Lock()
        self.evicted = 0
        self.expired = 0
        self.deduped = 0
        self.delivered = 0
        self.failed = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._items) + len(self._inflight)

    @staticmethod
    def dedup_key(event: TelemetryEvent) -> str:
        return "|".join(
            [
                event.event_type,
                event.error_code or "",
                event.correlation_id or event.command_id or "",
            ]
        )

    def _purge_expired_locked(self) -> list[_QueuedEvent]:
        # Never log while holding the queue lock: a log call can
        # re-enter telemetry via log capture -> queue.put(), which
        # needs this lock. Callers log returned entries after
        # releasing it.
        expired: list[_QueuedEvent] = []
        kept: deque[_QueuedEvent] = deque()
        for entry in self._items:
            # Age is wall-clock time since the event was emitted;
            # the retry clock (monotonic) is a different domain.
            try:
                age = time.time() - datetime.fromisoformat(entry.event.timestamp).timestamp()
            except ValueError:
                age = 0.0
            if age > self.ttl_s:
                self._keys.discard(entry.dedup_key)
                self.expired += 1
                expired.append(entry)
            else:
                kept.append(entry)
        self._items = kept
        return expired

    @staticmethod
    def _log_expired(expired: list[_QueuedEvent]) -> None:
        for entry in expired:
            logger.warning(
                "[TELEMETRY] diagnostic event expired undelivered: event_type={} error_code={}",
                entry.event.event_type,
                entry.event.error_code,
            )

    def put(self, event: TelemetryEvent) -> bool:
        """Queue ``event`` for delivery. Returns False when the event
        was deduplicated against an entry already queued."""
        now = self._clock()
        key = self.dedup_key(event)
        expired: list[_QueuedEvent] = []
        evicted: _QueuedEvent | None = None
        deduped = False
        with self._lock:
            expired = self._purge_expired_locked()
            if key in self._keys:
                self.deduped += 1
                deduped = True
            elif len(self._items) + len(self._inflight) >= self.max_items and not self._items:
                # Full of in-flight sends only: nothing evictable, so
                # the bound wins and this event is dropped (counted).
                self.evicted += 1
                deduped = True
            else:
                if len(self._items) + len(self._inflight) >= self.max_items:
                    evicted = self._items.popleft()
                    self._keys.discard(evicted.dedup_key)
                    self.evicted += 1
                self._items.append(_QueuedEvent(event=event, dedup_key=key, next_attempt_at=now))
                self._keys.add(key)
        # Log only after releasing the lock (see _purge_expired_locked).
        self._log_expired(expired)
        if deduped:
            logger.debug(
                "[TELEMETRY] deduped diagnostic event: event_type={} error_code={}",
                event.event_type,
                event.error_code,
            )
            return False
        if evicted is not None:
            logger.warning(
                "[TELEMETRY] diagnostic queue full (max {}): evicted oldest "
                "event_type={} error_code={} — it was never delivered",
                self.max_items,
                evicted.event.event_type,
                evicted.event.error_code,
            )
        return True

    def drain(self, sink: DiagnosticsSink) -> int:
        """Attempt delivery of every due entry via ``sink``.

        Returns how many events were accepted. Failed sends back off
        and stay queued until ``max_attempts``; expired entries are
        purged (counted). A sink that returns False for everything
        (e.g. :class:`NullDiagnosticsSink`, the no-sink default)
        delivers nothing and the queue drains by TTL — by design.

        The queue lock is NEVER held while ``sink.send`` runs
        (2027-01-01 hang): a drain could hold it across up to
        ``max_items`` synchronous HTTP uploads (10 s timeout each
        on a half-dead network), and every thread that logged a
        WARNING meanwhile blocked in log capture -> ``queue.put``
        waiting for this lock — heartbeat, health endpoint and
        channel all froze together. Due entries are claimed under
        the lock, sent outside it, then finalized under it; their
        dedup keys stay registered while claimed so a concurrent
        duplicate still collapses.
        """
        now = self._clock()
        with self._lock:
            expired = self._purge_expired_locked()
            claimed: list[_QueuedEvent] = []
            remaining: deque[_QueuedEvent] = deque()
            for entry in self._items:
                if entry.next_attempt_at > now:
                    remaining.append(entry)
                else:
                    claimed.append(entry)
            self._items = remaining
            self._inflight.extend(claimed)
        self._log_expired(expired)
        delivered = 0
        for entry in claimed:
            try:
                accepted = sink.send(entry.event)
            except Exception as exc:  # noqa: BLE001 — a sink failure never kills the drain
                logger.warning("[TELEMETRY] diagnostics sink failed: {}", type(exc).__name__)
                accepted = False
            with self._lock:
                self._inflight.remove(entry)
                if accepted:
                    self._keys.discard(entry.dedup_key)
                    self.delivered += 1
                    delivered += 1
                    continue
                entry.attempts += 1
                if entry.attempts >= self.max_attempts:
                    self._keys.discard(entry.dedup_key)
                    self.failed += 1
                    abandoned = entry
                else:
                    abandoned = None
                if abandoned is None:
                    backoff = min(self.backoff_base_s * (2 ** (entry.attempts - 1)), self.backoff_cap_s)
                    entry.next_attempt_at = self._clock() + backoff
                    self._items.append(entry)
            if abandoned is not None:
                # Logged after the lock is released (see above).
                logger.warning(
                    "[TELEMETRY] diagnostic event abandoned after {} attempts: event_type={} error_code={}",
                    abandoned.attempts,
                    abandoned.event.event_type,
                    abandoned.event.error_code,
                )
        return delivered

    def snapshot(self) -> list[TelemetryEvent]:
        with self._lock:
            return [entry.event for entry in (*self._items, *self._inflight)]

    def records(self) -> list[dict[str, Any]]:
        """Queue contents as persistable records (event + dedup key +
        attempt count), for the durable backing
        (:mod:`nse_bridge.reliability.diagnostic_store`). The
        ``next_attempt_at`` retry deadline is monotonic-clock based and
        is deliberately NOT persisted — a reloaded entry is due
        immediately and retries from its preserved attempt count."""
        with self._lock:
            return [
                {
                    "dedup_key": entry.dedup_key,
                    "attempts": entry.attempts,
                    "event": entry.event.to_dict(),
                }
                for entry in (*self._items, *self._inflight)
            ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queued": len(self._items) + len(self._inflight),
                "max_items": self.max_items,
                "ttl_s": self.ttl_s,
                "delivered": self.delivered,
                "evicted": self.evicted,
                "expired": self.expired,
                "deduped": self.deduped,
                "failed": self.failed,
            }


class TelemetryEmitter:
    """Builds, redacts, logs, and queues structured telemetry events.

    Only WARN/ERROR events are queued for the Platform DB (owner
    order 2026-12-31: no INFO/DEBUG in the database); INFO/DEBUG
    events are local-only. WARN/ERROR events go
    into the bounded :class:`DiagnosticQueue`; ERROR additionally
    triggers an immediate delivery attempt when a sink is attached.
    DEBUG events exist only when ``diagnostic_mode`` is on.
    """

    def __init__(
        self,
        device_id: str | None,
        *,
        diagnostic_mode: bool = False,
        queue: DiagnosticQueue | None = None,
        sink: DiagnosticsSink | None = None,
    ) -> None:
        self.device_id = device_id
        self.diagnostic_mode = diagnostic_mode
        self.queue = queue if queue is not None else DiagnosticQueue()
        # None = no sink attached yet (inert by default — see
        # NullDiagnosticsSink). Delivery only happens via an
        # explicitly attached sink; nothing is ever sent to a guessed
        # URL.
        self.sink = sink
        self.emitted = 0
        self.info_local_only = 0
        self.debug_dropped = 0
        # Single-flight guard for the ERROR immediate drain, which
        # runs on a daemon thread (see emit): an ERROR is often
        # logged from the event-loop thread, and a synchronous HTTP
        # upload there stalls heartbeat/health for the full sink
        # timeout on a half-dead network.
        self._drain_lock = threading.Lock()

    # ------------------------------------------------------------------
    def emit(
        self,
        severity: str,
        event_type: str,
        *,
        component: str,
        error_code: str | None = None,
        correlation_id: str | None = None,
        command_id: str | None = None,
        details: dict[str, Any] | None = None,
        device_id: str | None = None,
    ) -> TelemetryEvent | None:
        """Build + redact + route one event.

        Returns the event, or None when a DEBUG event was dropped
        because diagnostic mode is off. ``details`` is sanitized
        (Phase 1 redaction) before it is stored anywhere.
        """
        if severity == DEBUG and not self.diagnostic_mode:
            self.debug_dropped += 1
            return None
        # Central enrichment: every event — explicit or log-captured
        # (reliability/log_capture.py) — carries the Bridge version
        # and platform in its details so the server can aggregate
        # defects by release/OS without a contract change (the nine
        # fields are unchanged). Caller-supplied values win.
        enriched = dict(details or {})
        enriched.setdefault("bridge_version", BRIDGE_VERSION)
        enriched.setdefault("platform", f"{sys.platform}/{platform.machine() or 'unknown'}")
        event = TelemetryEvent(
            timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            severity=severity,
            event_type=event_type,
            device_id=device_id if device_id is not None else self.device_id,
            correlation_id=correlation_id,
            command_id=command_id,
            component=component,
            error_code=error_code,
            sanitized_details=sanitize_payload(enriched),
        )
        self.emitted += 1
        # Local structured log always (redaction filter applies again
        # on the sink side; double-redaction is harmless).
        log_message = f"[TELEMETRY] {event_type} severity={severity} component={component} error_code={error_code}"
        if severity == ERROR:
            logger.error(log_message)
        elif severity == WARN:
            logger.warning(log_message)
        elif severity == DEBUG:
            logger.debug(log_message)
        else:
            logger.info(log_message)
        if severity not in (WARN, ERROR):
            # Owner order 2026-12-31: only WARNING/ERROR enter the
            # Platform DB. INFO (incl. command/policy success audit)
            # and DEBUG stay in the local log only; command failures
            # still arrive as WARN/ERROR.
            self.info_local_only += 1
            return event
        self.queue.put(event)
        if severity == ERROR and self.sink is not None and self._drain_lock.acquire(blocking=False):
            # ERROR reports immediately when possible — on a daemon
            # thread, never on the caller's (often the event loop,
            # via log capture): the sink is synchronous HTTP with a
            # 10 s budget, and blocking the loop on it froze the
            # heartbeat. Single-flight: a drain already running
            # picks this event up on its next pass / the periodic
            # drain, so a burst of ERRORs spawns one thread.
            threading.Thread(
                target=self._drain_in_background,
                name="telemetry-error-drain",
                daemon=True,
            ).start()
        return event

    def _drain_in_background(self) -> None:
        try:
            if self.sink is not None:
                self.queue.drain(self.sink)
        except Exception as exc:  # noqa: BLE001 — background drain must never crash the process
            logger.warning("[TELEMETRY] background drain failed: {}", type(exc).__name__)
        finally:
            self._drain_lock.release()

    def error(self, event_type: str, **kwargs: Any) -> TelemetryEvent | None:
        return self.emit(ERROR, event_type, **kwargs)

    def warn(self, event_type: str, **kwargs: Any) -> TelemetryEvent | None:
        return self.emit(WARN, event_type, **kwargs)

    def info(self, event_type: str, **kwargs: Any) -> TelemetryEvent | None:
        return self.emit(INFO, event_type, **kwargs)

    def debug(self, event_type: str, **kwargs: Any) -> TelemetryEvent | None:
        return self.emit(DEBUG, event_type, **kwargs)

    def drain(self) -> int:
        """Attempt delivery of queued events via the attached sink.

        Returns 0 when no sink is attached (inert default — nothing
        is sent anywhere until the app attaches a sink at startup).
        """
        if self.sink is None:
            return 0
        return self.queue.drain(self.sink)

    def summary(self) -> dict[str, Any]:
        """Diagnostics/GUI payload: queue state + level counters."""
        return {
            "device_id": self.device_id,
            "diagnostic_mode": self.diagnostic_mode,
            "sink_attached": self.sink is not None and not isinstance(self.sink, NullDiagnosticsSink),
            "sink_inert": self.sink is None or isinstance(self.sink, NullDiagnosticsSink),
            "emitted": self.emitted,
            "info_local_only": self.info_local_only,
            "debug_dropped": self.debug_dropped,
            "queue": self.queue.stats(),
        }


# Module-level no-op emitter for components constructed without one
# (keeps optional wiring cheap; emits are local-log only, nothing
# queued, nothing sent). It is deliberately NOT shared state: each
# component that cares owns its emitter via the BridgeContext.
_NOOP_EMITTER = TelemetryEmitter(device_id=None)


def noop_emitter() -> TelemetryEmitter:
    return _NOOP_EMITTER
