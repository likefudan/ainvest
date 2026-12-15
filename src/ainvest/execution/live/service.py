"""The v1 live order pipeline: propose -> owner approval -> fresh risk -> submit.

Fully automatic except the approval step, which is a swappable
:class:`~ainvest.approval.live_policy.LiveApprovalPolicy` (v1: the owner signs
each order with a passkey). Two entry points, both safe to call repeatedly
from a scheduler:

* :meth:`LiveOrderService.propose` records a risk-approved proposal and opens
  its approval (``APPROVAL_PENDING``).
* :meth:`LiveOrderService.advance` polls open approvals; an approved order is
  claimed once, re-checked against fresh account state by the injected
  pre-trade check, then submitted through the guarded write port exactly
  once. An unknown submit outcome goes to ``MANUAL_REVIEW`` and is never
  retried (P07-T1/T2). Fill monitoring (P07-T3) is not part of this module.

Nothing here can enable live trading: the write port comes from
``start_runtime`` with :class:`~ainvest.execution.live.guard.PasskeyLiveGuard`,
and production Live startup stays refused in ``ainvest.runtime``.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from ainvest.approval.live_policy import (
    ApprovalPollState,
    ApprovalTicket,
    LiveApprovalPolicy,
)
from ainvest.approval.mandate import evaluate_mandate
from ainvest.approval.order_hash import parse_order_proposal, verify_order_hash
from ainvest.execution.broker import (
    BrokerSubmitOutcome,
    BrokerSubmitRequest,
    BrokerWritePort,
)
from ainvest.execution.live.ledger import LiveLedger, LiveOrderRecord
from ainvest.execution.live.settings import LiveSettings
from ainvest.execution.state_machine import OrderLifecycleState as S
from ainvest.runtime import RuntimeStartupError
from ainvest.schemas.approval import ApprovalEvent, ApprovalEventOutcome
from ainvest.schemas.common import ensure_utc
from ainvest.schemas.orders import OrderProposal
from ainvest.schemas.portfolio import AccountScope

type Clock = Callable[[], datetime]
type TradingDay = Callable[[datetime], date]
type Alert = Callable[[str, Mapping[str, str]], None]
type Preflight = Callable[[BrokerSubmitRequest], None]


@dataclass(frozen=True, slots=True)
class PretradeResult:
    approved: bool
    risk_decision_id: str
    reason: str | None = None


class LivePretradeCheck(Protocol):
    """Reload quote/buying power/positions/open orders and run full risk again."""

    def __call__(
        self, proposal: OrderProposal, *, now: datetime, client_order_id: str
    ) -> PretradeResult: ...


class LivePipelineError(RuntimeError):
    pass


def _no_alert(_: str, __: Mapping[str, str]) -> None:
    return None


class LiveOrderService:
    def __init__(
        self,
        *,
        settings: LiveSettings,
        ledger: LiveLedger,
        policy: LiveApprovalPolicy,
        pretrade: LivePretradeCheck,
        write_port: BrokerWritePort | None,
        clock: Clock,
        trading_day: TradingDay,
        preflight: Preflight | None = None,
        alert: Alert = _no_alert,
    ) -> None:
        self._settings = settings
        self._ledger = ledger
        self._policy = policy
        self._pretrade = pretrade
        self._write_port = write_port
        self._clock = clock
        self._trading_day = trading_day
        self._preflight = preflight
        self._alert = alert

    def _now(self) -> datetime:
        return ensure_utc(self._clock())

    # -- propose -------------------------------------------------------------

    def propose(
        self, proposal: OrderProposal, *, context: Mapping[str, str] | None = None
    ) -> LiveOrderRecord:
        """Record ``proposal`` and open its approval. Idempotent per proposal."""
        if not self._settings.enabled:
            raise LivePipelineError("live pipeline is disabled")
        verify_order_hash(proposal)
        if proposal.account_scope is not AccountScope.AGENTIC:
            raise LivePipelineError("live proposals must target the agentic account")
        existing = self._ledger.for_proposal(proposal.proposal_id)
        if existing is not None:
            return existing
        now = self._now()
        day = self._trading_day(now)
        shadow = None
        if self._settings.shadow_mandate is not None:
            _, used = self._ledger.budget_used(day)
            shadow = evaluate_mandate(
                self._settings.shadow_mandate,
                proposal,
                now=now,
                approved_notional_today=used,
            ).as_record()
        ticket = self._policy.open(proposal, now=now, context=dict(context or {}))
        record = LiveOrderRecord(
            request_id=ticket.request_id,
            trading_day=day,
            state=S.APPROVAL_PENDING,
            proposal=proposal.model_dump(mode="json"),
            request=dict(ticket.request),
            policy=ticket.policy,
            issued_at=ticket.issued_at,
            approval_expires_at=ticket.expires_at,
            client_order_id=f"ainv-{ticket.request_id}-{secrets.token_hex(4)}",
            shadow_mandate=shadow,
        )
        record.history.append({"to": S.APPROVAL_PENDING.value, "at": now.isoformat()})
        self._ledger.create(record)
        self._alert(
            "live_approval_requested",
            {
                "request_id": record.request_id,
                "symbol": proposal.symbol,
                "side": proposal.side.value,
                "quantity": str(proposal.quantity),
                "limit_price": str(proposal.limit_price),
                "expires_at": ticket.expires_at.isoformat(),
            },
        )
        return record

    # -- advance -------------------------------------------------------------

    def advance(self) -> list[LiveOrderRecord]:
        """Move every open record as far as it can go now."""
        touched: list[LiveOrderRecord] = []
        for record in list(self._ledger.records()):
            before = record.state
            if record.state is S.APPROVAL_PENDING:
                self._poll(record)
            if record.state is S.APPROVED:
                self._execute(record)
            elif record.state is S.SUBMITTING:
                # Found after a crash between "SUBMITTING" and the outcome:
                # the broker may have the order. Never submit again.
                self._unknown(record, "found in SUBMITTING after restart")
            if record.state is not before:
                touched.append(record)
        return touched

    def _proposal(self, record: LiveOrderRecord) -> OrderProposal:
        return parse_order_proposal(dict(record.proposal))

    def _ticket(self, record: LiveOrderRecord) -> ApprovalTicket:
        return ApprovalTicket(
            policy=record.policy,
            request_id=record.request_id,
            request=record.request,
            issued_at=ensure_utc(record.issued_at),
            expires_at=ensure_utc(record.approval_expires_at),
        )

    def _poll(self, record: LiveOrderRecord) -> None:
        if record.policy != self._policy.name:
            self._fail_pending(record, S.APPROVAL_REJECTED, "approval policy changed")
            return
        now = self._now()
        proposal = self._proposal(record)
        poll = self._policy.poll(
            proposal,
            self._ticket(record),
            now=now,
            used_counters=self._ledger.used_counters(),
            event_id=f"apv_{record.request_id}",
        )
        if poll.state is ApprovalPollState.PENDING:
            return
        if poll.credential_id is not None and poll.new_sign_count is not None:
            self._ledger.record_counter(poll.credential_id, poll.new_sign_count)
        if poll.state is ApprovalPollState.EXPIRED:
            self._fail_pending(record, S.APPROVAL_EXPIRED, poll.detail or "expired")
            return
        if poll.state is ApprovalPollState.INVALID:
            self._fail_pending(record, S.APPROVAL_REJECTED, f"invalid decision: {poll.detail}")
            self._alert("live_approval_invalid", {"request_id": record.request_id})
            return
        event = poll.event
        assert event is not None
        record.approval_event = event.model_dump(mode="json")
        record.assertion_digest = poll.assertion_digest
        if poll.state is ApprovalPollState.REJECTED:
            record.move(S.APPROVAL_REJECTED, at=now, note="owner rejected")
            self._ledger.save(record)
            return
        _require_live_approval(event, proposal)
        record.move(S.APPROVED, at=now)
        self._ledger.save(record)

    def _fail_pending(self, record: LiveOrderRecord, target: S, note: str) -> None:
        record.move(target, at=self._now(), note=note)
        self._ledger.save(record)

    def _execute(self, record: LiveOrderRecord) -> None:
        proposal = self._proposal(record)
        assert record.approval_event is not None
        event = ApprovalEvent.model_validate(record.approval_event)
        _require_live_approval(event, proposal)
        now = self._now()
        if now >= ensure_utc(proposal.expires_at):
            record.move(S.PRE_TRADE_REJECTED, at=now, note="proposal expired before submit")
            self._ledger.save(record)
            return
        if self._write_port is None:
            # Pipeline running without a live write port (the only state that
            # exists today): stop before any broker call.
            record.move(S.PRE_TRADE_REJECTED, at=now, note="no live write port")
            self._ledger.save(record)
            return
        pretrade = self._pretrade(proposal, now=now, client_order_id=record.client_order_id)
        record.pretrade = {
            "approved": pretrade.approved,
            "risk_decision_id": pretrade.risk_decision_id,
            "reason": pretrade.reason,
            "at": now.isoformat(),
        }
        if not pretrade.approved:
            record.move(S.PRE_TRADE_REJECTED, at=now, note=pretrade.reason or "pre-trade rejected")
            self._ledger.save(record)
            return
        submit_request = BrokerSubmitRequest(
            proposal=proposal, approval=event, client_order_id=record.client_order_id
        )
        if self._preflight is not None:
            try:
                self._preflight(submit_request)
            except RuntimeStartupError as exc:
                record.move(S.PRE_TRADE_REJECTED, at=now, note=f"live gate closed: {exc}")
                self._ledger.save(record)
                return
        # Single use of the approval: SUBMITTING is durable before the call.
        record.move(S.SUBMITTING, at=now)
        self._ledger.save(record)
        try:
            result = self._write_port.submit(submit_request)
        except Exception as exc:
            # Includes guard refusals raised before the broker call. Those are
            # safe, but they cannot be told apart from a lost reply without
            # reconciliation, so they take the same conservative path.
            self._unknown(record, f"submit raised {type(exc).__name__}")
            return
        at = self._now()
        if result.outcome is BrokerSubmitOutcome.ACCEPTED:
            assert result.broker_order is not None
            record.broker_order_id = result.broker_order.broker_order_id
            record.move(S.SUBMITTED, at=at)
            self._ledger.save(record)
            self._alert(
                "live_order_submitted",
                {"request_id": record.request_id, "symbol": proposal.symbol},
            )
        elif result.outcome is BrokerSubmitOutcome.REJECTED:
            record.move(S.SUBMITTED, at=at, note="confirmed rejection")
            record.move(S.REJECTED, at=at, note=result.reason_code)
            self._ledger.save(record)
        else:
            self._unknown(record, f"submit outcome unknown: {result.reason_code}")

    def _unknown(self, record: LiveOrderRecord, note: str) -> None:
        now = self._now()
        record.move(S.SUBMIT_UNKNOWN, at=now, note=note)
        self._ledger.save(record)
        # P07-T2 automatic reconciliation by client order id is not built yet;
        # until it is, every unknown outcome goes straight to a human.
        record.move(S.RECONCILING, at=now)
        record.move(S.MANUAL_REVIEW, at=now, note=note)
        self._ledger.save(record)
        self._alert(
            "live_order_manual_review",
            {"request_id": record.request_id, "client_order_id": record.client_order_id},
        )


def _require_live_approval(event: ApprovalEvent, proposal: OrderProposal) -> None:
    if (
        event.method.value != "webauthn"
        or event.scope.value != "live"
        or event.outcome is not ApprovalEventOutcome.APPROVED
        or event.proposal_id != proposal.proposal_id
        or event.order_hash != proposal.order_hash
    ):
        raise LivePipelineError("approval is not a webauthn+live approval of this proposal")


def notional_left(settings: LiveSettings, ledger: LiveLedger, day: date) -> Decimal:
    _, used = ledger.budget_used(day)
    return max(Decimal("0"), settings.max_daily_notional - used)


__all__ = [
    "LiveOrderService",
    "LivePipelineError",
    "LivePretradeCheck",
    "PretradeResult",
    "notional_left",
]
