"""Passkey approval for the real-Claude research check (openssl-backed keys)."""

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "research_run_approval.py"
RP_ID = "trading.llmat.dev"
ORIGIN = "https://trading.llmat.dev"
NOW = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
REQUEST = "0123456789abcdef"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("research_run_approval", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


approval_mod = _module()


class Key:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.pem = tmp / "key.pem"
        subprocess.run(
            (
                "openssl",
                "ecparam",
                "-name",
                "prime256v1",
                "-genkey",
                "-noout",
                "-out",
                str(self.pem),
            ),
            check=True,
            capture_output=True,
        )
        self.spki = subprocess.run(
            ("openssl", "ec", "-in", str(self.pem), "-pubout", "-outform", "DER"),
            check=True,
            capture_output=True,
        ).stdout
        self.credential_id = approval_mod.b64url_encode(hashlib.sha256(self.spki).digest()[:16])

    def registry(self) -> Any:
        return approval_mod.PasskeyRegistry(
            RP_ID, ORIGIN, (approval_mod.Passkey(self.credential_id, "owner", self.spki),)
        )

    def approve(
        self, signed: dict[str, Any], *, origin: str = ORIGIN, flags: int = 0x05
    ) -> dict[str, Any]:
        challenge = approval_mod.b64url_encode(
            hashlib.sha256(approval_mod.canonical_json(signed)).digest()
        )
        client = json.dumps(
            {"type": "webauthn.get", "challenge": challenge, "origin": origin}
        ).encode()
        auth = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + b"\0\0\0\1"
        message = self.tmp / "message.bin"
        message.write_bytes(auth + hashlib.sha256(client).digest())
        signature = subprocess.run(
            ("openssl", "dgst", "-sha256", "-sign", str(self.pem), str(message)),
            check=True,
            capture_output=True,
        ).stdout
        return {
            "format": "ainvest-research-run/1",
            "signed": signed,
            "assertion": {
                "credential_id": self.credential_id,
                "authenticator_data": approval_mod.b64url_encode(auth),
                "client_data_json": approval_mod.b64url_encode(client),
                "signature": approval_mod.b64url_encode(signature),
            },
        }


def _signed(**overrides: str) -> dict[str, Any]:
    signed = {
        "kind": "research_live_check",
        "repo": "likefudan/ainvest",
        "request_id": REQUEST,
        "mode": "wiring",
        "issued_at": "2026-12-13T00:55:00Z",
    }
    signed.update(overrides)
    return signed


def test_valid_approval_verifies(tmp_path: Path) -> None:
    key = Key(tmp_path)
    passkey = approval_mod.verify(
        key.approve(_signed()), key.registry(), request_id=REQUEST, mode="wiring", now=NOW
    )
    assert passkey.name == "owner"


@pytest.mark.parametrize(
    ("signed", "request_id", "mode", "now"),
    [
        (_signed(), REQUEST, "suite", NOW),  # mode differs from signature
        (_signed(), "fedcba9876543210", "wiring", NOW),  # different request
        (_signed(repo="likefudan/rh-mcp"), REQUEST, "wiring", NOW),
        (_signed(kind="permission_change"), REQUEST, "wiring", NOW),
        (_signed(), REQUEST, "wiring", NOW + timedelta(minutes=30)),  # stale
        (_signed(issued_at="2026-12-13T02:00:00Z"), REQUEST, "wiring", NOW),  # future
        (_signed(issued_at="2026-12-13T00:55:00"), REQUEST, "wiring", NOW),  # naive time
        (_signed(), "NOT-HEX", "wiring", NOW),
    ],
)
def test_mismatched_or_stale_requests_are_refused(
    tmp_path: Path, signed: dict[str, Any], request_id: str, mode: str, now: datetime
) -> None:
    key = Key(tmp_path)
    with pytest.raises(approval_mod.ApprovalError):
        approval_mod.verify(
            key.approve(signed), key.registry(), request_id=request_id, mode=mode, now=now
        )


def test_tampered_or_foreign_signatures_are_refused(tmp_path: Path) -> None:
    key = Key(tmp_path)
    (tmp_path / "other").mkdir()
    other = Key(tmp_path / "other")
    good = key.approve(_signed())
    tampered = json.loads(json.dumps(good))
    tampered["signed"]["mode"] = "suite"
    for bad, mode in (
        (tampered, "suite"),
        (key.approve(_signed(), origin="https://evil.example"), "wiring"),
        (key.approve(_signed(), flags=0x01), "wiring"),  # no user verification
        (other.approve(_signed()), "wiring"),  # unregistered key
        ({**good, "format": "rh-mcp-review-approval/1"}, "wiring"),
        ({**good, "signed": {**good["signed"], "extra": "x"}}, "wiring"),
    ):
        with pytest.raises(approval_mod.ApprovalError):
            approval_mod.verify(bad, key.registry(), request_id=REQUEST, mode=mode, now=NOW)
    sig = good["assertion"]["signature"]
    flipped = base64.urlsafe_b64encode(bytes([b ^ 1 for b in approval_mod.b64url_decode(sig)]))
    broken = {**good, "assertion": {**good["assertion"], "signature": flipped.decode()}}
    with pytest.raises(approval_mod.ApprovalError):
        approval_mod.verify(broken, key.registry(), request_id=REQUEST, mode="wiring", now=NOW)


def test_committed_registry_matches_the_site() -> None:
    registry = approval_mod.load_registry()
    assert registry.rp_id == RP_ID and registry.origin == ORIGIN
    assert registry.passkeys


def test_cli_rejects_unsigned_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "approval.json"
    path.write_text("{}", encoding="utf-8")
    code = approval_mod.main(["--approval", str(path), "--request-id", REQUEST, "--mode", "wiring"])
    assert code == 1 and "NOT approved" in capsys.readouterr().err
