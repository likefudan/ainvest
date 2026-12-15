"""Passkey (WebAuthn) approval of one live order (P05-T3, v1 live path).

The owner approves each live order on the review site (``trading.llmat.dev``)
with a registered passkey. The site is only a relay: it shows the request the
Mac uploaded, collects the WebAuthn assertion and hands it back. Nothing the
site says is trusted here. This module re-verifies everything on the Mac:

* **What is signed.** The WebAuthn challenge is the SHA-256 of the canonical
  JSON of the *request the Mac itself created* plus the owner's decision. The
  request carries the proposal id, the canonical ``order_hash`` and a fresh
  random nonce, so a signature can approve exactly one proposal, once.
* **Who may sign.** Public keys come from a local registry file (same shape as
  ``.github/reviewer-passkeys.json``); only credentials listed there count.
* **How.** :func:`webauthn.verify_authentication_response` (py_webauthn) checks
  type, origin, RP ID hash, challenge, user presence *and* user verification,
  and the ES256 signature. The signature counter is checked here for reuse
  (a counter value seen before for the same credential is refused) rather than
  for strict growth: the owner may sign several pending orders before the Mac
  polls them, and the Mac verifies them in no particular order.
* **Binding.** The display fields in the signed request are compared with the
  Mac's stored request byte for byte (canonical JSON), and the request's
  ``order_hash`` is compared with the proposal's. A site that alters the order
  text shown to the owner produces a challenge the Mac never issued.

The only approval this produces is ``approval_method=webauthn`` +
``approval_scope=live`` (design.md §6.3, IMPLEMENTATION_TODO rule 26). A
rejection is verified the same way, so a forged "reject" cannot be injected
either (it could only withhold, which the expiry already covers).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal

import cbor2
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key
from webauthn import verify_authentication_response
from webauthn.helpers.exceptions import InvalidAuthenticationResponse

from ainvest.approval.order_hash import verify_order_hash
from ainvest.schemas.approval import (
    ApprovalEvent,
    ApprovalEventOutcome,
    ApprovalMethod,
    ApprovalScope,
)
from ainvest.schemas.common import ensure_utc, format_canonical_decimal
from ainvest.schemas.orders import OrderProposal

LIVE_ORDER_APPROVAL_FORMAT: Final = "ainvest-live-order-approval/1"
LIVE_ORDER_KIND: Final = "live_order"
REQUEST_ID_PATTERN: Final = re.compile(r"^[0-9a-f]{16}$")
NONCE_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
CONTEXT_KEY_PATTERN: Final = re.compile(r"^[a-z_]{1,40}$")
MAX_APPROVAL_WINDOW: Final = timedelta(hours=6)

Decision = Literal["approve", "reject"]


class PasskeyErrorCode(StrEnum):
    REGISTRY_UNREADABLE = "registry_unreadable"
    REGISTRY_EMPTY = "registry_empty"
    MALFORMED = "malformed"
    WRONG_FORMAT = "wrong_format"
    REQUEST_MISMATCH = "request_mismatch"
    UNKNOWN_CREDENTIAL = "unknown_credential"
    SIGNATURE_INVALID = "signature_invalid"
    COUNTER_REUSED = "counter_reused"
    EXPIRED = "expired"
    PROPOSAL_MISMATCH = "proposal_mismatch"


class PasskeyVerificationError(ValueError):
    """The decision is malformed, unsigned, mis-bound, stale or not ours."""

    def __init__(self, message: str, *, code: PasskeyErrorCode) -> None:
        super().__init__(message)
        self.code = code


def canonical_json(value: Any) -> bytes:
    """Byte form both sides hash; mirrored by ``canonicalJson`` in the site Worker.

    Floats are refused (the Worker refuses them too): every number in a signed
    request is a canonical decimal *string*.
    """
    _refuse_floats(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _refuse_floats(value: Any) -> None:
    if isinstance(value, float):
        raise PasskeyVerificationError("floats are never signed", code=PasskeyErrorCode.MALFORMED)
    if isinstance(value, Mapping):
        for item in value.values():
            _refuse_floats(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _refuse_floats(item)


def _b64url_decode(text: object) -> bytes:
    if not isinstance(text, str) or not text:
        raise PasskeyVerificationError("expected base64url text", code=PasskeyErrorCode.MALFORMED)
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise PasskeyVerificationError(
            "invalid base64url", code=PasskeyErrorCode.MALFORMED
        ) from None


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PasskeyCredential:
    credential_id: str
    name: str
    public_key_spki: bytes

    def cose_public_key(self) -> bytes:
        """ES256 COSE_Key for py_webauthn, derived from the stored SPKI."""
        public = load_der_public_key(self.public_key_spki)
        if not isinstance(public, ec.EllipticCurvePublicKey):
            raise PasskeyVerificationError(
                "only ES256 (P-256) passkeys are supported",
                code=PasskeyErrorCode.REGISTRY_UNREADABLE,
            )
        if not isinstance(public.curve, ec.SECP256R1):
            raise PasskeyVerificationError(
                "only ES256 (P-256) passkeys are supported",
                code=PasskeyErrorCode.REGISTRY_UNREADABLE,
            )
        numbers = public.public_numbers()
        return bytes(
            cbor2.dumps(
                {
                    1: 2,  # kty: EC2
                    3: -7,  # alg: ES256
                    -1: 1,  # crv: P-256
                    -2: numbers.x.to_bytes(32, "big"),
                    -3: numbers.y.to_bytes(32, "big"),
                }
            )
        )


@dataclass(frozen=True, slots=True)
class PasskeyRegistry:
    rp_id: str
    origin: str
    credentials: tuple[PasskeyCredential, ...]

    def find(self, credential_id: object) -> PasskeyCredential:
        for credential in self.credentials:
            if isinstance(credential_id, str) and hmac.compare_digest(
                credential.credential_id, credential_id
            ):
                return credential
        raise PasskeyVerificationError(
            "signed by a passkey that is not in the live registry",
            code=PasskeyErrorCode.UNKNOWN_CREDENTIAL,
        )


def load_passkey_registry(path: Path) -> PasskeyRegistry:
    """Load the live passkey registry (``reviewer-passkeys.json`` shape)."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        credentials = tuple(
            PasskeyCredential(
                credential_id=str(item["credential_id"]),
                name=str(item["name"]),
                public_key_spki=base64.b64decode(item["public_key_spki"], validate=True),
            )
            for item in document["passkeys"]
        )
        registry = PasskeyRegistry(
            rp_id=str(document["rp_id"]),
            origin=str(document["origin"]),
            credentials=credentials,
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise PasskeyVerificationError(
            f"live passkey registry unreadable: {type(exc).__name__}",
            code=PasskeyErrorCode.REGISTRY_UNREADABLE,
        ) from None
    if not registry.credentials:
        raise PasskeyVerificationError(
            "no live passkey is registered", code=PasskeyErrorCode.REGISTRY_EMPTY
        )
    if not registry.origin.startswith("https://"):
        raise PasskeyVerificationError(
            "the live approval origin must be https",
            code=PasskeyErrorCode.REGISTRY_UNREADABLE,
        )
    if len({c.credential_id for c in credentials}) != len(credentials):
        raise PasskeyVerificationError(
            "duplicate credential ids in the live registry",
            code=PasskeyErrorCode.REGISTRY_UNREADABLE,
        )
    for credential in credentials:
        credential.cose_public_key()
    return registry


# ---------------------------------------------------------------------------
# Request (what the Mac uploads and the owner signs)
# ---------------------------------------------------------------------------


def new_request_id() -> str:
    return secrets.token_hex(8)


def new_nonce() -> str:
    return secrets.token_hex(32)


def _timestamp(moment: datetime) -> str:
    return ensure_utc(moment).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_live_order_request(
    proposal: OrderProposal,
    *,
    request_id: str,
    nonce: str,
    issued_at: datetime,
    approval_expires_at: datetime,
    registry: PasskeyRegistry,
    context: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the request the owner signs for ``proposal``.

    ``context`` is short display text (research summary, risk result). It is
    signed too, so the site cannot change what the owner read.
    """
    verify_order_hash(proposal)
    if proposal.account_scope.value != "agentic":
        raise PasskeyVerificationError(
            "a live approval request needs an agentic-account proposal",
            code=PasskeyErrorCode.PROPOSAL_MISMATCH,
        )
    if not REQUEST_ID_PATTERN.fullmatch(request_id) or not NONCE_PATTERN.fullmatch(nonce):
        raise PasskeyVerificationError(
            "request id or nonce is malformed", code=PasskeyErrorCode.MALFORMED
        )
    issued = ensure_utc(issued_at)
    expires = ensure_utc(approval_expires_at)
    if not issued < expires <= issued + MAX_APPROVAL_WINDOW:
        raise PasskeyVerificationError(
            "approval window must be positive and at most 6 hours",
            code=PasskeyErrorCode.MALFORMED,
        )
    if any(not CONTEXT_KEY_PATTERN.fullmatch(str(key)) for key in (context or {})):
        raise PasskeyVerificationError(
            "context keys must be short snake_case", code=PasskeyErrorCode.MALFORMED
        )
    if expires > ensure_utc(proposal.expires_at):
        raise PasskeyVerificationError(
            "approval cannot outlive the proposal", code=PasskeyErrorCode.MALFORMED
        )
    return {
        "kind": LIVE_ORDER_KIND,
        "request_id": request_id,
        "nonce": nonce,
        "proposal_id": proposal.proposal_id,
        "order_hash": proposal.order_hash,
        "approval_method": ApprovalMethod.WEBAUTHN.value,
        "approval_scope": ApprovalScope.LIVE.value,
        "rp_id": registry.rp_id,
        "origin": registry.origin,
        "issued_at": _timestamp(issued),
        "expires_at": _timestamp(expires),
        "order": {
            "symbol": proposal.symbol,
            "instrument_id": proposal.instrument_id,
            "side": proposal.side.value,
            "quantity": format_canonical_decimal(proposal.quantity),
            "order_type": proposal.order_type.value,
            "limit_price": format_canonical_decimal(proposal.limit_price),
            "maximum_notional": format_canonical_decimal(proposal.maximum_notional),
            "currency": proposal.currency,
            "time_in_force": proposal.time_in_force.value,
            "strategy": proposal.strategy,
            "strategy_version": proposal.strategy_version,
            "proposal_expires_at": _timestamp(proposal.expires_at),
        },
        "context": {str(k): str(v)[:2000] for k, v in sorted((context or {}).items())},
    }


def signed_payload(request: Mapping[str, Any], decision: Decision) -> dict[str, Any]:
    """The exact object whose canonical JSON hash is the WebAuthn challenge."""
    return {"format": LIVE_ORDER_APPROVAL_FORMAT, "request": dict(request), "decision": decision}


def challenge_for(request: Mapping[str, Any], decision: Decision) -> bytes:
    return hashlib.sha256(canonical_json(signed_payload(request, decision))).digest()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedDecision:
    decision: Decision
    credential: PasskeyCredential
    new_sign_count: int
    assertion_digest: str
    verified_at: datetime


def verify_live_order_decision(
    *,
    request: Mapping[str, Any],
    document: Mapping[str, Any],
    registry: PasskeyRegistry,
    now: datetime,
    used_counters: Mapping[str, frozenset[int]] | None = None,
) -> VerifiedDecision:
    """Verify a decision document fetched from the site against ``request``.

    ``document`` is ``{"format", "request_id", "decision", "assertion": {...}}``.
    The signed request is *not* taken from the document: the challenge is
    recomputed from the Mac's own stored ``request``.
    """
    if document.get("format") != LIVE_ORDER_APPROVAL_FORMAT:
        raise PasskeyVerificationError(
            f"decision format is not {LIVE_ORDER_APPROVAL_FORMAT}",
            code=PasskeyErrorCode.WRONG_FORMAT,
        )
    if document.get("request_id") != request.get("request_id"):
        raise PasskeyVerificationError(
            "decision is for a different request", code=PasskeyErrorCode.REQUEST_MISMATCH
        )
    decision = document.get("decision")
    if decision not in ("approve", "reject"):
        raise PasskeyVerificationError(
            "decision must be approve or reject", code=PasskeyErrorCode.MALFORMED
        )
    echoed = document.get("request")
    if echoed is not None and canonical_json(echoed) != canonical_json(request):
        raise PasskeyVerificationError(
            "the site showed a different request than the one this Mac issued",
            code=PasskeyErrorCode.REQUEST_MISMATCH,
        )
    moment = ensure_utc(now)
    expires_at = ensure_utc(datetime.fromisoformat(str(request["expires_at"])))
    if decision == "approve" and moment >= expires_at:
        raise PasskeyVerificationError(
            "approval arrived after the request expired", code=PasskeyErrorCode.EXPIRED
        )
    if request.get("rp_id") != registry.rp_id or request.get("origin") != registry.origin:
        raise PasskeyVerificationError(
            "request was issued for a different relying party",
            code=PasskeyErrorCode.REQUEST_MISMATCH,
        )

    assertion = document.get("assertion")
    if not isinstance(assertion, Mapping):
        raise PasskeyVerificationError("decision has no assertion", code=PasskeyErrorCode.MALFORMED)
    credential = registry.find(assertion.get("credential_id"))
    raw_id = _b64url_decode(assertion.get("credential_id"))
    authenticator_data = _b64url_decode(assertion.get("authenticator_data"))
    client_data_json = _b64url_decode(assertion.get("client_data_json"))
    signature = _b64url_decode(assertion.get("signature"))
    try:
        verified = verify_authentication_response(
            credential={
                "id": credential.credential_id,
                "rawId": _b64url_encode(raw_id),
                "type": "public-key",
                "response": {
                    "authenticatorData": _b64url_encode(authenticator_data),
                    "clientDataJSON": _b64url_encode(client_data_json),
                    "signature": _b64url_encode(signature),
                },
            },
            expected_challenge=challenge_for(request, decision),
            expected_rp_id=registry.rp_id,
            expected_origin=registry.origin,
            credential_public_key=credential.cose_public_key(),
            credential_current_sign_count=0,
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as exc:
        raise PasskeyVerificationError(
            f"passkey assertion rejected: {exc}", code=PasskeyErrorCode.SIGNATURE_INVALID
        ) from None
    counter = int(verified.new_sign_count)
    if counter and counter in (used_counters or {}).get(credential.credential_id, frozenset()):
        # Same non-zero counter twice: a cloned authenticator or a replay.
        raise PasskeyVerificationError(
            "signature counter value was already used", code=PasskeyErrorCode.COUNTER_REUSED
        )
    client_data = json.loads(client_data_json)
    if client_data.get("crossOrigin") is True:
        raise PasskeyVerificationError(
            "assertion was made in a cross-origin frame", code=PasskeyErrorCode.SIGNATURE_INVALID
        )
    digest = hashlib.sha256(authenticator_data + client_data_json + signature).hexdigest()
    return VerifiedDecision(
        decision=decision,
        credential=credential,
        new_sign_count=counter,
        assertion_digest=f"sha256:{digest}",
        verified_at=moment,
    )


def approval_event_for(
    *,
    proposal: OrderProposal,
    request: Mapping[str, Any],
    verified: VerifiedDecision,
    event_id: str,
    challenge_id: str,
) -> ApprovalEvent:
    """Turn a verified decision into the immutable ``webauthn+live`` event."""
    verify_order_hash(proposal)
    if (
        request.get("proposal_id") != proposal.proposal_id
        or request.get("order_hash") != proposal.order_hash
    ):
        raise PasskeyVerificationError(
            "request does not bind this proposal", code=PasskeyErrorCode.PROPOSAL_MISMATCH
        )
    return ApprovalEvent(
        event_id=event_id,
        challenge_id=challenge_id,
        proposal_id=proposal.proposal_id,
        order_hash=proposal.order_hash,
        method=ApprovalMethod.WEBAUTHN,
        scope=ApprovalScope.LIVE,
        outcome=(
            ApprovalEventOutcome.APPROVED
            if verified.decision == "approve"
            else ApprovalEventOutcome.DENIED
        ),
        approved_at=verified.verified_at,
        approver_identity=f"passkey:{verified.credential.name}"[:128],
    )


__all__ = [
    "LIVE_ORDER_APPROVAL_FORMAT",
    "LIVE_ORDER_KIND",
    "Decision",
    "PasskeyCredential",
    "PasskeyErrorCode",
    "PasskeyRegistry",
    "PasskeyVerificationError",
    "VerifiedDecision",
    "approval_event_for",
    "build_live_order_request",
    "canonical_json",
    "challenge_for",
    "load_passkey_registry",
    "new_nonce",
    "new_request_id",
    "signed_payload",
    "verify_live_order_decision",
]
