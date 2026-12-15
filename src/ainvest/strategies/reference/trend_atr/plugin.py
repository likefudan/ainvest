"""pluggy plugin entry for the trend-following ATR-stop reference strategy."""

from __future__ import annotations

from ainvest.strategies import PluginMetadata, StrategyDefinition, hookimpl
from ainvest.strategies.reference.trend_atr.strategy import TrendAtrStrategy

METADATA = PluginMetadata(
    plugin_id="trend_atr",
    plugin_version="1.0.0",
    ainvest_strategy_api=">=1.0.0,<2.0.0",
    source_commit="local",
    owner="ainvest",
    repository="src/ainvest/strategies/reference/trend_atr",
)


class TrendAtrPlugin:
    """Declares strategy definitions only; never evaluates on import."""

    metadata = METADATA

    @hookimpl
    def strategy_definitions(self) -> list[StrategyDefinition]:
        return [StrategyDefinition.from_type(TrendAtrStrategy, metadata=METADATA)]


plugin = TrendAtrPlugin()
