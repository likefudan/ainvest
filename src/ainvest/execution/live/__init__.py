"""v1 live order pipeline (disabled by default).

propose -> swappable approval policy (v1: owner passkey per order)
-> fresh pre-trade risk -> guarded single submit -> unknown => manual review.

See ``docs/live-orders.md``. Nothing in this package enables live trading:
production Live startup is refused in :mod:`ainvest.runtime`, and no Robinhood
write client exists (rh-mcp denies every order tool).
"""

from ainvest.execution.live.guard import LiveGuardRefusal, PasskeyLiveGuard
from ainvest.execution.live.ledger import LiveLedger, LiveOrderRecord
from ainvest.execution.live.service import (
    LiveOrderService,
    LivePipelineError,
    LivePretradeCheck,
    PretradeResult,
)
from ainvest.execution.live.settings import LiveSettings, LiveSettingsError

__all__ = [
    "LiveGuardRefusal",
    "LiveLedger",
    "LiveOrderRecord",
    "LiveOrderService",
    "LivePipelineError",
    "LivePretradeCheck",
    "LiveSettings",
    "LiveSettingsError",
    "PasskeyLiveGuard",
    "PretradeResult",
]
