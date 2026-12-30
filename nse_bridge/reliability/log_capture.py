"""Log-capture bridge: plain ERROR/WARNING log lines -> telemetry.

The structured telemetry pipeline (:mod:`.telemetry`) only ever saw
events that components emitted explicitly (self-healing, policy).
Plain ``logger.error`` / ``logger.warning`` call sites — the BOOT
MT5 auto-connect failure, the API unhandled-error handler, channel
disconnects — were visible in the local Diagnostics screen but never
reached the Platform, so customer defects stayed invisible server
side. This module closes that gap: a loguru sink forwards every
ERROR/WARNING record to the :class:`TelemetryEmitter` as a
structured event on the SAME contract (same nine fields, same
``POST /api/v1/connector/diagnostics`` endpoint, same queue/drain).

Event shape:

- ``event_type`` is ``log.<component>`` where the component comes
  from the bracket tag most call sites already use
  (``[BOOT] ...`` -> ``log.boot``, ``[API] ...`` -> ``log.api``);
  untagged records fall back to the logger module's last segment.
- ``severity`` is ERROR (ERROR/CRITICAL records) or WARN (WARNING).
- ``error_code`` is the exception type name when the record carries
  one (``logger.exception``), else None.
- ``sanitized_details`` carries the redacted, path-scrubbed,
  truncated message plus the logger module, source line, an optional
  exception message, a suppressed-repeat count (see throttle), and
  a cheap MT5/server status snapshot when the app provides one.
  ``bridge_version`` / ``platform`` are added centrally by the
  emitter, so every event — captured or explicit — is aggregatable
  by version.
- ``correlation_id`` is a stable hash of the message signature.
  The diagnostic queue dedups on event_type + error_code +
  correlation id; without a per-signature id, distinct warnings
  from one component would collapse into a single queued entry
  while delivery is pending, and the defects we most need would be
  the ones dropped.

Guards (a diagnostics path must never become the defect):

- Throttle: the same message signature forwards at most once per
  ``THROTTLE_WINDOW_S``; repeats inside the window are counted and
  reported as ``suppressed_count`` on the next forwarded event.
  Three identical API errors in a row therefore cost one upload,
  well inside the server budget (30/min/device).
- Recursion: records from the reliability package itself and
  ``[TELEMETRY]``-tagged lines never re-enter, and a thread-local
  re-entrancy flag covers the emitter's own log line (emitting an
  ERROR logs an ERROR).
- Never raises: the sink swallows every exception; a capture
  failure can never break or block the logging caller beyond the
  emitter's existing ERROR-immediate-drain behaviour.
- Pre-attach buffer: boot logs errors before the app lifespan
  creates the emitter, so records captured while no emitter is
  attached are buffered (bounded) and flushed on attach.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import traceback as traceback_mod
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from ..logging_setup import redact_text, sanitize_payload
from .telemetry import ERROR, WARN, TelemetryEmitter

__all__ = [
    "BUFFER_MAX_ITEMS",
    "MAX_EXCEPTION_CHARS",
    "MAX_MESSAGE_CHARS",
    "THROTTLE_WINDOW_S",
    "LogCapture",
    "install_log_capture",
    "log_capture",
    "scrub_message",
]

#: Forwarded message cap. Enough to identify the defect, small
#: enough that a pathological log line cannot bloat the queue or
#: the upload.
MAX_MESSAGE_CHARS = 500
MAX_EXCEPTION_CHARS = 300
MAX_TRACEBACK_CHARS = 2000

#: Same-signature forwarding window (see module docstring).
THROTTLE_WINDOW_S = 60.0

#: Pre-attach buffer bound (boot errors before the emitter exists).
BUFFER_MAX_ITEMS = 50

#: Bound on remembered signatures; older entries are pruned past it.
_MAX_SIGNATURES = 1024

_TAG_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9_-]*)\]\s*")
_DIGITS_RE = re.compile(r"\d+")
_COMPONENT_CLEAN_RE = re.compile(r"[^a-z0-9_]+")

# Home-directory paths name the customer (C:\Users\<name>\...).
# Scrub the account segment on every OS spelling; the rest of the
# path (which file failed) stays useful for defect hunting.
_USER_PATH_RES = [
    re.compile(r"([A-Za-z]:[\\/]Users[\\/])[^\\/\s\"']+"),
    re.compile(r"(/Users/)[^/\s\"']+"),
    re.compile(r"(/home/)[^/\s\"']+"),
]

_LEVEL_SEVERITY = {"ERROR": ERROR, "CRITICAL": ERROR, "WARNING": WARN}


def scrub_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Redact secrets, scrub home-directory account names, truncate.

    ``redact_text`` handles labelled secrets (Bearer, token=,
    password=, ...) and every registered secret value verbatim;
    the path patterns remove the OS account name; the result is
    capped at ``limit`` chars.
    """
    out = text
    for pattern in _USER_PATH_RES:
        out = pattern.sub(r"\1<redacted>", out)
    out = redact_text(out)
    if len(out) > limit:
        out = out[: limit - 3] + "..."
    return out


