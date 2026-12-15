"""Trend-following reference strategy with an ATR trailing stop."""

from ainvest.strategies.reference.trend_atr.plugin import METADATA, plugin
from ainvest.strategies.reference.trend_atr.strategy import TrendAtrParams, TrendAtrStrategy

__all__ = ["METADATA", "TrendAtrParams", "TrendAtrStrategy", "plugin"]
