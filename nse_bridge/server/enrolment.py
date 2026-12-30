"""Device enrolment at startup (CONTRACT v1 §3.1/§3.2, §5.1).

Phase 2 built the REST client (``validate-key``, ``register-device``)
and the WS channel, but nothing in the running app ever called them
at startup — the channel connected with headers directly. This module
closes that gap: enrolment is the state machine that establishes the
device identity BEFORE the WS channel may open (§5.1: "Device
enrolled first via REST").

States::

    NOT_CONFIGURED  — no server key / no server URL configured;
                      enrolment disabled (honest state, not an error).
    VALIDATING      — a validate-key → register-device attempt is in
                      flight (startup enrolment or re-enrolment).
    REGISTERED      — validate-key + register-device both succeeded;
                      the WS channel may open; ``session_expires_at``
                      is the live session expiry from the server.
    FAILED_AUTH     — 401 ``key_invalid``/``key_revoked`` or 403 on
                      either call: TERMINAL for this key. No retry
                      with the same key, no unauthenticated fallback,
                      sync stops immediately (§3.1). Only a new key
                      (``reset_for_new_key``) leaves this state.
    FAILED_TRANSIENT — 5xx / 429 / network error: retry with backoff
                      (500 ms doubling → 30 s + jitter, §5.4).
    FAILED          — TERMINAL for this key's current retry cycle:
                      ``MAX_TRANSIENT_ATTEMPTS`` consecutive transient
                      failures with no success. The exact server reason
                      is kept in ``last_error`` / ``last_error_message``
                      (verbatim). The supervisor keeps retrying, but
                      only on the slow schedule (``FAILED_SLOW_RETRY_S``)
                      — fast retries have stopped, so the dashboard must
                      show this as failed, not "validating".

A VALIDATING state that never resolves is a bug, not a state: the
only producer of a parked VALIDATING is the REST client's §3.2
re-enrolment (``note_reauth_start``), and if its completion callback
never fires (a non-ServerError escaping ``register-device``, a
cancelled task) the supervisor used to park in VALIDATING forever —
the channel gate waited forever, sync stayed queued, and the
dashboard showed "Validating" for a 10+ minute session while the
server recorded heartbeats. The supervisor therefore watches
VALIDATING: if it lasts longer than ``VALIDATING_STALE_S`` (above the
worst case for one register-device attempt, ~4 × 30 s + backoff) it
drives an enrolment attempt itself, which always lands in a
definitive state. VALIDATING is never terminal and never permanent.

Re-enrolment after a 401 (§3.2): Phase 2's :mod:`nse_bridge.server.rest`
already implements the recovery path — a 401 on a non-auth endpoint
re-enrols via ``register-device`` ONCE, then retries the original call
once; if ``register-device`` itself 401s the error propagates. This
manager does NOT duplicate that path: the REST client notifies it
(``note_reauth_*``) so the state machine reflects the outcome
(``REGISTERED`` again, or ``FAILED_AUTH`` when the key itself is bad).
The full ``validate-key → register-device`` sequence is the startup
enrolment path implemented here (``enrol_once``).

The manager supervises continuously (``run``): it parks while
``REGISTERED`` (woken by a re-auth notification), retries transient
failures with backoff, parks while unconfigured (re-checking every
few seconds so a key entered at runtime via Settings takes effect),
and exits on ``FAILED_AUTH`` or when the stop event is set. It never
blocks app start: the lifespan runs it as a background task, and the
local GUI + MT5 keep working while the Platform is down.

Entitlements are NOT enrol-time constants. The Platform resolves
them live (plan, bound MT5 account — e.g. the demo carve-out that
grants ``auto_trade``/``position_manager`` only once a demo account
is bound), so a snapshot taken at enrolment goes stale the moment
the account binds or the plan changes: on 2026-12-30 enrolment ran
11 s before the demo account bound, the cached entitlements stayed
``false``, and the Bridge rejected a server-authorized SELL locally
with ``AutoTradeNotEnabled`` until a manual restart. While
``REGISTERED`` the supervisor therefore re-runs ``validate-key``
every ``ENTITLEMENT_REFRESH_INTERVAL_S`` and immediately when
``request_entitlement_refresh`` is called (the WS channel calls it
on first account bind / account switch). Refresh failure policy is
fail-closed and explicit: a transient failure keeps the last known
entitlements only until they are ``ENTITLEMENT_MAX_STALE_S`` old,
then they reset to the secure defaults (all disabled) until a
refresh succeeds; a fatal auth failure clears them at once and
terminal-fails the key (``FAILED_AUTH``, §3.1). A failed refresh
never widens permissions.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from loguru import logger

from ..secrets import is_valid_device_key
from .errors import ServerError
from .manifest import ManifestTracker, build_manifest
from .rest import Entitlements

if TYPE_CHECKING:
    from ..engine.common import BridgeContext
    from .rest import RestClient, ValidateKeyResult

__all__ = [
    "EnrolmentManager",
    "EnrolmentState",
    "EnrolmentStatus",
    "enrolment_backoff_delay",
]

#: §5.4 reconnect schedule, reused for enrolment retries: 500 ms
#: doubling, capped at 30 s, + 0–100 ms jitter.
ENROLMENT_BACKOFF_INITIAL_S = 0.5
ENROLMENT_BACKOFF_CAP_S = 30.0
ENROLMENT_BACKOFF_FACTOR = 2.0
ENROLMENT_JITTER_MAX_S = 0.1
#: How often the supervisor re-checks for configuration while
#: NOT_CONFIGURED (a key entered at runtime via Settings applies
#: without a bridge restart).
NOT_CONFIGURED_POLL_S = 5.0
#: Consecutive transient failures after which enrolment is TERMINAL
#: for the fast-retry cycle (state FAILED). N = 10: with the §5.4
#: backoff that is ~2.5 minutes of fast retries (0.5 + 1 + 2 + 4 + 8
#: + 16 + 30 × 4 s of backoff between attempts) before the dashboard
#: stops saying "retrying" and says "failed" with the exact server
#: reason. The supervisor keeps retrying afterwards, but only on the
#: slow schedule (FAILED_SLOW_RETRY_S) — see the module docstring.
MAX_TRANSIENT_ATTEMPTS = 10
#: Slow retry schedule once FAILED (seconds between attempts). The
#: device keeps trying to enrol on this schedule until it succeeds,
#: a new key arrives (reset_for_new_key), or the bridge stops.
FAILED_SLOW_RETRY_S = 60.0
#: A parked VALIDATING older than this is stale and the supervisor
#: drives an enrolment attempt itself (see the module docstring).
#: Above the worst case for one register-device attempt through the
#: REST client (~4 × 30 s request timeout + backoff ≈ 125 s), so a
#: genuinely slow re-enrolment is never interrupted.
VALIDATING_STALE_S = 180.0
#: How often entitlements are re-resolved via validate-key while
#: REGISTERED. Entitlements depend on live server state (bound MT5
#: account, plan), not just the key, so the enrol-time snapshot must
#: not be trusted for the whole session (2026-12-30 incident: enrol
#: 11 s before the demo account bound → cached auto_trade=false →
#: server-authorized trade rejected locally). 60 s bounds the stale
#: window after any bind/plan change even if no event trigger fires;
#: the account bind/switch trigger refreshes immediately.
ENTITLEMENT_REFRESH_INTERVAL_S = 60.0
#: Fail-closed staleness bound: if no validate-key refresh has
#: succeeded for this long, cached entitlements reset to the secure
#: defaults (all disabled) until a refresh succeeds. A transient
#: refresh failure inside the bound keeps the last known values
#: (never widens them); past the bound the Bridge must not keep
#: authorizing trades on permissions the server may have revoked.
ENTITLEMENT_MAX_STALE_S = 900.0


class EnrolmentState(str):
    """Enrolment states (see the module docstring for the transitions)."""

    NOT_CONFIGURED = "not_configured"
    VALIDATING = "validating"
    REGISTERED = "registered"
    FAILED_AUTH = "failed_auth"
    FAILED_TRANSIENT = "failed_transient"
    #: Terminal for the fast-retry cycle: MAX_TRANSIENT_ATTEMPTS
    #: consecutive transient failures. Slow-schedule retries continue
    #: (FAILED_SLOW_RETRY_S); only a new key or a success leaves it.
    FAILED = "failed"


#: Terminal enrolment states: no fast retry happens in them.
#: FAILED_AUTH never retries with the same key (§3.1); FAILED retries
#: only on the slow schedule.
TERMINAL_ENROLMENT_STATES = frozenset({EnrolmentState.FAILED_AUTH, EnrolmentState.FAILED})


def enrolment_backoff_delay(
    attempt: int,
    *,
    initial_s: float = ENROLMENT_BACKOFF_INITIAL_S,
    cap_s: float = ENROLMENT_BACKOFF_CAP_S,
    factor: float = ENROLMENT_BACKOFF_FACTOR,
) -> float:
    """§5.4 backoff: ``initial``, doubling, capped at ``cap``.

    ``attempt`` counts consecutive transient failures (0 = first retry).
    """
    return min(initial_s * (factor**attempt), cap_s)


@dataclass
class EnrolmentStatus:
    """Snapshot of the enrolment state, for the GUI + diagnostics."""

    state: str = EnrolmentState.NOT_CONFIGURED
    configured: bool = False
    last_error: str | None = None  # contract §3.6 error code, e.g. "key_invalid"
    last_error_message: str | None = None  # server message, truncated; never key material
    attempts: int = 0  # validate-key → register-device attempts so far
    #: True in the terminal states (FAILED_AUTH, FAILED): fast retries
    #: have stopped. FAILED still retries on the slow schedule.
    terminal: bool = False
    #: Consecutive transient failures in the current retry cycle
    #: (resets on success or on the slow-schedule retry after FAILED).
    transient_failures: int = 0
    #: ISO-8601 UTC time of the next scheduled retry attempt, or None
    #: when no retry is scheduled (terminal FAILED_AUTH, REGISTERED,
    #: NOT_CONFIGURED). The dashboard shows this instead of a bare
    #: "retrying" so a stuck-looking state always names its next step.
    next_retry_at: str | None = None
    #: ISO-8601 UTC time of the last enrolment attempt / last success.
    last_attempt_at: str | None = None
    last_success_at: str | None = None


class EnrolmentManager:
    """Owns the enrolment state machine for one REST client.

    Backoff delays actually waited are recorded on
    :attr:`backoff_delays` so tests can observe the §5.4 schedule
    without waiting on real sleeps.
    """

    def __init__(
        self,
        ctx: BridgeContext,
        rest_client: RestClient,
        *,
        retry_base_s: float = ENROLMENT_BACKOFF_INITIAL_S,
        retry_cap_s: float = ENROLMENT_BACKOFF_CAP_S,
        jitter: bool = True,
        telemetry: Any | None = None,
        manifest_tracker: ManifestTracker | None = None,
        slow_retry_s: float = FAILED_SLOW_RETRY_S,
        validating_stale_s: float = VALIDATING_STALE_S,
        entitlement_refresh_s: float = ENTITLEMENT_REFRESH_INTERVAL_S,
        entitlement_max_stale_s: float = ENTITLEMENT_MAX_STALE_S,
    ) -> None:
        self._ctx = ctx
        self._rest = rest_client
        self._retry_base_s = retry_base_s
        self._retry_cap_s = retry_cap_s
        self._jitter = jitter
        self._slow_retry_s = slow_retry_s
        self._validating_stale_s = validating_stale_s
        self._entitlement_refresh_s = entitlement_refresh_s
        self._entitlement_max_stale_s = entitlement_max_stale_s
        # TelemetryEmitter (ARCHITECTURE-CONTRACT §8), optional.
        self.telemetry = telemetry if telemetry is not None else getattr(ctx, "telemetry", None)
        # Manifest tracker (§4.1): shared with the WS channel so the
        # REST post here and the WS ``manifest.update`` frame there
        # agree on what the server already has.
        self.manifest_tracker = manifest_tracker or ManifestTracker()
        self._status = EnrolmentStatus(configured=self.is_configured)
        self._transient_failures = 0
        self.backoff_delays: list[float] = []
        # Monotonic timestamp of the current VALIDATING entry (None
        # otherwise) — the supervisor's stale-VALIDATING watchdog.
        self._validating_since: float | None = None
        # Supervisor loop handle: run() records both so
        # reset_for_new_key can relaunch the loop after run() returned
        # (it returns on FAILED_AUTH — terminal for the OLD key — which
        # would otherwise leave a freshly entered key parked in
        # NOT_CONFIGURED with nobody polling: the 2026-11-29 GAP-3).
        self._stop_event: asyncio.Event | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        # Poll cadence while NOT_CONFIGURED (tests shrink it).
        self._not_configured_poll_s = NOT_CONFIGURED_POLL_S
        # Signature (len, 8-char prefix) of the last malformed stored
        # key the pre-check refused — logs once per distinct value
        # instead of on every NOT_CONFIGURED poll tick.
        self._invalid_key_sig: tuple[int, str] | None = None
        # Set by request_revalidation(): the WS channel saw repeated
        # WS-auth failures (HTTP 401/403 on the handshake) while REST
        # validation still succeeds, which points at a stale device
        # session — the supervisor re-runs enrol_once to re-register.
        # The supervisor owns every enrol_once call, so this event is
        # the only way to ask for a revalidation from outside.
        self._revalidate_event = asyncio.Event()
        # Set by request_entitlement_refresh(): the bound MT5 account
        # appeared/changed, so server-resolved entitlements may have
        # changed with it (demo carve-out, per-account plan) — the
        # supervisor re-runs validate-key immediately instead of
        # waiting for the periodic refresh.
        self._entitlement_refresh_event = asyncio.Event()
        # Monotonic time of the last successful validate-key (enrol,
        # re-auth cache refresh, or entitlement refresh); None = never.
        # Drives the fail-closed staleness bound.
        self._entitlements_refreshed_at: float | None = None
        # Per-waiter state events: every state transition wakes all
        # current waiters (the WS channel gate, the supervisor's park
        # loop). The old 100 ms state polls burned ~40k wakeups/hour
        # while idle; events wake exactly on transition. Per-waiter
        # (not one shared Event) so a clearing waiter can never swallow
        # another's wake — _set_state is sync and can signal safely.
        self._state_waiters: set[asyncio.Event] = set()
        # In-flight best-effort manifest POST (§4.1): enrol_once fires
        # it as a background task (see there) so a slow/hung POST can
        # never hold enrolment completion — or supervisor shutdown —
        # hostage. Kept referenced so it is never GC'd mid-flight.
        self._manifest_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    @property
    def state(self) -> str:
        return self._status.state

    @property
    def is_registered(self) -> bool:
        return self._status.state == EnrolmentState.REGISTERED

    @property
    def is_configured(self) -> bool:
        """A key AND a server base URL must be configured (§3.1)."""
        token = self._ctx.settings.server_token or getattr(self._rest, "api_key", "")
        return bool(token) and bool(self._ctx.settings.server_base_url)

    @property
    def session_expires_at(self) -> str | None:
        return getattr(self._rest, "session_expires_at", None)

    def to_dict(self) -> dict[str, Any]:
        """Diagnostics/GUI payload (no key material, ever)."""
        status = self._status
        return {
            "state": status.state,
            "configured": self.is_configured,
            "last_error": status.last_error,
            "last_error_message": status.last_error_message,
            "attempts": status.attempts,
            "terminal": status.state in TERMINAL_ENROLMENT_STATES,
            "transient_failures": self._transient_failures,
            "next_retry_at": status.next_retry_at,
            "last_attempt_at": status.last_attempt_at,
            "last_success_at": status.last_success_at,
            "session_expires_at": self.session_expires_at,
            "user_id": getattr(self._rest, "user_id", None),
            # Live entitlements the command validator will enforce
            # right now (refreshed periodically / on account bind).
            "entitlements": asdict(self._rest.entitlements),
        }

    # ------------------------------------------------------------------
    def _set_state(
        self,
        state: str,
        *,
        last_error: str | None = None,
        last_error_message: str | None = None,
    ) -> None:
        previous = self._status.state
        self._status.state = state
        self._status.configured = self.is_configured
        self._status.terminal = state in TERMINAL_ENROLMENT_STATES
        self._status.transient_failures = self._transient_failures
        if state == EnrolmentState.VALIDATING:
            # (Re)entering VALIDATING (re)starts the stale watchdog.
            if self._validating_since is None:
                self._validating_since = time.monotonic()
        else:
            self._validating_since = None
        if state == EnrolmentState.REGISTERED:
            self._status.last_success_at = datetime.now(UTC).isoformat()
            self._status.next_retry_at = None
        elif state in (
            EnrolmentState.FAILED_AUTH,
            EnrolmentState.NOT_CONFIGURED,
            EnrolmentState.VALIDATING,
        ):
            # No retry is scheduled in these states (FAILED_AUTH needs
            # a new key; NOT_CONFIGURED needs configuration; VALIDATING
            # means the attempt the old next_retry_at pointed at is
            # now running).
            self._status.next_retry_at = None
        for waiter in list(self._state_waiters):
            waiter.set()
        if last_error is not None or state in (
            EnrolmentState.REGISTERED,
            EnrolmentState.VALIDATING,
            EnrolmentState.NOT_CONFIGURED,
        ):
            # A fresh attempt / success / unconfigured clears the old error.
            self._status.last_error = last_error
            self._status.last_error_message = last_error_message
        # Structured telemetry on state changes only (INFO is local-only,
        # WARN/ERROR are queued — §8). No event spam for repeated sets.
        if previous != state and self.telemetry is not None:
            if state == EnrolmentState.REGISTERED:
                self.telemetry.info(
                    "enrolment.registered",
                    component="server.enrolment",
                    details={"attempts": self._status.attempts},
                )
            elif state == EnrolmentState.FAILED_AUTH:
                self.telemetry.error(
                    "enrolment.failed_auth",
                    component="server.enrolment",
                    error_code=last_error,
                    details={"terminal": True, "retry": False},
                )
            elif state == EnrolmentState.FAILED_TRANSIENT:
                self.telemetry.warn(
                    "enrolment.failed_transient",
                    component="server.enrolment",
                    error_code=last_error,
                    details={"attempts": self._status.attempts},
                )
            elif state == EnrolmentState.FAILED:
                self.telemetry.error(
                    "enrolment.failed",
                    component="server.enrolment",
                    error_code=last_error,
                    details={
                        "terminal": True,
                        "retry": "slow_schedule",
                        "transient_failures": self._transient_failures,
                    },
                )

    async def _wait_or_stop(self, stop: asyncio.Event, delay: float) -> None:
        """Wait ``delay`` seconds or until ``stop`` is set."""
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.0, delay))
        except TimeoutError:
            pass

    def _next_backoff_delay(self) -> float:
        delay = enrolment_backoff_delay(
            max(0, self._transient_failures - 1),
            initial_s=self._retry_base_s,
            cap_s=self._retry_cap_s,
        )
        if self._jitter:
            delay += random.uniform(0, ENROLMENT_JITTER_MAX_S)
        return delay

    # ------------------------------------------------------------------
    def _set_transient_failure(self, code: str, message: str) -> None:
        """Record one transient failure.

        Below ``MAX_TRANSIENT_ATTEMPTS`` consecutive failures the state
        is FAILED_TRANSIENT (fast backoff continues). At the Nth
        failure the state becomes FAILED — terminal for the fast-retry
        cycle: the exact server reason is kept verbatim, ``next_retry_at``
        names the slow-schedule retry, and the supervisor only retries
        every ``FAILED_SLOW_RETRY_S`` from then on.
        """
        self._transient_failures += 1
        if self._transient_failures >= MAX_TRANSIENT_ATTEMPTS:
            self._set_state(
                EnrolmentState.FAILED,
                last_error=code,
                last_error_message=message[:200],
            )
            self._status.next_retry_at = (datetime.now(UTC) + timedelta(seconds=self._slow_retry_s)).isoformat()
            logger.error(
                "[ENROL] {} consecutive transient failures — terminal for "
                "this retry cycle ({}: {}); slow retry every {:.0f}s",
                self._transient_failures,
                code,
                message[:120],
                self._slow_retry_s,
            )
            return
        self._set_state(
            EnrolmentState.FAILED_TRANSIENT,
            last_error=code,
            last_error_message=message[:200],
        )
        logger.warning(
            "[ENROL] enrolment failed ({}: {}) — retrying with backoff ({}/{})",
            code,
            message[:120],
            self._transient_failures,
            MAX_TRANSIENT_ATTEMPTS,
        )

    def _classify_failure(self, exc: BaseException, step: str) -> bool:
        """Record a failed enrolment step. Returns False (never enrolled).

        Fatal auth (401/403, including a malformed 401/403 response —
        fail closed, §3.6) → FAILED_AUTH, terminal for this key.
        Anything else retryable → FAILED_TRANSIENT, or FAILED once
        MAX_TRANSIENT_ATTEMPTS consecutive transient failures accrue.
        """
        if isinstance(exc, ServerError):
            code = exc.code
            if exc.is_fatal_auth or exc.http_status in (401, 403):
                self._set_state(
                    EnrolmentState.FAILED_AUTH,
                    last_error=code.value,
                    last_error_message=(exc.message or "")[:200],
                )
                logger.error(
                    "[ENROL] {} failed: {} — terminal for this key, sync stopped, no retry (§3.1)",
                    step,
                    code.value,
                )
                return False
            self._set_transient_failure(code.value, exc.message or "")
            return False
        self._set_transient_failure("unexpected_error", type(exc).__name__)
        return False

    def _store_validate_result(self, result: ValidateKeyResult) -> None:
        """Store the server-resolved subscription/entitlements (§3.1).

        Same shape the GUI refresh action stores, so the Account &
        Subscription screen reads one source of truth. Never key
        material — only server-resolved identity + entitlements.
        """
        self._ctx.validate_key_result = {
            "valid": True,
            "user_id": result.user_id,
            "subscription": dict(result.subscription or {}),
            "entitlements": asdict(result.entitlements),
            "validated_at": datetime.now(UTC).isoformat(),
        }
        self._entitlements_refreshed_at = time.monotonic()

    async def enrol_once(self) -> bool:
        """One enrolment attempt: validate-key → register-device.

        Returns True when the device is REGISTERED. Never raises for
        a server-side failure — the state machine records it.
        """
        if not self.is_configured:
            self._set_state(EnrolmentState.NOT_CONFIGURED)
            return False
        stored_token = self._ctx.settings.server_token or ""
        if stored_token and not is_valid_device_key(stored_token):
            # A malformed stored key must never reach the server: the
            # auth gate would answer key_invalid and TERMINAL-fail the
            # device for a string that was never a device key. Refuse
            # locally, log once per distinct value, keep the machine
            # in NOT_CONFIGURED (un-attempted) so entering a valid key
            # in Settings recovers without any state surgery.
            sig = (len(stored_token), stored_token[:8])
            if sig != self._invalid_key_sig:
                self._invalid_key_sig = sig
                logger.error(
                    "[ENROL] stored server_token is not a valid device key "
                    "(expected nsek_ + 44 lowercase hex, got {} chars) — refusing "
                    "validate-key: no server contact, state stays NOT_CONFIGURED; "
                    "enter a valid key in Bridge Settings",
                    len(stored_token),
                )
            self._set_state(EnrolmentState.NOT_CONFIGURED)
            return False
        self._status.attempts += 1
        self._status.last_attempt_at = datetime.now(UTC).isoformat()
        self._set_state(EnrolmentState.VALIDATING)
        try:
            result = await self._rest.validate_key()
        except Exception as exc:  # noqa: BLE001 — enrolment must never crash the supervisor
            return self._classify_failure(exc, "validate-key")
        self._store_validate_result(result)
        try:
            await self._rest.register_device()
        except Exception as exc:  # noqa: BLE001 — enrolment must never crash the supervisor
            return self._classify_failure(exc, "register-device")
        self._transient_failures = 0
        self._set_state(EnrolmentState.REGISTERED)
        logger.info(
            "[ENROL] device enrolled (user_id={}, session_expires_at={})",
            self._rest.user_id,
            self.session_expires_at,
        )
        # §4.1: POST the action manifest once enrolled (unchanged-hash
        # no-op via the tracker). Best-effort: a manifest failure must
        # NOT un-enrol the device — the manifest is retried on the next
        # change / re-enrolment, and the WS channel also reports it.
        # It runs as a BACKGROUND task, not awaited here: a slow or hung
        # manifest POST (30 s read budget + retries) used to hold
        # enrolment completion hostage, and the supervisor's run() could
        # not park — on ubuntu-24.04-arm the POST stalled >15 s and the
        # enrolment test's teardown wait died on it. REGISTERED is
        # already set above, so nothing downstream waits on the POST.
        if self._manifest_task is None or self._manifest_task.done():
            self._manifest_task = asyncio.create_task(self._publish_manifest())
        return True

    def request_revalidation(self) -> bool:
        """Ask the supervisor to re-run enrolment (validate-key →
        register-device) from scratch.

        Called by the WS channel after repeated WS-handshake auth
        failures (HTTP 401/403) while REST validation still succeeds:
        the key is good, but the device session the WS expects is
        stale — re-registering is the recovery. Only honoured while
        REGISTERED (a revalidation of a failed/unconfigured device is
        the supervisor's own job); returns True when the supervisor
        was woken. The supervisor owns every enrol_once call, so this
        can never run concurrently with another attempt.
        """
        if self._status.state != EnrolmentState.REGISTERED:
            return False
        self._revalidate_event.set()
        logger.warning("[ENROL] revalidation requested (repeated WS auth failures) — re-enrolling")
        return True

    def request_entitlement_refresh(self, reason: str = "account_change") -> bool:
        """Ask the supervisor to re-resolve entitlements now.

        Called by the WS channel when the bound MT5 account first
        appears or switches: entitlements are resolved server-side
        against the bound account (e.g. the demo carve-out), so the
        enrol-time snapshot can be wrong from the moment the account
        binds. Only honoured while REGISTERED — before that, the
        enrolment attempt itself resolves fresh entitlements.
        Returns True when the supervisor was woken.
        """
        if self._status.state != EnrolmentState.REGISTERED:
            return False
        self._entitlement_refresh_event.set()
        logger.info("[ENROL] entitlement refresh requested ({})", reason)
        return True

    async def refresh_entitlements(self) -> bool:
        """Re-resolve entitlements via validate-key (§3.1), in place.

        No register-device: the device session is untouched, only the
        server-resolved subscription/entitlements snapshot updates
        (the command validator reads ``rest.entitlements`` live, so
        the new values authorize the very next command). Returns
        True on success. Failure policy (fail-closed, never widens):

        - fatal auth (401/403): entitlements cleared immediately and
          the key terminal-fails (FAILED_AUTH, §3.1 — no retry with
          the same key);
        - transient (5xx/429/transport): last known entitlements are
          kept only while younger than ``ENTITLEMENT_MAX_STALE_S``;
          past that bound they reset to the secure defaults until a
          refresh succeeds. The state stays REGISTERED so the
          periodic refresh keeps retrying.
        """
        previous = self._rest.entitlements
        try:
            result = await self._rest.validate_key()
        except Exception as exc:  # noqa: BLE001 — refresh must never crash the supervisor
            if isinstance(exc, ServerError) and (exc.is_fatal_auth or exc.http_status in (401, 403)):
                self._rest.entitlements = Entitlements()
                self._ctx.validate_key_result = None
                return self._classify_failure(exc, "validate-key (entitlement refresh)")
            refreshed_at = self._entitlements_refreshed_at
            age_s = None if refreshed_at is None else time.monotonic() - refreshed_at
            if age_s is None or age_s > self._entitlement_max_stale_s:
                self._rest.entitlements = Entitlements()
                logger.error(
                    "[ENROL] entitlement refresh failed ({}) and cached entitlements are {} — "
                    "reset to secure defaults until a refresh succeeds (fail-closed)",
                    type(exc).__name__,
                    "never refreshed" if age_s is None else f"{age_s:.0f}s old",
                )
            else:
                logger.warning(
                    "[ENROL] entitlement refresh failed ({}) — keeping last known entitlements "
                    "({:.0f}s old, fail-closed bound {:.0f}s)",
                    type(exc).__name__,
                    age_s,
                    self._entitlement_max_stale_s,
                )
            return False
        self._store_validate_result(result)
        if result.entitlements != previous:
            logger.info(
                "[ENROL] entitlements refreshed: auto_trade {} → {}, position_manager {} → {}",
                previous.auto_trade,
                result.entitlements.auto_trade,
                previous.position_manager,
                result.entitlements.position_manager,
            )
        return True

    async def _publish_manifest(self) -> None:
        """POST the §4.1 manifest if its hash changed. Never raises."""
        try:
            manifest = build_manifest(
                self._ctx.get_or_create_device_id(),
                driver=getattr(self._ctx, "driver", None),
            )
            await self.manifest_tracker.send_via_rest(self._rest, manifest)
        except Exception as exc:  # noqa: BLE001 — manifest must never break enrolment
            logger.warning("[ENROL] manifest post failed ({}); will retry on next change", type(exc).__name__)

    async def wait_for_manifest(self) -> None:
        """Await the in-flight best-effort manifest POST, if any.

        Tests use this to assert on manifest delivery after enrol_once;
        production never needs it (the POST is fire-and-forget).
        """
        task = self._manifest_task
        if task is not None:
            await task

    async def _cancel_manifest_task(self) -> None:
        """Cancel a still-running best-effort manifest POST (shutdown).

        The POST must not outlive the supervisor: cancelling it keeps
        shutdown prompt and leaves no task pending at interpreter exit.
        """
        task = self._manifest_task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Re-enrolment notifications from the REST client (§3.2). The
    # client performs the register-device call itself (Phase 2); this
    # manager only mirrors the outcome into the state machine.
    # ------------------------------------------------------------------
    def note_reauth_start(self) -> None:
        """A 401 on a non-auth endpoint started a re-enrolment."""
        if self._status.state == EnrolmentState.REGISTERED:
            self._set_state(EnrolmentState.VALIDATING)
            logger.warning("[ENROL] 401 on a REST call — re-enrolling this device (§3.2)")

    def note_reauth_succeeded(self) -> None:
        """The re-enrolment's register-device succeeded."""
        self._transient_failures = 0
        self._set_state(EnrolmentState.REGISTERED)
        logger.info("[ENROL] re-enrolment succeeded — device registered again")
        # The §3.2 recovery path registers the device WITHOUT running
        # validate-key, so the cached user_id / subscription /
        # entitlements stayed empty and the Account & Subscription
        # screen read "Not validated yet" forever after a mid-session
        # 401 recovery (observed 2026-11-21). Refresh the validation
        # cache now — best-effort: a failure here is surfaced by the
        # next manual refresh, never breaks the recovery.
        asyncio.get_running_loop().create_task(self._refresh_validation_cache())

    async def _refresh_validation_cache(self) -> None:
        """Run validate-key once after a re-auth so the GUI's cached
        entitlements match the freshly-registered state."""
        try:
            result = await self._rest.validate_key()
            self._store_validate_result(result)
            logger.info(
                "[ENROL] post-reauth validate-key OK — entitlements cached (user={})",
                result.user_id,
            )
        except Exception as exc:  # noqa: BLE001 — cache refresh is best-effort
            logger.warning("[ENROL] post-reauth validate-key failed: {}", type(exc).__name__)

    def note_reauth_failed(self, exc: ServerError) -> None:
        """The re-enrolment's register-device failed."""
        self._classify_failure(exc, "register-device (re-enrolment)")

    # ------------------------------------------------------------------
    def reset_for_new_key(self) -> None:
        """A new API key was configured (Settings) — forget the old
        key's terminal state and re-enrol from scratch.

        Picks up the rotated key on the REST client (the client was
        built with the old key) and clears the stored validate-key
        snapshot, which belongs to the old key. Then relaunches the
        supervisor loop: ``run()`` returned when the OLD key terminal-
        failed (FAILED_AUTH exits the loop), so without a relaunch the
        freshly entered key sat in NOT_CONFIGURED with ``attempts == 0``
        until a full bridge restart (the 2026-11-29 GAP-3 — the
        "re-enrolling from scratch" log line used to promise an attempt
        that never came).
        """
        if hasattr(self._rest, "api_key"):
            self._rest.api_key = self._ctx.settings.server_token
        self._status.attempts = 0
        self._transient_failures = 0
        self._revalidate_event.clear()
        self._entitlement_refresh_event.clear()
        self._entitlements_refreshed_at = None
        self._ctx.validate_key_result = None
        # The old key's entitlements must not authorize anything under
        # the new key before it enrols (fail-closed).
        self._rest.entitlements = Entitlements()
        self._set_state(EnrolmentState.NOT_CONFIGURED)
        logger.info("[ENROL] new API key configured — re-enrolling from scratch")
        self._ensure_supervisor_running()

    def _ensure_supervisor_running(self) -> None:
        """Relaunch the supervisor loop when it has exited.

        Idempotent: a live loop keeps running (the NOT_CONFIGURED state
        transition above already wakes it via the state waiters). Only
        a finished task — run() returned on FAILED_AUTH for the old key
        — is replaced. No-op outside a running event loop (sync test
        construction) and when ``run()`` was never started (no stop
        event recorded): the app-level lifespan owns the first start.
        """
        if self._stop_event is None or self._supervisor_task is None:
            return
        if not self._supervisor_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover — sync construction context
            return
        self._supervisor_task = loop.create_task(self.run(self._stop_event))
        logger.info("[ENROL] supervisor loop relaunched for the new key")

    # ------------------------------------------------------------------
    def _register_state_waiter(self) -> asyncio.Event:
        waiter = asyncio.Event()
        self._state_waiters.add(waiter)
        return waiter

    async def _wait_state_change(
        self,
        stop: asyncio.Event,
        *,
        timeout: float | None = None,
        extra_event: asyncio.Event | tuple[asyncio.Event, ...] | None = None,
    ) -> str:
        """Sleep until the state changes, ``stop`` is set, one of the
        optional ``extra_event``\\ s fires, or ``timeout`` elapses
        (no polling).

        Returns what woke the wait: ``"state"``, ``"stop"``,
        ``"extra"``, or ``"timeout"``.
        """
        waiter = self._register_state_waiter()
        wait_task = asyncio.create_task(waiter.wait())
        stop_task = asyncio.create_task(stop.wait())
        tasks = {wait_task, stop_task}
        extra_tasks: set[asyncio.Task[bool]] = set()
        if extra_event is not None:
            events = extra_event if isinstance(extra_event, tuple) else (extra_event,)
            for event in events:
                extra_task = asyncio.create_task(event.wait())
                extra_tasks.add(extra_task)
                tasks.add(extra_task)
        try:
            done, _pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._state_waiters.discard(waiter)
        if stop_task in done:
            return "stop"
        if extra_tasks & done:
            return "extra"
        if wait_task in done:
            return "state"
        return "timeout"

    async def wait_until_registered(self, stop: asyncio.Event) -> bool:
        """Block until REGISTERED (True) or terminal / stop (False).

        Used by the WS channel gate (§5.1): the channel must not open
        until enrolment succeeded; while enrolment is still retrying
        this waits (woken by state events, not a 100 ms poll); on
        FAILED_AUTH or FAILED (terminal for the fast-retry cycle) the
        channel stays down with the reason exposed.
        """
        while True:
            state = self._status.state
            if state == EnrolmentState.REGISTERED:
                return True
            if state in TERMINAL_ENROLMENT_STATES:
                return False
            if stop.is_set():
                return False
            await self._wait_state_change(stop)

    async def run(self, stop: asyncio.Event) -> None:
        """Supervise enrolment until FAILED_AUTH or ``stop``.

        - Unconfigured → NOT_CONFIGURED, re-check every few seconds.
        - REGISTERED → park until the state moves (a re-auth
          notification, a new key, stop), a revalidation is requested
          (``request_revalidation`` — repeated WS-auth failures;
          re-runs enrol_once), an entitlement refresh is requested
          (``request_entitlement_refresh`` — account bind/switch), or
          the periodic entitlement-refresh interval elapses; the
          latter two re-run validate-key only.
        - VALIDATING → park, but never forever: if VALIDATING lasts
          longer than VALIDATING_STALE_S the supervisor drives an
          enrolment attempt itself, so a re-auth whose completion
          callback never fired cannot wedge the machine (the 2026-11-26
          "Validating forever" incident).
        - FAILED_TRANSIENT → back off (§5.4 schedule), then retry.
        - FAILED → wait the slow schedule (FAILED_SLOW_RETRY_S),
          reset the transient counter, then retry.
        - FAILED_AUTH → return (terminal for this key). The task ends;
          ``reset_for_new_key`` relaunches it for the next key.
        """
        self._stop_event = stop
        self._supervisor_task = asyncio.current_task()
        while not stop.is_set():
            if not self.is_configured:
                self._set_state(EnrolmentState.NOT_CONFIGURED)
                self._transient_failures = 0
                await self._wait_or_stop(stop, self._not_configured_poll_s)
                continue
            state = self._status.state
            if state == EnrolmentState.REGISTERED:
                # Park until the state moves, a revalidation or an
                # entitlement refresh is requested, or the periodic
                # entitlement-refresh interval elapses — woken by
                # events, the timeout is the refresh cadence (the
                # enrol-time entitlement snapshot goes stale when the
                # account binds or the plan changes; see module
                # docstring).
                woke = await self._wait_state_change(
                    stop,
                    timeout=self._entitlement_refresh_s,
                    extra_event=(self._revalidate_event, self._entitlement_refresh_event),
                )
                if stop.is_set():
                    continue
                if self._revalidate_event.is_set():
                    self._revalidate_event.clear()
                    self._entitlement_refresh_event.clear()
                    await self.enrol_once()
                elif woke in ("extra", "timeout"):
                    self._entitlement_refresh_event.clear()
                    await self.refresh_entitlements()
                continue
            if state == EnrolmentState.VALIDATING:
                # Park with a watchdog deadline: a VALIDATING that
                # outlives VALIDATING_STALE_S means the in-flight
                # attempt's completion never landed — drive one.
                since = self._validating_since
                if since is None:
                    self._validating_since = time.monotonic()
                    since = self._validating_since
                remaining = self._validating_stale_s - (time.monotonic() - since)
                if remaining <= 0:
                    logger.warning(
                        "[ENROL] VALIDATING for over {:.0f}s with no completion — "
                        "driving an enrolment attempt (stale-VALIDATING watchdog)",
                        self._validating_stale_s,
                    )
                    await self.enrol_once()
                    continue
                await self._wait_state_change(stop, timeout=remaining)
                continue
            if state == EnrolmentState.FAILED_AUTH:
                # Terminal for this key — fall through to the manifest
                # cleanup below instead of returning directly.
                break
            if state == EnrolmentState.FAILED:
                # Terminal for the fast-retry cycle, but the slow
                # schedule keeps trying: wait it out, reset the
                # transient counter, then fall through to enrol_once.
                self._status.next_retry_at = (datetime.now(UTC) + timedelta(seconds=self._slow_retry_s)).isoformat()
                await self._wait_or_stop(stop, self._slow_retry_s)
                if stop.is_set() or not self.is_configured:
                    continue
                self._transient_failures = 0
            if state == EnrolmentState.FAILED_TRANSIENT:
                delay = self._next_backoff_delay()
                self.backoff_delays.append(delay)
                self._status.next_retry_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                await self._wait_or_stop(stop, delay)
                if stop.is_set() or not self.is_configured:
                    continue
            await self.enrol_once()
        # Supervisor exiting (stop set, or FAILED_AUTH): a best-effort
        # manifest POST must not keep running past shutdown.
        await self._cancel_manifest_task()
