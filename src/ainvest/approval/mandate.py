"""Shadow trading mandate: record whether a mandate *would* approve an order.

v2 of the plan replaces per-order passkey approval with an owner-signed
"trading mandate". Before anyone relies on that, v1 runs the mandate in
shadow: for every live request the pipeline stores this module's verdict next
to the owner's real decision. Agreement over weeks is the evidence for (or
against) moving on.

This module never approves anything and produces no ``ApprovalEvent``. The
mandate here is a plain local config; in v2 it would itself be passkey-signed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ainvest.schemas.common import ensure_utc, parse_decimal
from ainvest.schemas.orders import OrderProposal


@dataclass(frozen=True, slots=True)
class TradingMandate:
    """Limits a mandate would enforce (plan doc, section "v2")."""

    mandate_id: str
    valid_from: date
    valid_until: date
    max_order_notional: Decimal
    max_daily_notional: Decimal
    symbols: frozenset[str]
    strategies: frozenset[str]  # "name@version"
    order_types: frozenset[str] = frozenset({"LIMIT"})
    time_in_force: frozenset[str] = frozenset({"DAY"})

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> TradingMandate:
        mandate = cls(
            mandate_id=str(data["mandate_id"]),
            valid_from=date.fromisoformat(str(data["valid_from"])),
            valid_until=date.fromisoformat(str(data["valid_until"])),
            max_order_notional=parse_decimal(data["max_order_notional"]),
            max_daily_notional=parse_decimal(data["max_daily_notional"]),
            symbols=frozenset(str(s).upper() for s in data["symbols"]),
            strategies=frozenset(str(s) for s in data["strategies"]),
        )
        if mandate.valid_until < mandate.valid_from:
            raise ValueError("mandate valid_until precedes valid_from")
        if mandate.max_order_notional <= 0 or mandate.max_daily_notional <= 0:
            raise ValueError("mandate limits must be positive")
        return mandate


@dataclass(frozen=True, slots=True)
class MandateVerdict:
    mandate_id: str
    would_approve: bool
    reasons: tuple[str, ...]

    def as_record(self) -> dict[str, Any]:
        return {
            "mandate_id": self.mandate_id,
            "would_approve": self.would_approve,
            "reasons": list(self.reasons),
        }


def evaluate_mandate(
    mandate: TradingMandate,
    proposal: OrderProposal,
    *,
    now: datetime,
    approved_notional_today: Decimal,
) -> MandateVerdict:
    """Shadow verdict only. Every failed condition is listed, not just the first."""
    reasons: list[str] = []
    today = ensure_utc(now).date()
    if not mandate.valid_from <= today <= mandate.valid_until:
        reasons.append("mandate_not_in_force")
    if proposal.symbol.upper() not in mandate.symbols:
        reasons.append("symbol_not_in_mandate")
    if f"{proposal.strategy}@{proposal.strategy_version}" not in mandate.strategies:
        reasons.append("strategy_not_in_mandate")
    if proposal.order_type.value not in mandate.order_types:
        reasons.append("order_type_not_in_mandate")
    if proposal.time_in_force.value not in mandate.time_in_force:
        reasons.append("time_in_force_not_in_mandate")
    if proposal.maximum_notional > mandate.max_order_notional:
        reasons.append("order_notional_over_mandate")
    if approved_notional_today + proposal.maximum_notional > mandate.max_daily_notional:
        reasons.append("daily_notional_over_mandate")
    return MandateVerdict(
        mandate_id=mandate.mandate_id,
        would_approve=not reasons,
        reasons=tuple(reasons),
    )


__all__ = ["MandateVerdict", "TradingMandate", "evaluate_mandate"]
