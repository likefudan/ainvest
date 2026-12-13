"""Verify the owner's passkey approval for one real-Claude research check.

The owner starts a research check on the review site (trading.llmat.dev) and
signs it with a passkey. The site stores the signed request and dispatches
``.github/workflows/research-live-check.yml`` with its id. The site is not
trusted here: the workflow fetches the approval and this script checks it
against the public keys committed in ``.github/reviewer-passkeys.json``.

What is signed (WebAuthn challenge = SHA-256 of its canonical JSON)::

    {"kind": "research_live_check", "repo": "likefudan/ainvest",
     "request_id": "<16 hex>", "mode": "wiring" | "suite",
     "issued_at": "<UTC ISO-8601>"}

Accepted only if the signature, origin, relying party and user verification
check out, the id and mode match the dispatch, and the request is at most
15 minutes old. A replay inside that window can only rerun the same
budget-capped check. The signature check uses the ``openssl`` CLI, so this adds
no dependency.

Usage::

    python scripts/research_run_approval.py --approval approval.json \\
        --request-id 0123456789abcdef --mode wiring
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PASSKEYS_PATH = REPO_ROOT / ".github" / "reviewer-passkeys.json"
APPROVAL_FORMAT = "ainvest-research-run/1"
KIND = "research_live_check"
REPO = "likefudan/ainvest"
MODES = ("wiring", "suite")
MAX_AGE = timedelta(minutes=15)
MAX_SKEW = timedelta(minutes=2)
_REQUEST_ID = re.compile(r"^[0-9a-f]{16}$")
_FLAG_USER_PRESENT = 0x01
_FLAG_USER_VERIFIED = 0x04


class ApprovalError(ValueError):
    """The approval is missing, malformed, stale or not signed by a known passkey."""


def canonical_json(value: Any) -> bytes:
    """Byte form both sides hash; mirrored by ``canonicalJson`` in the site Worker."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def b64url_decode(text: object) -> bytes:
    if not isinstance(text, str):
        raise ApprovalError("expected a base64url string")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise ApprovalError("invalid base64url") from None


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Passkey:
    credential_id: str
    name: str
    public_key_spki: bytes


@dataclass(frozen=True)
class PasskeyRegistry:
    rp_id: str
    origin: str
    passkeys: tuple[Passkey, ...]

    def find(self, credential_id: object) -> Passkey:
        for passkey in self.passkeys:
            if passkey.credential_id == credential_id:
                return passkey
        raise ApprovalError("signed by a passkey that is not registered here")


def load_registry(path: Path = PASSKEYS_PATH) -> PasskeyRegistry:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        registry = PasskeyRegistry(
            str(document["rp_id"]),
            str(document["origin"]),
            tuple(
                Passkey(
                    str(item["credential_id"]),
                    str(item["name"]),
                    base64.b64decode(item["public_key_spki"]),
                )
                for item in document["passkeys"]
            ),
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ApprovalError(f"reviewer passkeys unreadable: {type(exc).__name__}") from None
    if not registry.passkeys:
        raise ApprovalError("no reviewer passkey is registered")
    return registry


def _verify_es256(spki_der: bytes, message: bytes, signature_der: bytes) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        key, sig, data = Path(tmp, "key.der"), Path(tmp, "sig.der"), Path(tmp, "data.bin")
        key.write_bytes(spki_der)
        sig.write_bytes(signature_der)
        data.write_bytes(message)
        completed = subprocess.run(
            (
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                str(key),
                "-keyform",
                "DER",
                "-signature",
                str(sig),
                str(data),
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    return completed.returncode == 0


def verify(
    approval: Mapping[str, Any],
    registry: PasskeyRegistry,
    *,
    request_id: str,
    mode: str,
    now: datetime,
) -> Passkey:
    """Return the passkey that approved exactly this request, or raise."""
    if not _REQUEST_ID.fullmatch(request_id) or mode not in MODES:
        raise ApprovalError("malformed dispatch inputs")
    if approval.get("format") != APPROVAL_FORMAT:
        raise ApprovalError(f"approval format is not {APPROVAL_FORMAT}")
    signed = approval.get("signed")
    assertion = approval.get("assertion")
    if not isinstance(signed, Mapping) or not isinstance(assertion, Mapping):
        raise ApprovalError("approval has no signed payload or assertion")
    if set(signed) != {"kind", "repo", "request_id", "mode", "issued_at"}:
        raise ApprovalError("unexpected signed fields")
    if signed["kind"] != KIND or signed["repo"] != REPO:
        raise ApprovalError("approval is not a research check for this repository")
    if signed["request_id"] != request_id or signed["mode"] != mode:
        raise ApprovalError("approval is for a different request or mode")
    try:
        issued = datetime.fromisoformat(str(signed["issued_at"]).replace("Z", "+00:00"))
    except ValueError:
        raise ApprovalError("issued_at is not ISO-8601") from None
    if issued.tzinfo is None:
        raise ApprovalError("issued_at has no time zone")
    if issued > now + MAX_SKEW or now - issued > MAX_AGE:
        raise ApprovalError("approval is stale or from the future")

    passkey = registry.find(assertion.get("credential_id"))
    authenticator_data = b64url_decode(assertion.get("authenticator_data"))
    client_data_json = b64url_decode(assertion.get("client_data_json"))
    signature = b64url_decode(assertion.get("signature"))
    try:
        client_data = json.loads(client_data_json)
    except ValueError:
        raise ApprovalError("clientDataJSON is not JSON") from None
    if not isinstance(client_data, dict) or client_data.get("type") != "webauthn.get":
        raise ApprovalError("assertion is not a WebAuthn authentication")
    if client_data.get("origin") != registry.origin or client_data.get("crossOrigin") is True:
        raise ApprovalError("assertion was made for a different origin")
    expected = b64url_encode(hashlib.sha256(canonical_json(dict(signed))).digest())
    if client_data.get("challenge") != expected:
        raise ApprovalError("the signature does not cover this request")
    if len(authenticator_data) < 37:
        raise ApprovalError("authenticator data is truncated")
    if authenticator_data[:32] != hashlib.sha256(registry.rp_id.encode()).digest():
        raise ApprovalError("assertion was made for a different relying party")
    flags = authenticator_data[32]
    if not flags & _FLAG_USER_PRESENT or not flags & _FLAG_USER_VERIFIED:
        raise ApprovalError("assertion lacks user presence and verification")
    message = authenticator_data + hashlib.sha256(client_data_json).digest()
    if not _verify_es256(passkey.public_key_spki, message, signature):
        raise ApprovalError("the passkey signature does not verify")
    return passkey


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--passkeys", type=Path, default=PASSKEYS_PATH)
    options = parser.parse_args(argv)
    try:
        raw = options.approval.read_bytes()
        if len(raw) > 65_536:
            raise ApprovalError("approval too large")
        approval = json.loads(raw)
        if not isinstance(approval, dict):
            raise ApprovalError("approval is not an object")
        passkey = verify(
            approval,
            load_registry(options.passkeys),
            request_id=options.request_id,
            mode=options.mode,
            now=datetime.now(UTC),
        )
    except (OSError, ValueError) as exc:
        print(f"research check NOT approved: {exc}", file=sys.stderr)
        return 1
    print(f"research check approved by passkey {passkey.name} ({passkey.credential_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
