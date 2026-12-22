"""Broker-link self-healing (2026-12-22 frozen-suggestions incident).

Root cause this module exists for: the MT5 terminal lost its broker
link while the IPC attach stayed up. ``driver.connected`` (IPC only)
stayed True, ``account_info()`` returned None on every 1 s poll, and
the account poller swallowed the failure at DEBUG — so the ``account``
sync batch silently stopped for hours, the server freshness gate
vetoed every analysis job (account snapshot age >20000 s vs a 300 s
threshold), and chart subscriptions failed ``symbol_not_found``
because ``symbols_get()`` came back empty. Nothing logged at a level
anyone would see, and nothing tried to heal.

The heal path here is deliberately boring and bounded:

* consecutive account failures are counted; the first failure and
  the heal trigger log at WARNING (repeats throttled, never debug);
* after ``ACCOUNT_FAILURE_HEAL_THRESHOLD`` consecutive failures a
  reconnect is claimed — disconnect (BUG-310: ``shutdown()`` is
  always attempted) + the existing resilient ``driver.connect()``,
  which re-attaches to the terminal's already-logged-in account.
  No password is requested, stored, or handled here: the terminal
  owns its login, exactly as on a manual ``reconnect_mt5``;
* heal attempts back off exponentially (base
  ``HEAL_BACKOFF_BASE_S``, capped ``HEAL_BACKOFF_CAP_S``) and never
  overlap — a dead broker is retried at most once per backoff
  window, never in a tight loop;
* a heal only counts as successful when the broker link is proven
  back (``terminal_info().connected``), not merely when IPC
  re-attached — IPC-up/broker-down is precisely the frozen state;
* on success the symbol-resolver cache (and the close-path IPC
  cache) is invalidated, so chart resolution re-reads the broker
  inventory instead of serving the empty snapshot taken while the
  broker link was down.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from .common import BridgeContext

#: Consecutive account-poll failures before a reconnect heal is
#: claimed. At the default 1 s poll interval that is ~3 s of proven
#: broker-link failure — long enough to ride out a single transient
#: IPC hiccup, short enough that the account batch never goes stale
#: against the server's 300 s freshness gate.
ACCOUNT_FAILURE_HEAL_THRESHOLD = 3
#: First heal-retry delay after a failed heal; doubles per failed
#: heal up to the cap. The FIRST heal (at the threshold) is
#: immediate — backoff only spaces retries.
HEAL_BACKOFF_BASE_S = 15.0
HEAL_BACKOFF_CAP_S = 300.0
#: Repeat WARNINGs for a continuing failure are throttled to this
#: cadence (the first failure and every heal attempt always log).
FAILURE_WARN_THROTTLE_S = 30.0


@dataclass(frozen=True)
class HealDecision:
    """Outcome of recording one account failure."""

    consecutive_failures: int
    should_warn: bool
    should_heal: bool
    #: Seconds until the next heal may be claimed (0 when claimed now
    #: or when the failure threshold has not been reached yet).
    heal_retry_in_s: float = 0.0


class BrokerHealTracker:
    """Thread-safe failure/heal bookkeeping shared by poller + sync.

    One tracker lives on the :class:`BridgeContext`; the account
    poller, ``handle_sync_request`` and the health surfaces all read
    the same state, so a heal claimed by one path is never raced by
    another and health can report the real broker-link state.
    """

    def __init__(
        self,
        *,
        threshold: int = ACCOUNT_FAILURE_HEAL_THRESHOLD,
        backoff_base_s: float = HEAL_BACKOFF_BASE_S,
        backoff_cap_s: float = HEAL_BACKOFF_CAP_S,
        warn_throttle_s: float = FAILURE_WARN_THROTTLE_S,
    ) -> None:
        self._threshold = max(1, threshold)
        self._backoff_base_s = backoff_base_s
        self._backoff_cap_s = backoff_cap_s
        self._warn_throttle_s = warn_throttle_s
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._heal_attempts = 0
        self._heal_in_progress = False
        self._last_heal_at: float | None = None
        self._last_warn_at: float | None = None
        self._last_failure_reason: str | None = None
        #: Last proven broker-link state: True (account/terminal
        #: probe succeeded), False (account_info None / terminal
        #: reports disconnected), None (never probed).
        self._broker_connected: bool | None = None

    # -- read-only views -------------------------------------------------
    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    @property
    def heal_attempts(self) -> int:
        with self._lock:
            return self._heal_attempts

    @property
    def heal_in_progress(self) -> bool:
        with self._lock:
            return self._heal_in_progress

    @property
    def broker_connected(self) -> bool | None:
        with self._lock:
            return self._broker_connected

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "broker_connected": self._broker_connected,
                "consecutive_account_failures": self._consecutive_failures,
                "heal_attempts": self._heal_attempts,
                "heal_in_progress": self._heal_in_progress,
                "last_failure_reason": self._last_failure_reason,
            }

    # -- state transitions ------------------------------------------------
    def _backoff_s(self) -> float:
        """Delay before the next heal may be claimed (lock held)."""
        if self._last_heal_at is None or self._heal_attempts <= 0:
            return 0.0
        return min(self._backoff_base_s * (2 ** (self._heal_attempts - 1)), self._backoff_cap_s)

    def _claim_locked(self, now: float) -> bool:
        """Claim a heal slot if none is running and backoff elapsed."""
        if self._heal_in_progress:
            return False
        if self._last_heal_at is not None and now - self._last_heal_at < self._backoff_s():
            return False
        self._heal_in_progress = True
        self._last_heal_at = now
        self._heal_attempts += 1
        return True

    def record_success(self) -> None:
        """A proven-good account snapshot: broker link is up."""
        with self._lock:
            self._consecutive_failures = 0
            self._heal_attempts = 0
            self._last_heal_at = None
            self._last_warn_at = None
            self._last_failure_reason = None
            self._broker_connected = True

    def mark_broker_disconnected(self, reason: str) -> None:
        """Record broker-link-down evidence without a failure count
        (e.g. ``terminal_info().connected == False``)."""
        with self._lock:
            self._broker_connected = False
            self._last_failure_reason = reason

    def record_failure(self, reason: str, *, now: float | None = None) -> HealDecision:
        """Count one account failure; claim a heal at the threshold.

        WARNING policy: the first failure of a streak always warns,
        repeats warn at most once per throttle window, and a claimed
        heal always warns — a continuing outage is visible in the
        log at WARNING without a 1 line/second flood.
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            self._consecutive_failures += 1
            self._broker_connected = False
            self._last_failure_reason = reason
            should_heal = False
            retry_in = 0.0
            if self._consecutive_failures >= self._threshold:
                should_heal = self._claim_locked(now)
                if not should_heal and self._last_heal_at is not None and not self._heal_in_progress:
                    retry_in = max(0.0, self._backoff_s() - (now - self._last_heal_at))
            should_warn = (
                should_heal
                or self._consecutive_failures == 1
                or self._last_warn_at is None
                or now - self._last_warn_at >= self._warn_throttle_s
            )
            if should_warn:
                self._last_warn_at = now
            return HealDecision(
                consecutive_failures=self._consecutive_failures,
                should_warn=should_warn,
                should_heal=should_heal,
                heal_retry_in_s=retry_in,
            )

    def claim_heal(self, reason: str, *, now: float | None = None) -> bool:
        """Claim an immediate heal (sync-request path), backoff-gated.

        A server ``sync_request`` whose account step fails is direct
        evidence the broker link is down; waiting for the poller
        threshold would only delay recovery. The claim still honours
        the in-progress flag and the retry backoff, so this can
        never tight-loop reconnects.
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            self._broker_connected = False
            self._last_failure_reason = reason
            self._consecutive_failures = max(self._consecutive_failures, self._threshold)
            return self._claim_locked(now)

    def heal_due(self, *, now: float | None = None) -> bool:
        """Claim a retry heal when failures persist past the backoff.

        Used by the account poller when a failed heal left the driver
        IPC-disconnected: the poller cannot probe ``account_info``
        in that state, so without this the retry would never fire
        and the bridge would stay frozen until a manual reconnect.
        A clean state (no failure streak — e.g. a manual disconnect)
        never claims: healing must not fight the operator.
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._consecutive_failures < self._threshold:
                return False
            return self._claim_locked(now)

    def finish_heal(self, success: bool) -> None:
        """Release the claimed heal slot with its outcome."""
        with self._lock:
            self._heal_in_progress = False
            if success:
                self._consecutive_failures = 0
                self._heal_attempts = 0
                self._last_heal_at = None
                self._last_warn_at = None
                self._last_failure_reason = None
                self._broker_connected = True
            else:
                self._broker_connected = False


