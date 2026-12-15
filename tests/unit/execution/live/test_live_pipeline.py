"""v1 live order pipeline: real WebAuthn assertions, fake broker, no network.

Every test here is a live-safety gate: a forged, tampered, replayed, stale or
unverified decision must never reach the write port, and an approved order
must reach it exactly once.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ainvest.approval.live_policy import PasskeyPerOrderPolicy
from ainvest.approval.order_hash import attach_order_hash
from ainvest.approval.passkey import (
    LIVE_ORDER_APPROVAL_FORMAT,
    PasskeyErrorCode,
    PasskeyVerificationError,
    challenge_for,
    load_passkey_registry,
    verify_live_order_decision,
)
from ainvest.config import AinvestEnv, Settings, TradingMode
from ainvest.config.errors import ApprovalMethod, ApprovalScope
from ainvest.config.settings import WebAuthnSettings
from ainvest.execution.broker import (
    BrokerSubmitOutcome,
    BrokerSubmitRequest,
    BrokerSubmitResult,
    BrokerUnknownOutcomeError,
)
from ainvest.execution.live import (
    LiveLedger,
    LiveOrderService,
    LiveSettings,
    LiveSettingsError,
    PasskeyLiveGuard,
    PretradeResult,
)
from ainvest.execution.live.settings import ARM_FILE, KILL_SWITCH_FILE
from ainvest.execution.state_machine import OrderLifecycleState as S
from ainvest.runtime import start_runtime
from ainvest.schemas.broker import BrokerOrder, CancelCommand, CancelResult
from ainvest.schemas.orders import OrderProposal, order_proposal_example

pytestmark = [pytest.mark.unit, pytest.mark.live_safety]

RP_ID = "trading.llmat.dev"
ORIGIN = "https://trading.llmat.dev"
OPEN = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)  # 10:00 ET, regular session


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass
class Authenticator:
    """A software passkey producing real ES256 WebAuthn assertions."""

    name: str
    credential_id: str
    key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    counter: int = 0

    def registry_entry(self) -> dict[str, str]:
        spki = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        return {
            "credential_id": self.credential_id,
            "name": self.name,
            "public_key_spki": base64.b64encode(spki).decode("ascii"),
        }

    def sign(
        self,
        request: Mapping[str, Any],
        decision: str,
        *,
        origin: str = ORIGIN,
        rp_id: str = RP_ID,
        flags: int = 0x05,
        counter_step: int = 1,
        challenge: bytes | None = None,
    ) -> dict[str, Any]:
        self.counter += counter_step
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([flags])
            + self.counter.to_bytes(4, "big")
        )
        client_data = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": _b64url(challenge or challenge_for(request, decision)),  # type: ignore[arg-type]
                "origin": origin,
                "crossOrigin": False,
            }
        ).encode()
        signature = self.key.sign(
            auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        return {
            "format": LIVE_ORDER_APPROVAL_FORMAT,
            "request_id": request["request_id"],
            "decision": decision,
            "request": dict(request),
            "assertion": {
                "credential_id": self.credential_id,
                "authenticator_data": _b64url(auth_data),
                "client_data_json": _b64url(client_data),
                "signature": _b64url(signature),
            },
        }


class FakeRelay:
    """Untrusted site stand-in: stores requests, returns whatever decision it holds."""

    def __init__(self) -> None:
        self.published: dict[str, dict[str, Any]] = {}
        self.decisions: dict[str, dict[str, Any]] = {}

    def publish(self, request: Mapping[str, Any]) -> None:
        self.published[str(request["request_id"])] = dict(request)

    def fetch_decision(self, request_id: str) -> Mapping[str, Any] | None:
        return self.decisions.get(request_id)


class FakeBroker:
    def __init__(self, *, outcome: str = "accept") -> None:
        self.calls: list[BrokerSubmitRequest] = []
        self.outcome = outcome

    def submit(self, request: BrokerSubmitRequest) -> BrokerSubmitResult:
        self.calls.append(request)
        if self.outcome == "unknown":
            raise BrokerUnknownOutcomeError(
                "timeout",
                reason_code="TIMEOUT",
                operation="submit",
                idempotency_key=request.client_order_id,
            )
        if self.outcome == "reject":
            return BrokerSubmitResult(
                outcome=BrokerSubmitOutcome.REJECTED,
                client_order_id=request.client_order_id,
                observed_at=OPEN,
                reason_code="INSUFFICIENT_BUYING_POWER",
            )
        order = BrokerOrder.model_validate(
            {
                "broker_order_id": "rh_order_0001",
                "client_order_id": request.client_order_id,
                "proposal_id": request.proposal.proposal_id,
                "order_hash": request.proposal.order_hash,
                "account_scope": "agentic",
                "side": request.proposal.side.value,
                "status": "ACCEPTED",
                "submitted_at": OPEN.isoformat(),
                "updated_at": OPEN.isoformat(),
            }
        )
        return BrokerSubmitResult(
            outcome=BrokerSubmitOutcome.ACCEPTED,
            client_order_id=request.client_order_id,
            observed_at=OPEN,
            broker_order=order,
        )

    def cancel(self, command: CancelCommand) -> CancelResult:
        raise AssertionError("cancel is never called")


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Rig:
    tmp: Path
    clock: Clock
    owner: Authenticator
    backup: Authenticator
    relay: FakeRelay
    broker: FakeBroker
    ledger: LiveLedger
    settings: LiveSettings
    pretrade_ok: bool = True
    pretrade_calls: int = 0

    def service(self, *, with_runtime: bool = True) -> LiveOrderService:
        registry = load_passkey_registry(self.settings.passkey_registry)  # type: ignore[arg-type]
        guard = PasskeyLiveGuard(
            settings=self.settings,
            state_dir=self.tmp,
            ledger=self.ledger,
            clock=self.clock,
            trading_day=_trading_day,
            session_open=_session_open,
        )
        write_port = None
        if with_runtime:
            runtime = start_runtime(
                _runtime_settings(),
                live_guard=guard,
                live_write_factory=lambda: self.broker,
            )
            write_port = runtime.broker_write

        def pretrade(
            proposal: OrderProposal, *, now: datetime, client_order_id: str
        ) -> PretradeResult:
            del proposal, now, client_order_id
            self.pretrade_calls += 1
            return PretradeResult(
                approved=self.pretrade_ok,
                risk_decision_id="risk_pretrade0001",
                reason=None if self.pretrade_ok else "price drift",
            )

        return LiveOrderService(
            settings=self.settings,
            ledger=self.ledger,
            policy=PasskeyPerOrderPolicy(registry=registry, relay=self.relay),
            pretrade=pretrade,
            write_port=write_port,
            clock=self.clock,
            trading_day=_trading_day,
            preflight=guard.preflight,
        )


def _trading_day(now: datetime) -> date:
    return (now - timedelta(hours=5)).date()


def _session_open(now: datetime) -> bool:
    minutes = (now.hour - 5) * 60 + now.minute
    return now.weekday() < 5 and 9 * 60 + 30 <= minutes < 16 * 60


def _runtime_settings() -> Settings:
    return Settings(
        trading_mode=TradingMode.LIVE,
        live_trading_enabled=True,
        webauthn=WebAuthnSettings(
            origin=ORIGIN,
            rp_id=RP_ID,
            credential_ids=("primary", "recovery"),
            approval_method=ApprovalMethod.WEBAUTHN,
            approval_scope=ApprovalScope.LIVE,
            bootstrap_closed=True,
        ),
    )


def _proposal(proposal_id: str = "ordp_01HZYLIVE00001", **updates: Any) -> OrderProposal:
    payload = {
        **order_proposal_example(),
        "proposal_id": proposal_id,
        "created_at": "2026-12-16T14:59:00Z",
        "expires_at": "2026-12-16T20:00:00Z",
        **updates,
    }
    return OrderProposal.model_validate(attach_order_hash(payload))


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    owner = Authenticator("likefudan", "b3duZXJfY3JlZA")
    backup = Authenticator("recovery", "YmFja3VwX2NyZWQ")
    registry_path = tmp_path / "live-passkeys.json"
    registry_path.write_text(
        json.dumps(
            {
                "rp_id": RP_ID,
                "origin": ORIGIN,
                "passkeys": [owner.registry_entry(), backup.registry_entry()],
            }
        )
    )
    settings = LiveSettings.from_mapping(
        {
            "enabled": True,
            "passkey_registry": str(registry_path),
            "symbols": ["AAPL"],
            "max_order_notional": "500",
            "max_daily_notional": "1000",
            "max_orders_per_day": 2,
        }
    )
    (tmp_path / ARM_FILE).write_text("2026-12-16")
    return Rig(
        tmp=tmp_path,
        clock=Clock(OPEN),
        owner=owner,
        backup=backup,
        relay=FakeRelay(),
        broker=FakeBroker(),
        ledger=LiveLedger(tmp_path),
        settings=settings,
    )


def _propose(rig: Rig, service: LiveOrderService, **kw: Any) -> str:
    record = service.propose(_proposal(**kw), context={"research": "SMA 20/50 crossed up"})
    return record.request_id


# ---------------------------------------------------------------------------
# Happy path and single use
# ---------------------------------------------------------------------------


def test_approved_order_is_submitted_exactly_once(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    assert rig.ledger.load(rid).state is S.APPROVAL_PENDING
    assert rid in rig.relay.published

    assert service.advance() == []  # nothing signed yet
    assert rig.broker.calls == []

    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "approve")
    service.advance()
    record = rig.ledger.load(rid)
    assert record.state is S.SUBMITTED
    assert record.broker_order_id == "rh_order_0001"
    assert record.approval_event is not None
    assert record.approval_event["method"] == "webauthn"
    assert record.approval_event["scope"] == "live"
    assert record.approval_event["approver_identity"] == "passkey:likefudan"
    assert len(rig.broker.calls) == 1
    assert rig.pretrade_calls == 1
    assert rig.ledger.used_counters() == {rig.owner.credential_id: frozenset({1})}

    service.advance()
    service.propose(_proposal())  # same proposal again: idempotent
    assert len(rig.broker.calls) == 1


def test_owner_rejection_never_submits(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "reject")
    service.advance()
    assert rig.ledger.load(rid).state is S.APPROVAL_REJECTED
    assert rig.broker.calls == []


def test_no_decision_before_expiry_expires(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    rig.clock.now = OPEN + timedelta(minutes=31)
    service.advance()
    assert rig.ledger.load(rid).state is S.APPROVAL_EXPIRED
    # A signature that arrives late is ignored: the record is terminal.
    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "approve")
    service.advance()
    assert rig.broker.calls == []


# ---------------------------------------------------------------------------
# Forged / tampered / replayed decisions
# ---------------------------------------------------------------------------


def _assert_invalid(rig: Rig, service: LiveOrderService, rid: str) -> None:
    service.advance()
    record = rig.ledger.load(rid)
    assert record.state is S.APPROVAL_REJECTED
    assert record.detail is not None and record.detail.startswith("invalid decision")
    assert rig.broker.calls == []


def test_site_showing_a_different_quantity_is_refused(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    shown = json.loads(json.dumps(rig.relay.published[rid]))
    shown["order"]["quantity"] = "20"
    document = rig.owner.sign(shown, "approve")
    rig.relay.decisions[rid] = document
    _assert_invalid(rig, service, rid)


def test_signature_over_a_tampered_request_without_echo_is_refused(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    shown = json.loads(json.dumps(rig.relay.published[rid]))
    shown["order"]["limit_price"] = "1.00"
    document = rig.owner.sign(shown, "approve")
    del document["request"]  # the site hides what it showed
    rig.relay.decisions[rid] = document
    _assert_invalid(rig, service, rid)


def test_reject_signature_relabelled_as_approve_is_refused(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    document = rig.owner.sign(rig.relay.published[rid], "reject")
    document["decision"] = "approve"
    rig.relay.decisions[rid] = document
    _assert_invalid(rig, service, rid)


def test_approval_replayed_onto_another_request_is_refused(rig: Rig) -> None:
    service = rig.service()
    first = _propose(rig, service)
    second = _propose(rig, service, proposal_id="ordp_01HZYLIVE00002")
    document = rig.owner.sign(rig.relay.published[first], "approve")
    document["request_id"] = second
    document["request"] = rig.relay.published[second]
    rig.relay.decisions[second] = document
    _assert_invalid(rig, service, second)


def test_unregistered_passkey_is_refused(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    stranger = Authenticator("stranger", rig.owner.credential_id)  # same id, other key
    rig.relay.decisions[rid] = stranger.sign(rig.relay.published[rid], "approve")
    _assert_invalid(rig, service, rid)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"flags": 0x01},  # user present, not verified
        {"origin": "https://evil.example"},
        {"rp_id": "evil.example"},
    ],
)
def test_unverified_or_foreign_assertion_is_refused(rig: Rig, kwargs: dict[str, Any]) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "approve", **kwargs)
    _assert_invalid(rig, service, rid)


def test_reused_signature_counter_is_refused(rig: Rig) -> None:
    rig.ledger.record_counter(rig.owner.credential_id, 1)
    service = rig.service()
    rid = _propose(rig, service)
    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "approve")  # counter 1
    _assert_invalid(rig, service, rid)


def test_approvals_signed_in_any_order_all_verify(rig: Rig) -> None:
    service = rig.service()
    first = _propose(rig, service, quantity="1", maximum_notional="214.50")
    second = _propose(
        rig, service, proposal_id="ordp_01HZYLIVE00002", quantity="1", maximum_notional="214.50"
    )
    # Signed second-then-first; verified in ledger order, whatever that is.
    rig.relay.decisions[second] = rig.owner.sign(rig.relay.published[second], "approve")
    rig.relay.decisions[first] = rig.owner.sign(rig.relay.published[first], "approve")
    service.advance()
    assert {rig.ledger.load(r).state for r in (first, second)} == {S.SUBMITTED}


def test_verifier_refuses_late_approval(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    request = rig.relay.published[rid]
    document = rig.owner.sign(request, "approve")
    with pytest.raises(PasskeyVerificationError) as caught:
        verify_live_order_decision(
            request=request,
            document=document,
            registry=load_passkey_registry(rig.settings.passkey_registry),  # type: ignore[arg-type]
            now=OPEN + timedelta(hours=1),
        )
    assert caught.value.code is PasskeyErrorCode.EXPIRED


# ---------------------------------------------------------------------------
# After approval: pre-trade, guard and unknown outcomes
# ---------------------------------------------------------------------------


def _approve(rig: Rig, service: LiveOrderService, rid: str) -> None:
    rig.relay.decisions[rid] = rig.owner.sign(rig.relay.published[rid], "approve")


def test_failed_pretrade_rejects_without_submit(rig: Rig) -> None:
    rig.pretrade_ok = False
    service = rig.service()
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    service.advance()
    assert rig.ledger.load(rid).state is S.PRE_TRADE_REJECTED
    assert rig.broker.calls == []


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda tmp: (tmp / KILL_SWITCH_FILE).write_text("stop"), "kill_switch_active"),
        (lambda tmp: (tmp / ARM_FILE).write_text("2026-12-15"), "arm_expired"),
        (lambda tmp: (tmp / ARM_FILE).unlink(), "not_armed"),
    ],
)
def test_closed_gate_after_approval_blocks_submit(rig: Rig, setup: Any, reason: str) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    setup(rig.tmp)
    service.advance()
    record = rig.ledger.load(rid)
    assert record.state is S.PRE_TRADE_REJECTED
    assert record.detail is not None and reason in record.detail
    assert rig.broker.calls == []


def test_outside_regular_session_blocks_submit(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    rig.clock.now = OPEN.replace(hour=14, minute=0)  # 09:00 ET
    service.advance()
    record = rig.ledger.load(rid)
    assert record.state is S.PRE_TRADE_REJECTED
    assert rig.broker.calls == []


def test_order_over_cap_blocks_submit(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service, quantity="3", maximum_notional="643.50")
    _approve(rig, service, rid)
    service.advance()
    assert rig.ledger.load(rid).detail is not None
    assert "order_notional_over_cap" in str(rig.ledger.load(rid).detail)
    assert rig.broker.calls == []


def test_symbol_outside_allowlist_blocks_submit(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service, symbol="MSFT", instrument_id="rh_inst_msft_xnas")
    _approve(rig, service, rid)
    service.advance()
    assert "symbol_not_allowlisted" in str(rig.ledger.load(rid).detail)
    assert rig.broker.calls == []


def test_unknown_submit_goes_to_manual_review_and_is_never_retried(rig: Rig) -> None:
    rig.broker.outcome = "unknown"
    service = rig.service()
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    service.advance()
    assert rig.ledger.load(rid).state is S.MANUAL_REVIEW
    service.advance()
    service.advance()
    assert len(rig.broker.calls) == 1


def test_confirmed_broker_rejection_is_terminal(rig: Rig) -> None:
    rig.broker.outcome = "reject"
    service = rig.service()
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    service.advance()
    assert rig.ledger.load(rid).state is S.REJECTED
    service.advance()
    assert len(rig.broker.calls) == 1


def test_crash_while_submitting_never_resubmits(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    record = rig.ledger.load(rid)
    record.move(S.APPROVED, at=OPEN)
    record.move(S.SUBMITTING, at=OPEN)
    rig.ledger.save(record)
    service.advance()
    assert rig.ledger.load(rid).state is S.MANUAL_REVIEW
    assert rig.broker.calls == []


def test_without_a_write_port_nothing_is_submitted(rig: Rig) -> None:
    service = rig.service(with_runtime=False)
    rid = _propose(rig, service)
    _approve(rig, service, rid)
    service.advance()
    record = rig.ledger.load(rid)
    assert record.state is S.PRE_TRADE_REJECTED
    assert record.detail == "no live write port"


def test_daily_order_count_cap(rig: Rig) -> None:
    service = rig.service()
    ids = [
        _propose(
            rig,
            service,
            proposal_id=f"ordp_01HZYLIVE0000{n}",
            quantity="1",
            maximum_notional="214.50",
        )
        for n in range(1, 4)
    ]
    for rid in ids:
        _approve(rig, service, rid)
    service.advance()
    states = [rig.ledger.load(rid).state for rid in ids]
    assert states.count(S.SUBMITTED) == 2
    assert len(rig.broker.calls) == 2


# ---------------------------------------------------------------------------
# Disabled by default
# ---------------------------------------------------------------------------


def test_live_settings_are_disabled_by_default() -> None:
    assert LiveSettings.from_mapping(None).enabled is False
    assert LiveSettings.from_mapping({}).enabled is False


@pytest.mark.parametrize(
    "data",
    [
        {"enabled": True},
        {"enabled": True, "passkey_registry": "x", "symbols": ["AAPL"], "max_order_notional": "10"},
        {"enabled": "yes"},
        {"min_passkeys": 1},
        {"site_url": "http://trading.llmat.dev"},
        {"surprise": True},
    ],
)
def test_incomplete_live_settings_are_refused(data: dict[str, Any]) -> None:
    with pytest.raises(LiveSettingsError):
        LiveSettings.from_mapping(data)


def test_disabled_pipeline_refuses_proposals(rig: Rig) -> None:
    registry = load_passkey_registry(rig.settings.passkey_registry)  # type: ignore[arg-type]
    service = LiveOrderService(
        settings=LiveSettings.disabled(),
        ledger=rig.ledger,
        policy=PasskeyPerOrderPolicy(registry=registry, relay=rig.relay),
        pretrade=lambda proposal, *, now, client_order_id: PretradeResult(True, "risk_x0001"),
        write_port=None,
        clock=rig.clock,
        trading_day=_trading_day,
    )
    with pytest.raises(Exception, match="disabled"):
        service.propose(_proposal())
    assert rig.relay.published == {}


def test_one_registered_passkey_is_not_enough(rig: Rig) -> None:
    path = rig.settings.passkey_registry
    assert path is not None
    path.write_text(
        json.dumps({"rp_id": RP_ID, "origin": ORIGIN, "passkeys": [rig.owner.registry_entry()]})
    )
    with pytest.raises(Exception, match="too_few_passkeys"):
        rig.service()


def test_production_live_runtime_stays_refused(rig: Rig) -> None:
    settings = _runtime_settings().model_copy(update={"ainvest_env": AinvestEnv.PRODUCTION})
    guard = PasskeyLiveGuard(
        settings=rig.settings,
        state_dir=rig.tmp,
        ledger=rig.ledger,
        clock=rig.clock,
        trading_day=_trading_day,
        session_open=_session_open,
    )
    with pytest.raises(Exception, match="Production Live mode is disabled"):
        start_runtime(settings, live_guard=guard, live_write_factory=lambda: rig.broker)


def test_ledger_budget_counts_only_orders_that_may_reach_the_broker(rig: Rig) -> None:
    service = rig.service()
    rid = _propose(rig, service)
    assert rig.ledger.budget_used(date(2026, 12, 16)) == (0, Decimal("0"))
    _approve(rig, service, rid)
    service.advance()
    assert rig.ledger.budget_used(date(2026, 12, 16)) == (1, Decimal("429.00"))


def test_shadow_mandate_is_recorded_but_never_approves(rig: Rig) -> None:
    rig.settings = LiveSettings.from_mapping(
        {
            "enabled": True,
            "passkey_registry": str(rig.settings.passkey_registry),
            "symbols": ["AAPL"],
            "max_order_notional": "500",
            "max_daily_notional": "1000",
            "shadow_mandate": {
                "mandate_id": "mandate-2026-12",
                "valid_from": "2026-12-01",
                "valid_until": "2026-12-31",
                "max_order_notional": "300",
                "max_daily_notional": "600",
                "symbols": ["AAPL"],
                "strategies": ["sma_crossover@1.2.0"],
            },
        }
    )
    service = rig.service()
    rid = _propose(rig, service)
    record = rig.ledger.load(rid)
    assert record.shadow_mandate == {
        "mandate_id": "mandate-2026-12",
        "would_approve": False,
        "reasons": ["order_notional_over_mandate"],
    }
    # The shadow verdict never moves the order: it still waits for the owner.
    service.advance()
    assert rig.ledger.load(rid).state is S.APPROVAL_PENDING
    assert rig.broker.calls == []


GOLDEN = Path(__file__).resolve().parents[3] / "fixtures" / "live_orders" / "golden-challenge.json"


def test_challenge_matches_the_site_worker_byte_for_byte() -> None:
    """Same vector as rh-mcp review-site/test/live-order-golden.json (JS side)."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert (
        challenge_for(golden["request"], golden["decision"]).hex() == golden["challenge_sha256_hex"]
    )


