"""Daily candidate discovery for the scheduled Paper run (no model calls).

Each trading day, before any research is paid for, the daily runner reads the
completed daily bars of the whole reviewed universe in one batch and asks
:func:`screen` which symbols the strategy could act on today:

* **cross up**: the 20-session SMA closed above the 50-session SMA on the
  last completed session after being at or below it the session before.
  These are the only new names that can produce a BUY today, so only they
  are researched (at most ``max_candidates``, strongest 20-session momentum
  first).
* **near cross up**: below, within ``near_cross_pct`` and closing the gap.
  Reported as a watch list only; nothing is spent on them.
* a holding whose last relationship differs from its stored strategy state
  (a SELL can only fire then) is researched; other holdings are not.

Liquidity filters (last close, 20-session average dollar volume) run first.
Everything here is deterministic arithmetic over reads that already happened:
no I/O, no clock, no model. The screen does not grant trading permission: a
candidate must still be in the reviewed instrument reference and on the risk
allowlist, and must pass every proof, research, strategy and risk gate.

Because a symbol seen for the first time would otherwise only initialise the
SMA strategy (and miss the very cross that selected it), :func:`warm_state`
derives the strategy's previous relationship from the bars instead.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Final

from pydantic import Field

from ainvest.execution.robinhood.read_models import HistoricalInterval, HistoricalsRead
from ainvest.orchestrator.daily_sources import session_day
from ainvest.schemas.common import DomainModel
from ainvest.schemas.strategy import StrategyState
from ainvest.strategies.reference.moving_average.strategy import (
    previous_fast_above,
    relationship_state,
)

FAST: Final = 20
SLOW: Final = 50
#: Momentum and liquidity look-back, in completed sessions.
LOOKBACK: Final = 20
#: Most symbols one historicals read may carry with an explicit interval.
HISTORICALS_BATCH: Final = 75
MAX_CANDIDATES: Final = 5


class DiscoveryConfig(DomainModel):
    """Operator thresholds for the daily screen (all optional)."""

    max_candidates: Annotated[int, Field(ge=0, le=MAX_CANDIDATES)] = 3
    min_price: Annotated[Decimal, Field(ge=0, le=100_000)] = Decimal("5")
    min_avg_dollar_volume: Annotated[Decimal, Field(ge=0, le=10**12)] = Decimal("20000000")
    near_cross_pct: Annotated[Decimal, Field(ge=0, le=20)] = Decimal("1")


class Setup(StrEnum):
    CROSS_UP = "cross_up"
    CROSS_DOWN = "cross_down"
    NEAR_CROSS_UP = "near_cross_up"
    ABOVE = "above"
    BELOW = "below"


@dataclass(frozen=True)
class ScreenRow:
    symbol: str
    setup: Setup | None = None
    #: Why the symbol was dropped before scoring, if it was.
    excluded: str | None = None
    fast_above: bool | None = None
    previous_fast_above: bool | None = None
    gap_pct: Decimal | None = None
    momentum_pct: Decimal | None = None
    avg_dollar_volume: Decimal | None = None
    last_close: Decimal | None = None

    def to_json(self) -> dict[str, str]:
        out: dict[str, str] = {"symbol": self.symbol}
        if self.setup is not None:
            out["setup"] = self.setup.value
        if self.excluded is not None:
            out["excluded"] = self.excluded
        for key in ("gap_pct", "momentum_pct"):
            value = getattr(self, key)
            if value is not None:
                out[key] = str(value.quantize(Decimal("0.01")))
        if self.avg_dollar_volume is not None:
            out["avg_dollar_volume_musd"] = str(
                (self.avg_dollar_volume / Decimal(1_000_000)).quantize(Decimal("0.1"))
            )
        return out


@dataclass
class ScreenResult:
    rows: dict[str, ScreenRow] = field(default_factory=dict)
    #: New names to research today, best first.
    candidates: list[str] = field(default_factory=list)
    #: Holdings whose relationship moved against their stored state.
    holdings_triggered: list[str] = field(default_factory=list)
    holdings_quiet: list[str] = field(default_factory=list)
    near: list[str] = field(default_factory=list)

    def summary(self, *, universe: int, limit: int = 10) -> dict[str, Any]:
        excluded: dict[str, int] = {}
        for row in self.rows.values():
            if row.excluded is not None:
                excluded[row.excluded] = excluded.get(row.excluded, 0) + 1
        setups: dict[str, int] = {}
        for row in self.rows.values():
            if row.setup is not None:
                setups[row.setup.value] = setups.get(row.setup.value, 0) + 1
        return {
            "universe": universe,
            "screened": sum(1 for r in self.rows.values() if r.setup is not None),
            "eligible": sum(
                1 for r in self.rows.values() if r.setup is not None and r.excluded is None
            ),
            "excluded": excluded,
            "setups": setups,
            "candidates": [self.rows[s].to_json() for s in self.candidates],
            "holdings_triggered": self.holdings_triggered,
            "holdings_quiet": self.holdings_quiet,
            "near_cross_up": [self.rows[s].to_json() for s in self.near[:limit]],
        }


def batches(symbols: Sequence[str], size: int = HISTORICALS_BATCH) -> list[list[str]]:
    return [list(symbols[i : i + size]) for i in range(0, len(symbols), size)]


def session_closes(
    reads: Iterable[HistoricalsRead], *, symbol: str, sessions: Sequence[date]
) -> tuple[list[Decimal], list[Decimal]] | None:
    """Closes and volumes on exactly ``sessions`` (oldest first), or ``None``."""

    series = [
        s
        for read in reads
        for s in read.series
        if s.instrument.symbol == symbol and s.interval is HistoricalInterval.DAY
    ]
    if len(series) != 1:
        return None
    wanted = set(sessions)
    by_day: dict[date, list[tuple[Decimal, Decimal]]] = {}
    for bar in series[0].bars:
        day = session_day(bar.begins_at)
        if day in wanted:
            by_day.setdefault(day, []).append((bar.close, bar.volume))
    if set(by_day) != wanted or any(len(v) != 1 for v in by_day.values()):
        return None
    ordered = [by_day[day][0] for day in sorted(by_day)]
    return [c for c, _ in ordered], [v for _, v in ordered]


def _sma(values: Sequence[Decimal], window: int) -> Decimal:
    return sum(values[-window:], Decimal(0)) / Decimal(window)


def score(
    symbol: str,
    closes: Sequence[Decimal],
    volumes: Sequence[Decimal],
    config: DiscoveryConfig,
) -> ScreenRow:
    """Setup and metrics; ``excluded`` only bars a symbol from being a candidate."""

    if len(closes) < max(SLOW, LOOKBACK) + 1:
        return ScreenRow(symbol=symbol, excluded="history_short")
    last = closes[-1]
    dollar = [c * v for c, v in zip(closes[-LOOKBACK:], volumes[-LOOKBACK:], strict=True)]
    avg_dollar = sum(dollar, Decimal(0)) / Decimal(LOOKBACK)
    fast, slow = _sma(closes, FAST), _sma(closes, SLOW)
    prev_fast, prev_slow = _sma(closes[:-1], FAST), _sma(closes[:-1], SLOW)
    above, prev_above = fast > slow, prev_fast > prev_slow
    gap = (fast / slow - 1) * 100
    prev_gap = (prev_fast / prev_slow - 1) * 100
    momentum = (last / closes[-LOOKBACK - 1] - 1) * 100
    if above and not prev_above:
        setup = Setup.CROSS_UP
    elif prev_above and not above:
        setup = Setup.CROSS_DOWN
    elif not above and -gap <= config.near_cross_pct and gap > prev_gap:
        setup = Setup.NEAR_CROSS_UP
    else:
        setup = Setup.ABOVE if above else Setup.BELOW
    excluded = None
    if last < config.min_price:
        excluded = "price_below_min"
    elif avg_dollar < config.min_avg_dollar_volume:
        excluded = "illiquid"
    return ScreenRow(
        symbol=symbol,
        setup=setup,
        excluded=excluded,
        fast_above=above,
        previous_fast_above=prev_above,
        gap_pct=gap,
        momentum_pct=momentum,
        avg_dollar_volume=avg_dollar,
        last_close=last,
    )


def screen(
    reads: Sequence[HistoricalsRead],
    *,
    universe: Sequence[str],
    always: Sequence[str],
    held: Sequence[str],
    stored_states: Mapping[str, StrategyState],
    extra: Sequence[str] = (),
    sessions: Sequence[date],
    config: DiscoveryConfig,
) -> ScreenResult:
    """Score every symbol and pick today's research list (see module docs)."""

    result = ScreenResult()
    # ``extra`` (names from Robinhood lists outside the universe) is scored for
    # the pending-approval queue only; it never becomes a candidate here.
    for symbol in dict.fromkeys([*universe, *always, *held, *extra]):
        data = session_closes(reads, symbol=symbol, sessions=sessions)
        if data is None:
            result.rows[symbol] = ScreenRow(symbol=symbol, excluded="history_unavailable")
            continue
        result.rows[symbol] = score(symbol, *data, config)

    for symbol in held:
        if symbol in always:
            continue
        row = result.rows[symbol]
        stored = previous_fast_above(stored_states.get(symbol))
        # Unknown data or state: research it rather than miss an exit.
        if row.fast_above is None or stored is None or stored != row.fast_above:
            result.holdings_triggered.append(symbol)
        else:
            result.holdings_quiet.append(symbol)

    taken = set(always) | set(held)
    pool = [
        row
        for symbol in universe
        if symbol not in taken
        and (row := result.rows[symbol]).setup is not None
        and row.excluded is None
    ]

    def strongest(row: ScreenRow) -> tuple[Decimal, str]:
        return (-(row.momentum_pct or Decimal(0)), row.symbol)

    crosses = sorted((r for r in pool if r.setup is Setup.CROSS_UP), key=strongest)
    result.candidates = [r.symbol for r in crosses[: config.max_candidates]]
    near = sorted(
        (r for r in pool if r.setup is Setup.NEAR_CROSS_UP),
        key=lambda r: (-(r.gap_pct or Decimal(0)), r.symbol),
    )
    result.near = [r.symbol for r in near]
    return result


def warm_state(row: ScreenRow | None, *, as_of: datetime) -> StrategyState | None:
    """The SMA relationship one session before the last, as strategy state."""

    if row is None or row.previous_fast_above is None:
        return None
    return relationship_state(fast_above=row.previous_fast_above, as_of=as_of)


__all__ = [
    "HISTORICALS_BATCH",
    "DiscoveryConfig",
    "ScreenResult",
    "ScreenRow",
    "Setup",
    "batches",
    "score",
    "screen",
    "session_closes",
    "warm_state",
]
