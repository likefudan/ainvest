"""RSI mean-reversion reference strategy (buy oversold dips in an uptrend)."""

from ainvest.strategies.reference.rsi_reversion.plugin import METADATA, plugin
from ainvest.strategies.reference.rsi_reversion.strategy import (
    RsiReversionParams,
    RsiReversionStrategy,
)

__all__ = ["METADATA", "RsiReversionParams", "RsiReversionStrategy", "plugin"]