def test_site_relay_uses_the_mac_paths_and_https_only() -> None:
    from ainvest.approval.live_policy import RelayError, SiteApprovalRelay

    with pytest.raises(RelayError):
        SiteApprovalRelay(base_url="http://trading.llmat.dev", token="t").fetch_decision("a" * 16)


def test_site_relay_publishes_and_reads_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error
    import urllib.request

    from ainvest.approval.live_policy import RelayError, SiteApprovalRelay

    seen: list[tuple[str, str, str | None]] = []
    answers: dict[str, Any] = {}

    class _Response(io.BytesIO):
        status = 200

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> _Response:
        del timeout
        seen.append((request.get_method(), request.full_url, request.get_header("Authorization")))
        answer = answers.get(request.full_url)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "x", None, None)  # type: ignore[arg-type]
        response = _Response(json.dumps(answer or {}).encode())
        response.status = 201 if request.get_method() == "POST" else 200
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    relay = SiteApprovalRelay(base_url="https://trading.llmat.dev/", token="tok")
    relay.publish({"request_id": "a" * 16})
    decision_url = "https://trading.llmat.dev/api/mac/live-orders/" + "a" * 16 + "/decision"
    answers[decision_url] = 404
    assert relay.fetch_decision("a" * 16) is None
    answers[decision_url] = {"decision": "approve"}
    assert relay.fetch_decision("a" * 16) == {"decision": "approve"}
    answers[decision_url] = 500
    with pytest.raises(RelayError):
        relay.fetch_decision("a" * 16)
    assert seen[0] == ("POST", "https://trading.llmat.dev/api/mac/live-orders", "Bearer tok")
