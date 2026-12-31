"""Unit tests for the diagnostics log-capture bridge.

Label: unit. Covers ERROR/WARNING forwarding as structured
``log.<component>`` telemetry events, redaction (secrets + home
paths + truncation), same-signature throttling with suppressed
counts, the recursion guard, pre-attach buffering/flush, status
snapshot attachment, and central bridge_version/platform enrichment.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from loguru import logger

from nse_bridge import BRIDGE_VERSION
from nse_bridge.logging_setup import clear_registered_secrets, register_secret
from nse_bridge.reliability.log_capture import LogCapture, scrub_message
from nse_bridge.reliability.telemetry import ERROR, WARN, TelemetryEmitter, TelemetryEvent

pytestmark = pytest.mark.unit


class RecordingSink:
    def __init__(self) -> None:
        self.received: list[TelemetryEvent] = []

    def send(self, event: TelemetryEvent) -> bool:
        self.received.append(event)
        return True


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _record(message: str, level: str = "ERROR", name: str = "nse_bridge.main", exception=None) -> dict:
    return {
        "level": SimpleNamespace(name=level),
        "name": name,
        "message": message,
        "function": "some_function",
        "line": 42,
        "exception": exception,
    }


def _attached(clock: FakeClock | None = None, **capture_kwargs):
    sink = RecordingSink()
    emitter = TelemetryEmitter("dev-1", sink=sink)
    capture = LogCapture(clock=clock or FakeClock(), **capture_kwargs)
    capture.attach(emitter)
    return capture, emitter, sink


# ---------------------------------------------------------------------------
# Forwarding shape
# ---------------------------------------------------------------------------
def test_boot_error_forwarded_as_structured_event_and_delivered():
    capture, _emitter, sink = _attached()
    assert capture.handle_record(_record("[BOOT] MT5 auto-connect FAILED: initialize failed after 3 attempts"))
    assert len(sink.received) == 1  # ERROR drains immediately
    event = sink.received[0]
    assert event.severity == ERROR
    assert event.event_type == "log.boot"
    assert event.component == "boot"
    assert event.error_code is None
    assert event.device_id == "dev-1"
    assert len(event.to_dict()) == 9  # contract shape unchanged
    details = event.sanitized_details
    assert "MT5 auto-connect FAILED" in details["message"]
    assert details["logger"] == "nse_bridge.main"
    assert details["source"] == "some_function:42"
    assert details["bridge_version"] == BRIDGE_VERSION
    assert "/" in details["platform"]


def test_api_exception_record_carries_error_code_and_exception_message():
    capture, _emitter, sink = _attached()
    try:
        raise ValueError("terminal handle is gone")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
    assert capture.handle_record(
        _record(
            "[API] unhandled error on POST /api/v1/get_mt5_connection_status",
            name="nse_bridge.api.app",
            exception=exc_info,
        )
    )
    event = sink.received[0]
    assert event.event_type == "log.api"
    assert event.error_code == "ValueError"
    assert event.sanitized_details["exception"] == "terminal handle is gone"


def test_warning_forwarded_as_warn_and_queued_not_delivered_immediately():
    capture, emitter, sink = _attached()
    assert capture.handle_record(_record("[CHANNEL] disconnected: lost", level="WARNING"))
    assert sink.received == []  # WARN waits for the periodic drain
    queued = emitter.queue.snapshot()
    assert len(queued) == 1
    assert queued[0].severity == WARN
    assert queued[0].event_type == "log.channel"


def test_info_and_debug_records_are_ignored():
    capture, emitter, sink = _attached()
    assert not capture.handle_record(_record("[BOOT] all good", level="INFO"))
    assert not capture.handle_record(_record("[BOOT] detail", level="DEBUG"))
    assert sink.received == []
    assert len(emitter.queue) == 0


def test_untagged_record_falls_back_to_module_component():
    capture, _emitter, sink = _attached()
    assert capture.handle_record(_record("MT5 ACCOUNT MISMATCH: x", level="CRITICAL", name="nse_bridge.mt5.driver"))
    event = sink.received[0]
    assert event.severity == ERROR
    assert event.event_type == "log.driver"
    assert event.component == "driver"


def test_status_snapshot_rides_along_on_captured_events():
    sink = RecordingSink()
    emitter = TelemetryEmitter("dev-1", sink=sink)
    capture = LogCapture(clock=FakeClock())
    capture.attach(
        emitter,
        status_provider=lambda: {
            "mt5_state": "TERMINAL_ERROR",
            "mt5_connected": False,
            "broker_connected": None,
            "server_connected": False,
            "ws_state": "disconnected",
            "ignored_object": object(),
        },
    )
    assert capture.handle_record(_record("[BOOT] MT5 auto-connect FAILED: x"))
    details = sink.received[0].sanitized_details
    assert details["mt5_state"] == "TERMINAL_ERROR"
    assert details["server_connected"] is False
    assert details["ws_state"] == "disconnected"
    assert "ignored_object" not in details  # primitives only


# ---------------------------------------------------------------------------
# Throttle / dedupe
# ---------------------------------------------------------------------------
def test_identical_errors_throttled_with_suppressed_count_on_next():
    clock = FakeClock()
    capture, _emitter, sink = _attached(clock)
    message = "[API] unhandled error on POST /api/v1/get_mt5_connection_status"
    for _ in range(3):
        capture.handle_record(_record(message, name="nse_bridge.api.app"))
    assert len(sink.received) == 1  # 3 identical errors, one upload
    assert capture.suppressed == 2

    clock.advance(61.0)
    assert capture.handle_record(_record(message, name="nse_bridge.api.app"))
    assert len(sink.received) == 2
    assert sink.received[1].sanitized_details["suppressed_count"] == 2


def test_distinct_messages_same_component_are_not_collapsed_in_queue():
    capture, emitter, _sink = _attached()
    capture.handle_record(_record("[CHANNEL] first problem", level="WARNING"))
    capture.handle_record(_record("[CHANNEL] second, different problem", level="WARNING"))
    queued = emitter.queue.snapshot()
    assert len(queued) == 2
    assert queued[0].correlation_id != queued[1].correlation_id


# ---------------------------------------------------------------------------
# Recursion guard / never raises
# ---------------------------------------------------------------------------
def test_telemetry_own_lines_never_reenter():
    capture, emitter, sink = _attached()
    assert not capture.handle_record(
        _record("[TELEMETRY] log.boot severity=ERROR component=boot", name="nse_bridge.reliability.telemetry")
    )
    assert not capture.handle_record(
        _record("[TELEMETRY] diagnostics upload failed (HTTP 500)", name="some.other.module")
    )
    assert not capture.handle_record(
        _record("[DIAGNOSTICS] cannot read store", level="WARNING", name="nse_bridge.reliability.diagnostic_store")
    )
    assert sink.received == []
    assert len(emitter.queue) == 0


def test_sink_swallows_malformed_records_and_broken_emitter():
    capture, _emitter, _sink = _attached()
    capture.sink(SimpleNamespace(record={"level": None}))  # must not raise
    assert not capture.handle_record({})

    class BrokenEmitter:
        def emit(self, **kwargs):
            raise RuntimeError("emitter exploded")

    broken = LogCapture(clock=FakeClock())
    broken.attach(BrokenEmitter())  # type: ignore[arg-type]
    assert broken.handle_record(_record("[BOOT] boom"))  # swallowed, caller safe


def test_real_loguru_sink_captures_error_not_info_and_no_recursion():
    capture, _emitter, sink = _attached()
    sink_id = logger.add(capture.sink, level="WARNING", enqueue=False)
    try:
        logger.error("[BOOT] MT5 auto-connect FAILED: initialize failed after 3 attempts")
        logger.info("[BOOT] routine startup line")
        # The emitter's own [TELEMETRY] ERROR line (logged while
        # delivering the captured event) must not recurse: exactly
        # one event was captured and delivered.
        assert capture.captured == 1
        assert len(sink.received) == 1
        assert sink.received[0].event_type == "log.boot"
    finally:
        logger.remove(sink_id)


# ---------------------------------------------------------------------------
# Redaction / privacy
# ---------------------------------------------------------------------------
def test_message_redacts_secrets_and_home_paths_and_truncates():
    secret = "nsek_live_secret_value_123456"
    register_secret(secret)
    try:
        capture, _emitter, sink = _attached()
        assert capture.handle_record(
            _record(
                "[BOOT] failed for C:\\Users\\CustomerName\\AppData\\bridge token=abc123secret "
                f"key {secret} at /home/customername/.config and /Users/customername/Library"
            )
        )
    finally:
        clear_registered_secrets()
    message = sink.received[0].sanitized_details["message"]
    assert "CustomerName" not in message
    assert "customername" not in message
    assert "C:\\Users\\<redacted>\\AppData" in message
    assert "/home/<redacted>/.config" in message
    assert "abc123secret" not in message
    assert secret not in message
    assert "[REDACTED]" in message

    long_message = scrub_message("[BOOT] " + "x" * 2000)
    assert len(long_message) == 500
    assert long_message.endswith("...")


# ---------------------------------------------------------------------------
# Pre-attach buffer
# ---------------------------------------------------------------------------
def test_pre_attach_records_buffer_and_flush_on_attach_with_status():
    capture = LogCapture(clock=FakeClock())
    assert capture.handle_record(_record("[BOOT] early failure one"))
    assert capture.handle_record(_record("[BOOT] early failure two", level="WARNING"))
    assert capture.summary()["buffer_pending"] == 2

    sink = RecordingSink()
    emitter = TelemetryEmitter("dev-1", sink=sink)
    flushed = capture.attach(emitter, status_provider=lambda: {"mt5_state": "TERMINAL_ERROR"})
    assert flushed == 2
    assert capture.summary()["buffer_pending"] == 0
    # ERROR flushed + delivered immediately; WARN flushed into queue.
    assert [event.event_type for event in sink.received] == ["log.boot"]
    assert sink.received[0].sanitized_details["mt5_state"] == "TERMINAL_ERROR"
    queued = emitter.queue.snapshot()
    assert len(queued) == 1
    assert queued[0].sanitized_details["mt5_state"] == "TERMINAL_ERROR"
    assert "early failure two" in queued[0].sanitized_details["message"]


def test_buffer_is_bounded_and_detach_returns_to_buffering():
    capture = LogCapture(clock=FakeClock(), buffer_max_items=3)
    for index in range(5):
        capture.handle_record(_record(f"[BOOT] distinct failure {chr(97 + index)}"))
    assert capture.summary()["buffer_pending"] == 3

    sink = RecordingSink()
    emitter = TelemetryEmitter("dev-1", sink=sink)
    capture.attach(emitter)
    capture.detach()
    assert capture.handle_record(_record("[BOOT] after detach"))
    assert capture.summary()["buffer_pending"] == 1


# ---------------------------------------------------------------------------
# Central enrichment
# ---------------------------------------------------------------------------
def test_emitter_enriches_every_event_with_version_and_platform():
    emitter = TelemetryEmitter("dev-1")
    event = emitter.emit(ERROR, "self_healing.test", component="self_healing", details={"k": "v"})
    assert event is not None
    assert event.sanitized_details["bridge_version"] == BRIDGE_VERSION
    assert event.sanitized_details["platform"]
    assert event.sanitized_details["k"] == "v"

    # Caller-supplied values win over the defaults.
    event = emitter.emit(
        WARN,
        "self_healing.test2",
        component="self_healing",
        details={"bridge_version": "0.0.0-test", "platform": "test-os"},
    )
    assert event is not None
    assert event.sanitized_details["bridge_version"] == "0.0.0-test"
    assert event.sanitized_details["platform"] == "test-os"


def test_structured_fields_level_occurred_at_fingerprint_context_traceback():
    from datetime import UTC, datetime

    capture, _emitter, sink = _attached()
    try:
        raise ValueError("boom token=supersecretvalue")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
    record = _record("[BOOT] failed hard", level="CRITICAL", exception=exc_info)
    record["time"] = datetime(2026, 12, 31, 0, 48, tzinfo=UTC)
    record["extra"] = {"symbol": "XAUUSD", "password": "supersecretvalue", "nested": {"x": 1}}
    assert capture.handle_record(record)
    details = sink.received[0].sanitized_details
    assert details["level"] == "CRITICAL"
    assert details["occurred_at"] == "2026-12-31T00:48:00+00:00".replace("+00:00", "Z")
    assert len(details["fingerprint"]) == 64
    assert details["exception_type"] == "ValueError"
    assert "ValueError" in details["traceback"]
    assert "supersecretvalue" not in str(details)
    assert details["context"]["symbol"] == "XAUUSD"
    assert "nested" not in details["context"]
    assert details["bridge_version"] == "1.5.12"
