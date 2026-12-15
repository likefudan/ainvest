"""Trend following with an ATR trailing stop (a chandelier exit).

Rules (SMA(20), SMA(50), ATR(14) and last price from the research packet):

* flat, price above SMA(20) above SMA(50), and re-armed -> BUY to
  ``target_weight``;
* holding, price below ``high_water - atr_multiple * ATR`` -> SELL
  everything (trailing stop), where ``high_water`` is the highest price seen
  since entry;
* holding, SMA(20) back below SMA(50) -> SELL everything (trend reversed);
* otherwise HOLD.

After an exit the strategy waits until the price has been at or below SMA(20)
once before it buys again ("re-armed"), so a stop-out is not bought straight
back the next session. State: ``high_water`` (DECIMAL) while holding,
``rearm`` (BOOLEAN) while flat. Whether the symbol is held comes from
``context.portfolio``. No clock, network or broker access.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import ClassVar, Self

from pydantic import Field, field_validator, model_validator

from ainvest.schemas.common import Weight
from ainvest.schemas.strategy import (
    SignalIntent,
    StrategyContext,
    StrategyState,
    StrategyStateItem,
    StrategyStateValueKind,
)
from ainvest.strategies import StrategyDiagnostics, StrategyParams, StrategyResult
from ainvest.strategies.config import parse_duration
from ainvest.strategies.reference._signals import (
    DEFAULT_SIGNAL_TTL,
    clamp_strength,
    held_quantity,
    last_price,
    make_signal,
    state_boolean,
    state_decimal,
)

_HIGH_WATER = "high_water"
_REARM = "rearm"


class TrendAtrParams(StrategyParams):
    atr_multiple: Decimal = Field(default=Decimal("3"), gt=0, le=10)
    target_weight: Weight = Field(default=Decimal("0.10"), gt=0)
    signal_ttl: timedelta = Field(default=DEFAULT_SIGNAL_TTL)

    @field_validator("signal_ttl", mode="before")
    @classmethod
    def _parse_signal_ttl(cls, value: object) -> object:
        if isinstance(value, (str, timedelta)):
            return parse_duration(value)
        return value

    @model_validator(mode="after")
    def _positive_ttl(self) -> Self:
        if self.signal_ttl <= timedelta(0):
            raise ValueError("signal_ttl must be positive")
        return self


class TrendAtrStrategy:
    """Aligned-trend entries with a volatility-scaled trailing stop."""

    name: ClassVar[str] = "trend_atr"
    version: ClassVar[str] = "1.0.0"
    params_model: ClassVar[type[TrendAtrParams]] = TrendAtrParams

    def __init__(self, params: TrendAtrParams) -> None:
        self._params = params

    def evaluate(self, context: StrategyContext) -> StrategyResult:
        technical = context.research.technical
        fast = None if technical is None else technical.sma_20
        slow = None if technical is None else technical.sma_50
        atr = None if technical is None else technical.atr_14
        if fast is None or slow is None or atr is None:
            return self._result(
                context, SignalIntent.HOLD, "INSUFFICIENT_DATA", {}, state=context.strategy_state
            )
        fast, slow, atr = Decimal(fast), Decimal(slow), Decimal(atr)
        price = last_price(context)
        held = held_quantity(context) > 0
        state = context.strategy_state
        metrics = {
            "sma_20": format(fast, "f"),
            "sma_50": format(slow, "f"),
            "atr_14": format(atr, "f"),
            "last_price": format(price, "f"),
            "held": "true" if held else "false",
        }
        if held:
            stored = state_decimal(state, _HIGH_WATER, strategy=self.name)
            high = max(price, stored) if stored is not None else price
            stop = high - self._params.atr_multiple * atr
            metrics["high_water"] = format(high, "f")
            metrics["stop"] = format(stop, "f")
            if price < stop:
                return self._result(
                    context,
                    SignalIntent.SELL,
                    "ATR_TRAILING_STOP",
                    metrics,
                    strength=Decimal("-1"),
                    state=self._flat_state(context, rearm=False),
                )
            if fast < slow:
                return self._result(
                    context,
                    SignalIntent.SELL,
                    "TREND_REVERSED",
                    metrics,
                    strength=-clamp_strength((slow - fast) / slow * 10),
                    state=self._flat_state(context, rearm=False),
                )
            return self._result(
                context,
                SignalIntent.HOLD,
                "TREND_HOLDING",
                metrics,
                state=self._held_state(context, high),
            )
        rearm = state_boolean(state, _REARM, strategy=self.name)
        armed = rearm is not False or price <= fast
        aligned = price > fast > slow
        if aligned and armed:
            return self._result(
                context,
                SignalIntent.BUY,
                "TREND_ALIGNED",
                metrics,
                strength=clamp_strength((price / slow - 1) * 10),
                state=self._held_state(context, price),
            )
        reason = "TREND_WAIT_REARM" if aligned else "TREND_NOT_ALIGNED"
        return self._result(
            context,
            SignalIntent.HOLD,
            reason,
            metrics,
            state=self._flat_state(context, rearm=armed),
        )

    def _held_state(self, context: StrategyContext, high: Decimal) -> StrategyState:
        return StrategyState(
            strategy=self.name,
            strategy_version=self.version,
            updated_at=context.as_of,
            entries=(
                StrategyStateItem(
                    key=_HIGH_WATER, kind=StrategyStateValueKind.DECIMAL, decimal_value=high
                ),
            ),
        )

    def _flat_state(self, context: StrategyContext, *, rearm: bool) -> StrategyState:
        return StrategyState(
            strategy=self.name,
            strategy_version=self.version,
            updated_at=context.as_of,
            entries=(
                StrategyStateItem(
                    key=_REARM, kind=StrategyStateValueKind.BOOLEAN, boolean_value=rearm
                ),
            ),
        )

    def _result(
        self,
        context: StrategyContext,
        intent: SignalIntent,
        reason: str,
        metrics: dict[str, str],
        *,
        state: StrategyState | None,
        strength: Decimal = Decimal("0"),
    ) -> StrategyResult:
        if intent is SignalIntent.BUY:
            target: Decimal | None = self._params.target_weight
        elif intent is SignalIntent.SELL:
            target = Decimal("0")
        else:
            target = None
        signal = make_signal(
            context,
            strategy=self.name,
            version=self.version,
            intent=intent,
            strength=strength,
            reason=reason,
            target_weight=target,
            ttl=self._params.signal_ttl,
        )
        return StrategyResult(
            signals=(signal,),
            next_state=state,
            diagnostics=StrategyDiagnostics(reason_codes=(reason,), metrics=metrics),
        )
