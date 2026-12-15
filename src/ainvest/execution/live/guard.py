"""Production-shaped LiveGuard for the v1 live pipeline (P07-T4, partial).

Installed into :func:`ainvest.runtime.start_runtime` as the only way a live
write port is built. It re-checks, at startup and again under a lock right
before the single delegated broker call:

* the live settings are enabled and complete (budget, allowlist, registry);
* the passkey registry loads and holds at least ``min_passkeys`` credentials;
* an arm file in the state directory names *today's* trading day (arming
  expires every day and after nothing else; a restart re-reads it);
* no ``KILL_SWITCH`` file is present (checked again immediately before submit);
* the order: ``webauthn+live`` APPROVED event bound to the proposal hash,
  LIMIT + DAY, allowlisted symbol, regular session, per-order and daily
  notional caps and the daily order count.

Cancellation is refused outright in v1 (P07-T5 is not implemented).

Not covered yet, and therefore *not* a production go-live: Gate 1-4 release
attestations, signed risk configuration, authenticated startup confirmation
(P08-T14), and the Robinhood write client (P07-T0): rh-mcp keeps every order
tool denied, so no real write port exists to guard.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock

from ainvest.approval.order_hash import verify_order_hash
from ainvest.approval.passkey import PasskeyVerificationError, load_passkey_registry
from ainvest.execution.broker import BrokerSubmitRequest, BrokerSubmitResult
from ainvest.execution.live.ledger import LiveLedger
from ainvest.execution.live.settings import ARM_FILE, KILL_SWITCH_FILE, LiveSettings
from ainvest.runtime import (
    LiveCancelDelegate,
    LiveGateContext,
    LiveSubmitDelegate,
    RuntimeStartupError,
    RuntimeStartupErrorCode,
)
from ainvest.schemas.approval import ApprovalEventOutcome, ApprovalMethod, ApprovalScope
from ainvest.schemas.broker import CancelCommand, CancelResult
from ainvest.schemas.common import ensure_utc
from ainvest.schemas.orders import OrderType, TimeInForce
from ainvest.schemas.portfolio import AccountScope

type Clock = Callable[[], datetime]
type TradingDay = Callable[[datetime], date]
type SessionOpen = Callable[[datetime], bool]


class LiveGuardRefusal(RuntimeStartupError):
    """A live gate is closed. ``reason`` is a stable machine code."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"live gate closed: {reason}", code=RuntimeStartupErrorCode.LIVE_GUARD_REJECTED
        )
        self.reason = reason


class PasskeyLiveGuard:
    """Fail-closed guard; every gate is re-read on every call."""

    def __init__(
        self,
        *,
        settings: LiveSettings,
        state_dir: Path,
        ledger: LiveLedger,
        clock: Clock,
        trading_day: TradingDay,
        session_open: SessionOpen,
    ) -> None:
        self._settings = settings
        self._state_dir = state_dir
        self._ledger = ledger
        self._clock = clock
        self._trading_day = trading_day
        self._session_open = session_open
        self._lock = Lock()

    # -- gates -------------------------------------------------------------

    def _standing_gates(self, now: datetime) -> None:
        settings = self._settings
        if not settings.enabled:
            raise LiveGuardRefusal("live_disabled")
        if settings.enablement_problems():
            raise LiveGuardRefusal("live_settings_incomplete")
        assert settings.passkey_registry is not None
        try:
            registry = load_passkey_registry(settings.passkey_registry)
        except PasskeyVerificationError:
            raise LiveGuardRefusal("passkey_registry_unusable") from None
        if len(registry.credentials) < settings.min_passkeys:
            raise LiveGuardRefusal("too_few_passkeys")
        if (self._state_dir / KILL_SWITCH_FILE).exists():
            raise LiveGuardRefusal("kill_switch_active")
        arm = self._state_dir / ARM_FILE
        try:
            armed_day = arm.read_text(encoding="utf-8").strip()
        except OSError:
            raise LiveGuardRefusal("not_armed") from None
        if armed_day != self._trading_day(now).isoformat():
            raise LiveGuardRefusal("arm_expired")

    def _order_gates(self, request: BrokerSubmitRequest, now: datetime) -> None:
        proposal, approval = request.proposal, request.approval
        try:
            verify_order_hash(proposal)
        except ValueError:
            raise LiveGuardRefusal("order_hash_mismatch") from None
        if (
            approval.method is not ApprovalMethod.WEBAUTHN
            or approval.scope is not ApprovalScope.LIVE
            or approval.outcome is not ApprovalEventOutcome.APPROVED
        ):
            raise LiveGuardRefusal("approval_not_webauthn_live")
        if approval.order_hash != proposal.order_hash:
            raise LiveGuardRefusal("approval_hash_mismatch")
        if proposal.account_scope is not AccountScope.AGENTIC:
            raise LiveGuardRefusal("not_agentic_account")
        if (
            proposal.order_type is not OrderType.LIMIT
            or proposal.time_in_force is not TimeInForce.DAY
        ):
            raise LiveGuardRefusal("not_day_limit")
        if proposal.symbol.upper() not in self._settings.symbols:
            raise LiveGuardRefusal("symbol_not_allowlisted")
        if now >= ensure_utc(proposal.expires_at):
            raise LiveGuardRefusal("proposal_expired")
        if not self._session_open(now):
            raise LiveGuardRefusal("outside_regular_session")
        if proposal.maximum_notional > self._settings.max_order_notional:
            raise LiveGuardRefusal("order_notional_over_cap")
        # The ledger counts this order already (it is APPROVED/SUBMITTING), so
        # compare the total, not total + this one.
        count, used = self._ledger.budget_used(self._trading_day(now))
        if count > self._settings.max_orders_per_day:
            raise LiveGuardRefusal("daily_order_count_over_cap")
        if used > self._settings.max_daily_notional:
            raise LiveGuardRefusal("daily_notional_over_cap")
        if count == 0 or used <= Decimal("0"):
            # The order being submitted must already be recorded as APPROVED
            # or SUBMITTING; anything else did not come through the pipeline.
            raise LiveGuardRefusal("order_not_in_ledger")

    # -- LiveGuard protocol ------------------------------------------------

    def authorize_startup(self, *, context: LiveGateContext) -> None:
        del context
        self._standing_gates(ensure_utc(self._clock()))

    def preflight(self, request: BrokerSubmitRequest) -> None:
        """Run every gate without a broker call; raises :class:`LiveGuardRefusal`."""
        with self._lock:
            now = ensure_utc(self._clock())
            self._standing_gates(now)
            self._order_gates(request, now)

    def submit(
        self,
        *,
        context: LiveGateContext,
        request: BrokerSubmitRequest,
        delegate: LiveSubmitDelegate,
    ) -> BrokerSubmitResult:
        del context
        with self._lock:
            now = ensure_utc(self._clock())
            self._standing_gates(now)
            self._order_gates(request, now)
            return delegate(request)

    def cancel(
        self,
        *,
        context: LiveGateContext,
        command: CancelCommand,
        delegate: LiveCancelDelegate,
    ) -> CancelResult:
        del context, command, delegate
        raise LiveGuardRefusal("cancel_not_implemented")


__all__ = ["LiveGuardRefusal", "PasskeyLiveGuard"]
