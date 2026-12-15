"""pluggy plugin entry for the RSI mean-reversion reference strategy."""

from __future__ import annotations

from ainvest.strategies import PluginMetadata, StrategyDefinition, hookimpl
from ainvest.strategies.reference.rsi_reversion.strategy import RsiReversionStrategy

METADATA = PluginMetadata(
    plugin_id="rsi_reversion",
    plugin_version="1.0.0",
    ainvest_strategy_api=">=1.0.0,<2.0.0",
    source_commit="local",
    owner="ainvest",
    repository="src/ainvest/strategies/reference/rsi_reversion",
)


class RsiReversionPlugin:
    """Declares strategy definitions only; never evaluates on import."""

    metadata = METADATA

    @hookimpl
    def strategy_definitions(self) -> list[StrategyDefinition]:
        return [StrategyDefinition.from_type(RsiReversionStrategy, metadata=METADATA)]


plugin = RsiReversionPlugin()
