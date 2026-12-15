"""Live approval as a swappable pipeline step.

The live order pipeline (``execution/live``) never decides on its own
whether an order may go. It asks a :class:`LiveApprovalPolicy` to open an
approval for a proposal and later polls it. Swapping the policy is the only
difference between the planned stages (plan doc "交易系统全自动化方案"):

* **v1 — passkey per order** (:class:`PasskeyPerOrderPolicy`, implemented):
  the owner signs each order on the review site; the Mac verifies the
  assertion itself (:mod:`ainvest.approval.passkey`).
* **v1 + shadow mandate** (:mod:`ainvest.approval.mandate`, implemented as a
  record-only evaluator): every request also records whether a signed mandate
  *would* have approved it. It never approves anything.
* **v1.5 veto window / v2 mandate**: not implemented. Both need a new approval
  method beyond ``webauthn+live``, which the schema, the handoff and the live
  guard refuse today (IMPLEMENTATION_TODO rule 26), and an external security
  review before that rule changes.

A policy only ever yields an :class:`~ainvest.schemas.approval.ApprovalEvent`
that the caller re-checks; it never touches a broker.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Protocol

from ainvest.approval.passkey import (
    PasskeyRegistry,
    PasskeyVerificationError,
    approval_event_for,
    build_live_order_request,
    new_nonce,
    new_request_id,
    verify_live_order_decision,
)
from ainvest.schemas.approval import ApprovalEvent
from ainvest.schemas.common import ensure_utc
from ainvest.schemas.orders import OrderProposal

PASSKEY_PER_ORDER: Final = "passkey_per_order"


class ApprovalPollState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class ApprovalTicket:
    """What the pipeline stores for one open approval."""

    policy: str
    request_id: str
    request: Mapping[str, Any]
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ApprovalPoll:
    state: ApprovalPollState
    event: ApprovalEvent | None = None
    detail: str | None = None
    credential_id: str | None = None
    new_sign_count: int | None = None
    assertion_digest: str | None = None


class LiveApprovalPolicy(Protocol):
    """One swappable approval step for live orders."""

    @property
    def name(self) -> str: ...

    def open(
        self,
        proposal: OrderProposal,
        *,
        now: datetime,
        context: Mapping[str, str],
    ) -> ApprovalTicket:
        """Create and publish an approval request for ``proposal``."""
        ...

    def poll(
        self,
        proposal: OrderProposal,
        ticket: ApprovalTicket,
        *,
        now: datetime,
        used_counters: Mapping[str, frozenset[int]],
        event_id: str,
    ) -> ApprovalPoll:
        """Return the current state; never blocks waiting for a human."""
        ...


class ApprovalRelay(Protocol):
    """Transport to the approval site. Untrusted: it can withhold, not forge."""

    def publish(self, request: Mapping[str, Any]) -> None: ...

    def fetch_decision(self, request_id: str) -> Mapping[str, Any] | None: ...


class RelayError(RuntimeError):
    """The approval site could not be reached or answered unexpectedly."""


@dataclass(slots=True)
class PasskeyPerOrderPolicy:
    """v1: the owner signs every live order with a registered passkey."""

    registry: PasskeyRegistry
    relay: ApprovalRelay
    approval_ttl: timedelta = timedelta(minutes=30)
    name: str = field(default=PASSKEY_PER_ORDER, init=False)

    def open(
        self,
        proposal: OrderProposal,
        *,
        now: datetime,
        context: Mapping[str, str],
    ) -> ApprovalTicket:
        issued = ensure_utc(now)
        expires = min(issued + self.approval_ttl, ensure_utc(proposal.expires_at))
        request_id = new_request_id()
        request = build_live_order_request(
            proposal,
            request_id=request_id,
            nonce=new_nonce(),
            issued_at=issued,
            approval_expires_at=expires,
            registry=self.registry,
            context=context,
        )
        self.relay.publish(request)
        return ApprovalTicket(
            policy=self.name,
            request_id=request_id,
            request=request,
            issued_at=issued,
            expires_at=expires,
        )

    def poll(
        self,
        proposal: OrderProposal,
        ticket: ApprovalTicket,
        *,
        now: datetime,
        used_counters: Mapping[str, frozenset[int]],
        event_id: str,
    ) -> ApprovalPoll:
        moment = ensure_utc(now)
        try:
            document = self.relay.fetch_decision(ticket.request_id)
        except RelayError as exc:
            if moment >= ticket.expires_at:
                return ApprovalPoll(ApprovalPollState.EXPIRED, detail="expired; site unreachable")
            return ApprovalPoll(ApprovalPollState.PENDING, detail=f"site unreachable: {exc}")
        if document is None:
            if moment >= ticket.expires_at:
                return ApprovalPoll(ApprovalPollState.EXPIRED, detail="no decision before expiry")
            return ApprovalPoll(ApprovalPollState.PENDING)
        try:
            verified = verify_live_order_decision(
                request=ticket.request,
                document=document,
                registry=self.registry,
                now=moment,
                used_counters=used_counters,
            )
            event = approval_event_for(
                proposal=proposal,
                request=ticket.request,
                verified=verified,
                event_id=event_id,
                challenge_id=f"chl_{ticket.request_id}",
            )
        except PasskeyVerificationError as exc:
            # A bad document is never an approval. It is surfaced, not retried
            # into an approval: the record stops and the owner is alerted.
            return ApprovalPoll(ApprovalPollState.INVALID, detail=f"{exc.code.value}: {exc}")
        return ApprovalPoll(
            ApprovalPollState.APPROVED
            if verified.decision == "approve"
            else ApprovalPollState.REJECTED,
            event=event,
            credential_id=verified.credential.credential_id,
            new_sign_count=verified.new_sign_count,
            assertion_digest=verified.assertion_digest,
        )


@dataclass(frozen=True, slots=True)
class SiteApprovalRelay:
    """HTTP relay to ``/api/mac/live-orders`` on the review site.

    The bearer token only lets the Mac publish requests and read decisions; it
    cannot approve anything (approval needs the owner's passkey, and this Mac
    checks that signature itself).
    """

    base_url: str
    token: str
    timeout_seconds: float = 15.0

    def _call(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
        if not self.base_url.startswith("https://"):
            raise RelayError("approval site must be https")
        request = urllib.request.Request(
            self.base_url.rstrip("/") + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "ainvest-live-orders/1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                return int(response.status), response.read(256 * 1024)
        except urllib.error.HTTPError as exc:
            return int(exc.code), b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RelayError(type(exc).__name__) from None

    def publish(self, request: Mapping[str, Any]) -> None:
        body = json.dumps({"request": dict(request)}, separators=(",", ":")).encode("utf-8")
        status, _ = self._call("POST", "/api/mac/live-orders", body)
        if status not in (200, 201):
            raise RelayError(f"publish answered HTTP {status}")

    def fetch_decision(self, request_id: str) -> Mapping[str, Any] | None:
        status, payload = self._call("GET", f"/api/mac/live-orders/{request_id}/decision")
        if status == 404:
            return None
        if status != 200:
            raise RelayError(f"decision fetch answered HTTP {status}")
        try:
            document = json.loads(payload)
        except ValueError:
            raise RelayError("decision is not JSON") from None
        if not isinstance(document, dict):
            raise RelayError("decision is not an object")
        return document


__all__ = [
    "PASSKEY_PER_ORDER",
    "ApprovalPoll",
    "ApprovalPollState",
    "ApprovalRelay",
    "ApprovalTicket",
    "LiveApprovalPolicy",
    "PasskeyPerOrderPolicy",
    "RelayError",
    "SiteApprovalRelay",
]