def _component_for(message: str, logger_name: str) -> str:
    match = _TAG_RE.match(message)
    if match:
        raw = match.group(1)
    else:
        raw = logger_name.rsplit(".", 1)[-1] if logger_name else "bridge"
    component = _COMPONENT_CLEAN_RE.sub("_", raw.lower()).strip("_")
    return component or "bridge"


def _exception_parts(record: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(type name, scrubbed message, scrubbed truncated traceback)."""
    exc = record.get("exception")
    if not exc:
        return None, None, None
    try:
        exc_type, exc_value, exc_tb = exc[0], exc[1], exc[2] if len(exc) > 2 else None
    except (TypeError, IndexError, KeyError):
        return None, None, None
    if exc_type is None:
        return None, None, None
    type_name = getattr(exc_type, "__name__", None) or str(exc_type)
    message = scrub_message(str(exc_value), MAX_EXCEPTION_CHARS) if exc_value is not None else None
    tb_text = None
    if exc_tb is not None:
        try:
            tb_text = scrub_message(
                "".join(traceback_mod.format_exception(exc_type, exc_value, exc_tb)),
                MAX_TRACEBACK_CHARS,
            )
        except Exception:  # noqa: BLE001
            tb_text = None
    return type_name, message or None, tb_text


def _occurred_at(record: dict[str, Any]) -> str:
    """Original record time as ISO-8601 UTC (buffered boot events
    keep their real occurrence time, not flush time)."""
    raw = record.get("time")
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class LogCapture:
    """Forward ERROR/WARNING log records to a TelemetryEmitter.

    One instance is the process-wide capture (:data:`log_capture`);
    tests build their own. ``attach`` is called by the app lifespan
    once the emitter (and its HTTP sink) exists; ``detach`` on
    shutdown returns the capture to buffering so a stale emitter
    from a previous app instance never receives new records.
    """

    def __init__(
        self,
        *,
        throttle_window_s: float = THROTTLE_WINDOW_S,
        buffer_max_items: int = BUFFER_MAX_ITEMS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.throttle_window_s = throttle_window_s
        self._clock = clock
        self._emitter: TelemetryEmitter | None = None
        self._status_provider: Callable[[], dict[str, Any]] | None = None
        self._buffer: deque[dict[str, Any]] = deque(maxlen=buffer_max_items)
        # signature -> [last_forwarded_at, suppressed_since]
        self._seen: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._local = threading.local()
        self.captured = 0
        self.suppressed = 0
        self.buffered = 0
        self.flushed = 0
        self._installed = False

    @property
    def attached(self) -> bool:
        return self._emitter is not None

    def attach(
        self,
        emitter: TelemetryEmitter,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> int:
        """Attach the emitter and flush buffered pre-attach records.

        Returns how many buffered events were flushed. Buffered
        events gain the current status snapshot (MT5/server state at
        attach time) for keys they do not already carry.
        """
        with self._lock:
            self._emitter = emitter
            self._status_provider = status_provider
            pending = list(self._buffer)
            self._buffer.clear()
        status = self._status_snapshot()
        for event_kwargs in pending:
            if status:
                details = event_kwargs.setdefault("details", {})
                for key, value in status.items():
                    details.setdefault(key, value)
            self._emit(emitter, event_kwargs)
            self.flushed += 1
        return len(pending)

    def detach(self) -> None:
        with self._lock:
            self._emitter = None
            self._status_provider = None

    # ------------------------------------------------------------------
    def sink(self, message: Any) -> None:
        """Loguru sink entry point. Never raises."""
        try:
            self.handle_record(message.record)
        except Exception:  # noqa: BLE001, S110 — a log sink must never raise into the caller
            pass

    def handle_record(self, record: dict[str, Any]) -> bool:
        """Forward one loguru record. Returns True when forwarded or
        buffered, False when filtered/throttled. Never raises."""
        try:
            return self._handle(record)
        except Exception:  # noqa: BLE001 — capture must never break the logging caller
            return False

    def _handle(self, record: dict[str, Any]) -> bool:
        if getattr(self._local, "active", False):
            return False  # emitting logs a line; that line is not a defect
        level = record.get("level")
        severity = _LEVEL_SEVERITY.get(getattr(level, "name", str(level or "")))
        if severity is None:
            return False
        logger_name = str(record.get("name") or "")
        message = str(record.get("message") or "")
        # Recursion guard: the telemetry pipeline's own lines (the
        # emitter's [TELEMETRY] line, sink upload warnings, queue
        # eviction warnings) must never feed back into telemetry.
        if logger_name.startswith("nse_bridge.reliability") or message.startswith("[TELEMETRY]"):
            return False

        component = _component_for(message, logger_name)
        error_code, exception_message, traceback_text = _exception_parts(record)
        clean_message = scrub_message(message)
        signature = "|".join([severity, component, error_code or "", _DIGITS_RE.sub("#", clean_message)])

        now = self._clock()
        with self._lock:
            seen = self._seen.get(signature)
            if seen is not None and now - seen[0] < self.throttle_window_s:
                seen[1] += 1
                self.suppressed += 1
                return False
            suppressed_count = int(seen[1]) if seen is not None else 0
            self._seen[signature] = [now, 0]
            if len(self._seen) > _MAX_SIGNATURES:
                self._prune_locked(now)
            emitter = self._emitter

        fingerprint = hashlib.sha256(signature.encode()).hexdigest()
        details: dict[str, Any] = {
            "message": clean_message,
            "logger": logger_name,
            "level": getattr(level, "name", str(level or "")),
            "occurred_at": _occurred_at(record),
            "fingerprint": fingerprint,
        }
        extra = record.get("extra")
        if isinstance(extra, dict) and extra:
            details["context"] = sanitize_payload(
                {str(k): v for k, v in extra.items() if v is None or isinstance(v, (str, bool, int, float))}
            )
        function = record.get("function")
        line = record.get("line")
        if function:
            details["source"] = f"{function}:{line}" if line else str(function)
        if exception_message:
            details["exception"] = exception_message
        if error_code:
            details["exception_type"] = error_code
        if traceback_text:
            details["traceback"] = traceback_text
        if suppressed_count:
            details["suppressed_count"] = suppressed_count
        if emitter is not None:
            details.update(self._status_snapshot())

        event_kwargs: dict[str, Any] = {
            "severity": severity,
            "event_type": f"log.{component}",
            "component": component,
            "error_code": error_code,
            "correlation_id": "log-" + fingerprint[:12],
            "details": sanitize_payload(details),
        }
        self.captured += 1
        if emitter is None:
            with self._lock:
                self._buffer.append(event_kwargs)
                self.buffered += 1
            return True
        self._emit(emitter, event_kwargs)
        return True

    # ------------------------------------------------------------------
    def _emit(self, emitter: TelemetryEmitter, event_kwargs: dict[str, Any]) -> None:
        self._local.active = True
        try:
            emitter.emit(**event_kwargs)
        except Exception:  # noqa: BLE001, S110 — delivery failure never reaches the logging caller
            pass
        finally:
            self._local.active = False

    def _status_snapshot(self) -> dict[str, Any]:
        """Cheap MT5/server status fields, when the app provided a
        provider. Primitive values only; a failing provider yields
        no fields rather than breaking capture. No polling — the
        provider reads already-maintained state."""
        provider = self._status_provider
        if provider is None:
            return {}
        try:
            raw = provider() or {}
        except Exception:  # noqa: BLE001 — status is decoration, never a failure mode
            return {}
        return {
            str(key): value for key, value in raw.items() if value is None or isinstance(value, (str, bool, int, float))
        }

    def _prune_locked(self, now: float) -> None:
        stale = [sig for sig, seen in self._seen.items() if now - seen[0] >= self.throttle_window_s]
        for sig in stale:
            del self._seen[sig]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "attached": self._emitter is not None,
                "captured": self.captured,
                "suppressed": self.suppressed,
                "buffered": self.buffered,
                "flushed": self.flushed,
                "buffer_pending": len(self._buffer),
            }


#: Process-wide capture. Installed as a loguru sink by the boot path
#: (``main`` + ``setup_logging``); attached to the emitter by the app
#: lifespan. Buffering covers everything logged in between.
log_capture = LogCapture()


def install_log_capture() -> int | None:
    """Add the capture sink to loguru (WARNING and above), once.

    Called at the very start of the serve path so early boot errors
    buffer instead of vanishing; ``setup_logging`` removes all
    sinks and re-adds this one via its ``capture_sink`` parameter,
    so a repeat call (second ``main()`` in one process) must not
    stack a duplicate sink that would double-count suppressions.
    """
    if log_capture._installed:
        return None
    log_capture._installed = True
    return logger.add(log_capture.sink, level="WARNING", enqueue=False)
