"""Shared, deterministic helpers for the reference strategies.

Nothing here reads a clock, opens a connection or touches a broker: signals are
stamped with ``context.as_of`` and identified by a digest of their inputs.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import Decimal

from ainvest.schemas.strategy import (
    SignalIntent,
    StrategyContext,
    StrategyState,
    StrategyStateValueKind,
    TradeSignal,
)

DEFAULT_SIGNAL_TTL: timedelta = timedelta(minutes=30)


def held_quantity(context: StrategyContext) -> Decimal:
    """Quantity of the evaluated symbol in the context portfolio (0 when flat)."""

    return sum(
        (
            position.quantity
            for position in context.portfolio.positions
            if position.instrument.symbol == context.symbol
        ),
        Decimal("0"),
    )


def last_price(context: StrategyContext) -> Decimal:
    return Decimal(context.research.market.last_price)


def clamp_strength(value: Decimal) -> Decimal:
    """Map a non-negative score into ``(0, 1]`` with four decimals."""

    if value >= 1:
        return Decimal("1")
    quantized = value.quantize(Decimal("0.0001"))
    return quantized if quantized > 0 else Decimal("0.0001")


def state_decimal(state: StrategyState | None, key: str, *, strategy: str) -> Decimal | None:
    if state is None or state.strategy != strategy:
        return None
    for item in state.entries:
        if item.key == key and item.kind is StrategyStateValueKind.DECIMAL:
            return None if item.decimal_value is None else Decimal(item.decimal_value)
    return None


def state_boolean(state: StrategyState | None, key: str, *, strategy: str) -> bool | None:
    if state is None or state.strategy != strategy:
        return None
    for item in state.entries:
        if item.key == key and item.kind is StrategyStateValueKind.BOOLEAN:
            return item.boolean_value
    return None


def make_signal(
    context: StrategyContext,
    *,
    strategy: str,
    version: str,
    intent: SignalIntent,
    strength: Decimal,
    reason: str,
    target_weight: Decimal | None,
    ttl: timedelta,
) -> TradeSignal:
    payload = "|".join(
        [
            strategy,
            version,
            context.symbol,
            context.as_of.isoformat(),
            intent.value,
            reason,
            str(context.research.research_id),
        ]
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return TradeSignal(
        signal_id=f"sig_{digest}",
        research_id=context.research.research_id,
        strategy=strategy,
        strategy_version=version,
        symbol=context.symbol,
        intent=intent,
        strength=strength,
        target_weight=target_weight,
        generated_at=context.as_of,
        expires_at=context.as_of + ttl,
        reason_codes=(reason,),
    )
