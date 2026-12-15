"""RSI mean-reversion strategy: buy short-term dips inside an uptrend.

Rules (daily RSI(14), SMA(50) and last price from the research packet):

* flat, RSI at or below ``entry_rsi`` and price above the 50-day SMA
  -> BUY to ``target_weight`` (an oversold pullback in an uptrend);
* holding, RSI back at or above ``exit_rsi`` -> SELL everything (reverted);
* holding, price more than ``trend_stop_pct`` below the 50-day SMA
  -> SELL everything (the uptrend the trade relied on broke);
* otherwise HOLD.

Whether the symbol is held comes from ``context.portfolio``, so the strategy
keeps no state of its own. It never reads a clock, the network or a broker.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import ClassVar, Self

from pydantic import Field, field_validator, model_validator

from ainvest.schemas.common import Weight
from ainvest.schemas.strategy import SignalIntent, StrategyContext
from ainvest.strategies import StrategyDiagnostics, StrategyParams, StrategyResult
from ainvest.strategies.config import parse_duration
from ainvest.strategies.reference._signals import (
    DEFAULT_SIGNAL_TTL,
    clamp_strength,
    held_quantity,
    last_price,
    make_signal,
)


class RsiReversionParams(StrategyParams):
    entry_rsi: Decimal = Field(default=Decimal("30"), gt=0, lt=50)
    exit_rsi: Decimal = Field(default=Decimal("55"), gt=0, lt=100)
    trend_stop_pct: Decimal = Field(default=Decimal("5"), ge=0, le=50)
    target_weight: Weight = Field(default=Decimal("0.10"), gt=0)
    signal_ttl: timedelta = Field(default=DEFAULT_SIGNAL_TTL)

    @field_validator("signal_ttl", mode="before")
    @classmethod
    def _parse_signal_ttl(cls, value: object) -> object:
        if isinstance(value, (str, timedelta)):
            return parse_duration(value)
        return value

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.exit_rsi <= self.entry_rsi:
            raise ValueError("exit_rsi must be > entry_rsi")
        if self.signal_ttl <= timedelta(0):
            raise ValueError("signal_ttl must be positive")
        return self


class RsiReversionStrategy:
    """Oversold-in-uptrend entries, reversion or broken-trend exits."""

    name: ClassVar[str] = "rsi_reversion"
    version: ClassVar[str] = "1.0.0"
    params_model: ClassVar[type[RsiReversionParams]] = RsiReversionParams

    def __init__(self, params: RsiReversionParams) -> None:
        self._params = params

    def evaluate(self, context: StrategyContext) -> StrategyResult:
        technical = context.research.technical
        rsi = None if technical is None or technical.rsi_14 is None else Decimal(technical.rsi_14)
        sma = None if technical is None or technical.sma_50 is None else Decimal(technical.sma_50)
        if rsi is None or sma is None:
            return self._result(context, SignalIntent.HOLD, "INSUFFICIENT_DATA", {})
        price = last_price(context)
        held = held_quantity(context) > 0
        p = self._params
        metrics = {
            "rsi_14": format(rsi, "f"),
            "sma_50": format(sma, "f"),
            "last_price": format(price, "f"),
            "held": "true" if held else "false",
        }
        stop = sma * (1 - p.trend_stop_pct / 100)
        if held:
            if rsi >= p.exit_rsi:
                strength = clamp_strength((rsi - p.exit_rsi) / (100 - p.exit_rsi) + Decimal("0.5"))
                return self._result(
                    context, SignalIntent.SELL, "RSI_REVERTED", metrics, strength=-strength
                )
            if price < stop:
                return self._result(
                    context, SignalIntent.SELL, "RSI_TREND_STOP", metrics, strength=Decimal("-1")
                )
            return self._result(context, SignalIntent.HOLD, "RSI_HOLDING", metrics)
        if rsi <= p.entry_rsi:
            if price > sma:
                strength = clamp_strength((p.entry_rsi - rsi) / p.entry_rsi + Decimal("0.5"))
                return self._result(
                    context, SignalIntent.BUY, "RSI_OVERSOLD_IN_UPTREND", metrics, strength=strength
                )
            return self._result(context, SignalIntent.HOLD, "RSI_OVERSOLD_NO_TREND", metrics)
        return self._result(context, SignalIntent.HOLD, "RSI_NEUTRAL", metrics)

    def _result(
        self,
        context: StrategyContext,
        intent: SignalIntent,
        reason: str,
        metrics: dict[str, str],
        *,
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
            next_state=None,
            diagnostics=StrategyDiagnostics(reason_codes=(reason,), metrics=metrics),
        )