def get_tracker(ctx: BridgeContext) -> BrokerHealTracker:
    """The context's tracker, lazily attached for bare/test contexts."""
    tracker = getattr(ctx, "broker_heal_tracker", None)
    if tracker is None:
        tracker = BrokerHealTracker()
        try:
            ctx.broker_heal_tracker = tracker  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001, S110 — a frozen fake context still gets a tracker back
            pass
    return tracker


def invalidate_symbol_resolver(ctx: BridgeContext) -> bool:
    """Drop cached symbol resolution + close-path IPC values.

    Called after every successful (re)connect/heal: mappings built
    against the previous terminal session — above all the EMPTY
    inventory snapshot taken while the broker link was down — must
    never be served again; the next chart/order resolution re-reads
    ``symbols_get()`` from the healed terminal. Returns True when a
    resolver was actually invalidated.
    """
    invalidated = False
    resolver = getattr(ctx, "symbol_resolver", None)
    if resolver is not None:
        try:
            resolver.invalidate()
            invalidated = True
        except Exception as exc:  # noqa: BLE001 — invalidation must never break reconnect
            logger.warning("[BROKER_HEAL] symbol resolver invalidation failed: {}", type(exc).__name__)
    ipc_cache = getattr(ctx, "ipc_cache", None)
    if ipc_cache is not None:
        try:
            ipc_cache.invalidate()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[BROKER_HEAL] IPC cache invalidation failed: {}", type(exc).__name__)
    if invalidated:
        logger.info("[BROKER_HEAL] symbol resolver cache invalidated — next resolution re-reads broker inventory")
    return invalidated


