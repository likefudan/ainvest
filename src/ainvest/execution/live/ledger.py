"""Durable per-order records for the live pipeline (one JSON file per order).

The live pipeline is asynchronous: a proposal waits minutes for the owner's
passkey, then runs a fresh pre-trade check and submits. Every state change is
written (atomically, owner-only) *before* the action that follows it, so a
crash can never lose an approval's single use or turn into a second submit:

* a record found in ``SUBMITTING`` after a restart is treated as an unknown
  submit outcome and goes to ``MANUAL_REVIEW``; it is never submitted again.
* an approval is consumed by the ``APPROVED -> SUBMITTING`` (or
  ``PRE_TRADE_REJECTED``) write; the same record cannot be submitted twice.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from ainvest.execution.state_machine import OrderLifecycleState, is_order_transition_allowed
from ainvest.schemas.common import ensure_utc, parse_decimal

LEDGER_DIR: Final = "live-orders"
SIGN_COUNTS_FILE: Final = "live-passkey-sign-counts.json"

# Records in these states still need the pipeline's attention.
OPEN_STATES: Final = frozenset(
    {
        OrderLifecycleState.APPROVAL_PENDING,
        OrderLifecycleState.APPROVED,
        OrderLifecycleState.SUBMITTING,
        OrderLifecycleState.SUBMIT_UNKNOWN,
        OrderLifecycleState.RECONCILING,
    }
)
# States that count against the daily budget: anything that may have reached
# the broker, plus approved orders about to be submitted.
BUDGET_STATES: Final = frozenset(
    {
        OrderLifecycleState.APPROVED,
        OrderLifecycleState.SUBMITTING,
        OrderLifecycleState.SUBMITTED,
        OrderLifecycleState.SUBMIT_UNKNOWN,
        OrderLifecycleState.RECONCILING,
        OrderLifecycleState.MANUAL_REVIEW,
        OrderLifecycleState.PARTIALLY_FILLED,
        OrderLifecycleState.FILLED,
    }
)


class LedgerError(RuntimeError):
    pass


def write_private(path: Path, text: str) -> None:
    """Atomic owner-only (0600) write in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass(slots=True)
class LiveOrderRecord:
    request_id: str
    trading_day: date
    state: OrderLifecycleState
    proposal: dict[str, Any]
    request: dict[str, Any]
    policy: str
    issued_at: datetime
    approval_expires_at: datetime
    client_order_id: str
    history: list[dict[str, Any]] = field(default_factory=list)
    approval_event: dict[str, Any] | None = None
    assertion_digest: str | None = None
    shadow_mandate: dict[str, Any] | None = None
    pretrade: dict[str, Any] | None = None
    broker_order_id: str | None = None
    detail: str | None = None

    @property
    def maximum_notional(self) -> Decimal:
        return parse_decimal(self.proposal["maximum_notional"])

    def move(self, target: OrderLifecycleState, *, at: datetime, note: str | None = None) -> None:
        if not is_order_transition_allowed(self.state, target):
            raise LedgerError(f"illegal live transition {self.state.value} -> {target.value}")
        self.history.append(
            {
                "from": self.state.value,
                "to": target.value,
                "at": ensure_utc(at).isoformat(),
                **({"note": note} if note else {}),
            }
        )
        self.state = target
        if note:
            self.detail = note

    def to_json(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "trading_day": self.trading_day.isoformat(),
            "state": self.state.value,
            "proposal": self.proposal,
            "request": self.request,
            "policy": self.policy,
            "issued_at": ensure_utc(self.issued_at).isoformat(),
            "approval_expires_at": ensure_utc(self.approval_expires_at).isoformat(),
            "client_order_id": self.client_order_id,
            "history": self.history,
            "approval_event": self.approval_event,
            "assertion_digest": self.assertion_digest,
            "shadow_mandate": self.shadow_mandate,
            "pretrade": self.pretrade,
            "broker_order_id": self.broker_order_id,
            "detail": self.detail,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> LiveOrderRecord:
        return cls(
            request_id=str(data["request_id"]),
            trading_day=date.fromisoformat(str(data["trading_day"])),
            state=OrderLifecycleState(str(data["state"])),
            proposal=dict(data["proposal"]),
            request=dict(data["request"]),
            policy=str(data["policy"]),
            issued_at=datetime.fromisoformat(str(data["issued_at"])),
            approval_expires_at=datetime.fromisoformat(str(data["approval_expires_at"])),
            client_order_id=str(data["client_order_id"]),
            history=list(data.get("history", [])),
            approval_event=data.get("approval_event"),
            assertion_digest=data.get("assertion_digest"),
            shadow_mandate=data.get("shadow_mandate"),
            pretrade=data.get("pretrade"),
            broker_order_id=data.get("broker_order_id"),
            detail=data.get("detail"),
        )


@dataclass(frozen=True, slots=True)
class LiveLedger:
    state_dir: Path

    @property
    def directory(self) -> Path:
        return self.state_dir / LEDGER_DIR

    def _path(self, request_id: str) -> Path:
        if not request_id.isalnum():
            raise LedgerError("bad request id")
        return self.directory / f"{request_id}.json"

    def save(self, record: LiveOrderRecord) -> None:
        write_private(
            self._path(record.request_id),
            json.dumps(record.to_json(), indent=1, sort_keys=True),
        )

    def create(self, record: LiveOrderRecord) -> None:
        if self._path(record.request_id).exists():
            raise LedgerError("live order record already exists")
        self.save(record)

    def load(self, request_id: str) -> LiveOrderRecord:
        return LiveOrderRecord.from_json(json.loads(self._path(request_id).read_text("utf-8")))

    def records(self) -> Iterator[LiveOrderRecord]:
        if not self.directory.is_dir():
            return
        for path in sorted(self.directory.glob("*.json")):
            yield LiveOrderRecord.from_json(json.loads(path.read_text("utf-8")))

    def for_proposal(self, proposal_id: str) -> LiveOrderRecord | None:
        for record in self.records():
            if record.proposal.get("proposal_id") == proposal_id:
                return record
        return None

    def budget_used(self, trading_day: date) -> tuple[int, Decimal]:
        """(orders, notional) on ``trading_day`` that count against the budget."""
        count, total = 0, Decimal("0")
        for record in self.records():
            if record.trading_day == trading_day and record.state in BUDGET_STATES:
                count += 1
                total += record.maximum_notional
        return count, total

    def used_counters(self) -> dict[str, frozenset[int]]:
        path = self.state_dir / SIGN_COUNTS_FILE
        if not path.exists():
            return {}
        data = json.loads(path.read_text("utf-8"))
        return {str(k): frozenset(int(v) for v in values) for k, values in data.items()}

    def record_counter(self, credential_id: str, counter: int) -> None:
        """Remember a non-zero WebAuthn counter so it cannot be used again."""
        if counter == 0:
            return
        data = {k: sorted(v) for k, v in self.used_counters().items()}
        seen = data.setdefault(credential_id, [])
        if counter not in seen:
            seen.append(counter)
        data[credential_id] = sorted(seen)[-1000:]
        write_private(self.state_dir / SIGN_COUNTS_FILE, json.dumps(data, sort_keys=True))
