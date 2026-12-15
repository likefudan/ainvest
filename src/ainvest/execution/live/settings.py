"""Live pipeline settings: disabled unless the owner turns every switch on.

Loaded from the ``live:`` section of a local YAML file on the Mac (never from
the repository). A missing file or section means *disabled*. ``enabled: true``
alone is not enough: the guard also needs a same-day arm file, no kill switch,
enough registered passkeys, and the runtime refuses production Live mode until
the owner flips that gate in code review (``start_runtime``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from ainvest.approval.mandate import TradingMandate
from ainvest.schemas.common import parse_decimal

DEFAULT_SITE_URL: Final = "https://trading.llmat.dev"
ARM_FILE: Final = "LIVE_ARMED"
KILL_SWITCH_FILE: Final = "KILL_SWITCH"


class LiveSettingsError(ValueError):
    """The live section is malformed. Malformed always means disabled."""


@dataclass(frozen=True, slots=True)
class LiveSettings:
    enabled: bool = False
    site_url: str = DEFAULT_SITE_URL
    passkey_registry: Path | None = None
    min_passkeys: int = 2
    approval_ttl: timedelta = timedelta(minutes=30)
    symbols: frozenset[str] = frozenset()
    max_order_notional: Decimal = Decimal("0")
    max_daily_notional: Decimal = Decimal("0")
    max_orders_per_day: int = 1
    shadow_mandate: TradingMandate | None = None

    @classmethod
    def disabled(cls) -> LiveSettings:
        return cls()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> LiveSettings:
        if not data:
            return cls.disabled()
        known = {
            "enabled",
            "site_url",
            "passkey_registry",
            "min_passkeys",
            "approval_ttl_minutes",
            "symbols",
            "max_order_notional",
            "max_daily_notional",
            "max_orders_per_day",
            "shadow_mandate",
        }
        unknown = set(data) - known
        if unknown:
            raise LiveSettingsError(f"unknown live settings: {sorted(unknown)}")
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            raise LiveSettingsError("live.enabled must be true or false")
        site_url = str(data.get("site_url", DEFAULT_SITE_URL))
        if not site_url.startswith("https://"):
            raise LiveSettingsError("live.site_url must be https")
        min_passkeys = int(data.get("min_passkeys", 2))
        if min_passkeys < 2:
            # design.md / P05-T2: at least two recovery-capable credentials.
            raise LiveSettingsError("live.min_passkeys cannot be below 2")
        ttl = int(data.get("approval_ttl_minutes", 30))
        if not 1 <= ttl <= 360:
            raise LiveSettingsError("live.approval_ttl_minutes must be 1..360")
        orders = int(data.get("max_orders_per_day", 1))
        if not 1 <= orders <= 20:
            raise LiveSettingsError("live.max_orders_per_day must be 1..20")
        registry = data.get("passkey_registry")
        mandate = data.get("shadow_mandate")
        settings = cls(
            enabled=enabled,
            site_url=site_url,
            passkey_registry=Path(str(registry)).expanduser() if registry else None,
            min_passkeys=min_passkeys,
            approval_ttl=timedelta(minutes=ttl),
            symbols=frozenset(str(s).upper() for s in data.get("symbols", ())),
            max_order_notional=parse_decimal(data.get("max_order_notional", "0")),
            max_daily_notional=parse_decimal(data.get("max_daily_notional", "0")),
            max_orders_per_day=orders,
            shadow_mandate=TradingMandate.from_mapping(mandate) if mandate else None,
        )
        if settings.enabled:
            problems = settings.enablement_problems()
            if problems:
                raise LiveSettingsError("live.enabled is true but " + "; ".join(problems))
        return settings

    def enablement_problems(self) -> list[str]:
        problems: list[str] = []
        if self.passkey_registry is None:
            problems.append("passkey_registry is not set")
        if not self.symbols:
            problems.append("symbols allowlist is empty")
        if self.max_order_notional <= 0:
            problems.append("max_order_notional must be positive")
        if self.max_daily_notional <= 0:
            problems.append("max_daily_notional must be positive")
        if self.max_order_notional > self.max_daily_notional:
            problems.append("max_order_notional exceeds max_daily_notional")
        return problems


__all__ = [
    "ARM_FILE",
    "DEFAULT_SITE_URL",
    "KILL_SWITCH_FILE",
    "LiveSettings",
    "LiveSettingsError",
]