def perform_heal(ctx: BridgeContext, reason: str) -> bool:
    """Run one claimed heal: disconnect + reconnect + prove broker up.

    Blocking (MT5 IPC) — callers run it in a threadpool. The caller
    must already hold the claim (``record_failure`` /
    ``claim_heal`` / ``heal_due`` returned True); this always
    releases it via ``finish_heal``. Success requires the broker
    link proven back via ``terminal_info().connected`` — an IPC
    re-attach with the broker still down is the frozen state, not
    a heal, and keeps the backoff retry armed.
    """
    tracker = get_tracker(ctx)
    driver = ctx.driver
    logger.warning("[BROKER_HEAL] reconnect heal started ({}; attempt {})", reason, tracker.heal_attempts)
    try:
        # BUG-310: disconnect() always attempts shutdown(), releasing
        # any stale attach before connect() re-initializes.
        try:
            driver.disconnect()
        except Exception as exc:  # noqa: BLE001 — connect() also shutdowns first; never abort the heal
            logger.warning("[BROKER_HEAL] disconnect before heal raised: {}", type(exc).__name__)
        summary = driver.connect()
        if not summary.get("ok") or not driver.connected:
            logger.warning(
                "[BROKER_HEAL] reconnect failed: {} — next heal after backoff",
                summary.get("error") or "driver not connected",
            )
            tracker.finish_heal(False)
            return False
        # Prove the terminal→broker link, not just IPC.
        broker_ok: bool | None = None
        refresh = getattr(driver, "refresh_terminal", None)
        if callable(refresh):
            info = refresh()
            broker_ok = bool(info.get("connected")) if info else False
        else:
            broker_ok = getattr(driver, "broker_connected", None)
        if broker_ok is False:
            logger.warning(
                "[BROKER_HEAL] IPC re-attached but terminal still reports broker disconnected — "
                "heal not proven, backoff retry stays armed"
            )
            tracker.finish_heal(False)
            return False
        invalidate_symbol_resolver(ctx)
        tracker.finish_heal(True)
        logger.info("[BROKER_HEAL] broker link healed — account sync and chart resolution resume")
        return True
    except Exception as exc:  # noqa: BLE001 — a heal failure must never kill its caller
        logger.warning("[BROKER_HEAL] heal raised {}: {} — next heal after backoff", type(exc).__name__, exc)
        tracker.finish_heal(False)
        return False


def heal_broker_connection(ctx: BridgeContext, reason: str) -> bool:
    """Claim (backoff-gated) and run a heal. Blocking; threadpool it.

    Returns True only when a heal ran AND proved the broker link
    back. A skipped claim (backoff / already healing) returns False
    without touching the driver — never a tight reconnect loop.
    """
    tracker = get_tracker(ctx)
    if not tracker.claim_heal(reason):
        logger.warning(
            "[BROKER_HEAL] heal requested ({}) but backoff/already-healing gates it — not reconnecting now",
            reason,
        )
        return False
    return perform_heal(ctx, reason)
