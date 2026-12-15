"""RSI mean-reversion and trend/ATR reference strategies."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from ainvest.schemas.examples import strategy_context_example
from ainvest.schemas.strategy import (
    SignalIntent,
    StrategyContext,
    StrategyState,
    parse_strategy_context,
)
from ainvest.strategies.reference.rsi_reversion.strategy import (
    RsiReversionParams,
    RsiReversionStrategy,
)
from ainvest.strategies.reference.trend_atr.strategy import TrendAtrParams, TrendAtrStrategy


def _context(
    *,
    price: str,
    sma_20: str | None = "200",
    sma_50: str | None = "190",
    rsi: str | None = "50",
    atr: str | None = "4",
    held: bool = False,
    state: StrategyState | None = None,
) -> StrategyContext:
    payload: dict[str, Any] = deepcopy(strategy_context_example())
    research = payload["research"]
    research["market"]["last_price"] = price
    research["market"]["bid"] = None
    research["market"]["ask"] = None
    research["technical"].update(sma_20=sma_20, sma_50=sma_50, rsi_14=rsi, atr_14=atr)
    positions = payload["portfolio"]["positions"]
    assert any(p["instrument"]["symbol"] == "AAPL" for p in positions)
    if not held:
        # Same position under another symbol keeps the snapshot consistent.
        for p in positions:
            p["instrument"]["symbol"] = "MSFT"
    payload["strategy_state"] = None if state is None else state.model_dump(mode="json")
    return parse_strategy_context(payload)


def _intent(result: Any) -> tuple[SignalIntent, str]:
    signal = result.signals[0]
    return signal.intent, signal.reason_codes[0]


# --- RSI mean reversion ---------------------------------------------------


@pytest.mark.unit
def test_rsi_buys_an_oversold_dip_only_in_an_uptrend() -> None:
    strategy = RsiReversionStrategy(RsiReversionParams())
    result = strategy.evaluate(_context(price="200", rsi="25"))
    assert _intent(result) == (SignalIntent.BUY, "RSI_OVERSOLD_IN_UPTREND")
    signal = result.signals[0]
    assert signal.target_weight == Decimal("0.10") and 0 < signal.strength <= 1
    assert signal.strategy == "rsi_reversion" and result.next_state is None
    below = strategy.evaluate(_context(price="180", rsi="25"))
    assert _intent(below) == (SignalIntent.HOLD, "RSI_OVERSOLD_NO_TREND")
    assert _intent(strategy.evaluate(_context(price="200", rsi="45")))[1] == "RSI_NEUTRAL"


@pytest.mark.unit
def test_rsi_exits_on_reversion_or_broken_trend() -> None:
    strategy = RsiReversionStrategy(RsiReversionParams())
    reverted = strategy.evaluate(_context(price="200", rsi="60", held=True))
    assert _intent(reverted) == (SignalIntent.SELL, "RSI_REVERTED")
    assert reverted.signals[0].target_weight == 0 and reverted.signals[0].strength < 0
    # 5% below the 50-day SMA of 190 is 180.5.
    stopped = strategy.evaluate(_context(price="180", rsi="35", held=True))
    assert _intent(stopped) == (SignalIntent.SELL, "RSI_TREND_STOP")
    holding = strategy.evaluate(_context(price="185", rsi="35", held=True))
    assert _intent(holding) == (SignalIntent.HOLD, "RSI_HOLDING")
    # Held and oversold again: never adds.
    assert _intent(strategy.evaluate(_context(price="200", rsi="20", held=True)))[0] is (
        SignalIntent.HOLD
    )


@pytest.mark.unit
def test_rsi_insufficient_data_and_params() -> None:
    strategy = RsiReversionStrategy(RsiReversionParams())
    assert _intent(strategy.evaluate(_context(price="200", rsi=None)))[1] == "INSUFFICIENT_DATA"
    with pytest.raises(ValidationError):
        RsiReversionParams(entry_rsi=Decimal("40"), exit_rsi=Decimal("35"))
    with pytest.raises(ValidationError):
        RsiReversionParams.model_validate({"unknown": 1})
    ttl = RsiReversionStrategy(RsiReversionParams.model_validate({"signal_ttl": "15m"}))
    signal = ttl.evaluate(_context(price="200", rsi="25")).signals[0]
    assert signal.expires_at - signal.generated_at == timedelta(minutes=15)


# --- Trend + ATR trailing stop --------------------------------------------


@pytest.mark.unit
def test_trend_buys_when_aligned_and_records_the_high_water() -> None:
    strategy = TrendAtrStrategy(TrendAtrParams())
    bought = strategy.evaluate(_context(price="205"))
    assert _intent(bought) == (SignalIntent.BUY, "TREND_ALIGNED")
    assert bought.next_state is not None
    assert bought.next_state.entries[0].key == "high_water"
    assert bought.next_state.entries[0].decimal_value == Decimal("205")
    flat = strategy.evaluate(_context(price="195"))
    assert _intent(flat) == (SignalIntent.HOLD, "TREND_NOT_ALIGNED")


@pytest.mark.unit
def test_trend_trailing_stop_follows_the_high_and_then_waits_to_rearm() -> None:
    strategy = TrendAtrStrategy(TrendAtrParams())
    entry = strategy.evaluate(_context(price="205")).next_state
    higher = strategy.evaluate(_context(price="220", held=True, state=entry))
    assert _intent(higher) == (SignalIntent.HOLD, "TREND_HOLDING")
    assert higher.next_state is not None
    assert higher.next_state.entries[0].decimal_value == Decimal("220")
    # Stop = 220 - 3 * 4 = 208.
    still = strategy.evaluate(_context(price="209", held=True, state=higher.next_state))
    assert _intent(still)[0] is SignalIntent.HOLD
    stopped = strategy.evaluate(_context(price="207", held=True, state=higher.next_state))
    assert _intent(stopped) == (SignalIntent.SELL, "ATR_TRAILING_STOP")
    assert stopped.signals[0].target_weight == 0
    # Still aligned right after the stop: no immediate re-entry ...
    wait = strategy.evaluate(_context(price="206", state=stopped.next_state))
    assert _intent(wait) == (SignalIntent.HOLD, "TREND_WAIT_REARM")
    # ... until the price has been back at or below SMA(20) once.
    reset = strategy.evaluate(_context(price="199", state=wait.next_state))
    assert _intent(reset) == (SignalIntent.HOLD, "TREND_NOT_ALIGNED")
    again = strategy.evaluate(_context(price="206", state=reset.next_state))
    assert _intent(again) == (SignalIntent.BUY, "TREND_ALIGNED")


@pytest.mark.unit
def test_trend_sells_when_the_averages_reverse() -> None:
    strategy = TrendAtrStrategy(TrendAtrParams())
    result = strategy.evaluate(_context(price="190", sma_20="185", sma_50="188", held=True))
    assert _intent(result) == (SignalIntent.SELL, "TREND_REVERSED")


@pytest.mark.unit
def test_trend_ignores_foreign_state_and_keeps_state_on_missing_data() -> None:
    strategy = TrendAtrStrategy(TrendAtrParams())
    foreign = parse_strategy_context(strategy_context_example()).strategy_state
    assert _intent(strategy.evaluate(_context(price="205", state=foreign)))[0] is SignalIntent.BUY
    missing = strategy.evaluate(_context(price="205", atr=None, state=foreign))
    assert _intent(missing)[1] == "INSUFFICIENT_DATA" and missing.next_state == foreign


@pytest.mark.unit
@pytest.mark.parametrize("strategy_cls", [RsiReversionStrategy, TrendAtrStrategy])
def test_signals_are_deterministic(strategy_cls: Any) -> None:
    strategy = strategy_cls(strategy_cls.params_model())
    context = _context(price="205", rsi="25")
    assert strategy.evaluate(context) == strategy.evaluate(context)


@pytest.mark.unit
def test_plugins_are_registered_entry_points() -> None:
    from ainvest.strategies import StrategyRegistry

    registry = StrategyRegistry.load()
    names = {definition.name for definition in registry.list()}
    assert {"moving_average", "rsi_reversion", "trend_atr"} <= names
