"""Per-strategy shadow books: a daily-bar track record for every reference strategy.

The scheduled Paper account is driven by one strategy (the SMA crossover). To
compare strategies on the same days and the same names before any of them is
trusted with the Paper account, each reference strategy also runs a *shadow
book*: a virtual cash account (default USD 10,000) that trades the screened
names on completed daily bars only.

Each completed session ``s`` is processed once, in order:

1. orders signalled at the previous session's close fill at ``s``'s open,
   sells first, then buys strongest first, with the same costs as the Paper
   account (5 bps half spread + 5 bps slippage against the trade, 10 bps fee);
2. positions are marked to ``s``'s close and one equity point is recorded;
3. every strategy is evaluated at ``s``'s close with indicators computed from
   bars up to ``s`` only, and BUY/SELL signals become orders for the next open.

So a signal never trades on the bar that produced it (no look-ahead), the
books need no quotes, no research and no model calls (zero research cost),
and a missed day is caught up from the bars on the next run.

Books are simulation only: nothing here builds an order proposal, talks to a
broker or changes the Paper account. Strategies are first-party reference
code evaluated in-process (the allowlist below); third-party plugins are never
loaded here, they would only ever run in the isolated worker.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from importlib import import_module
from typing import Annotated, Any, Final, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import Field

from ainvest.execution.robinhood.read_models import HistoricalInterval, HistoricalsRead
from ainvest.orchestrator.daily_sources import session_day
from ainvest.schemas.common import (
    AssetType,
    DomainModel,
    InstrumentIdentity,
    Provenance,
    canonicalize_decimal,
)
from ainvest.schemas.market import ResearchMarketSection, TechnicalIndicators
from ainvest.schemas.portfolio import (
    AccountScope,
    ExposureSnapshot,
    PortfolioSnapshot,
    PositionSnapshot,
)
from ainvest.schemas.research import ResearchPacket
from ainvest.schemas.strategy import SignalIntent, StrategyContext, StrategyState
from ainvest.strategies import StrategyResult
from ainvest.strategies.reference.moving_average.strategy import (
    MovingAverageParams,
    MovingAverageStrategy,
)
from ainvest.strategies.reference.rsi_reversion.strategy import (
    RsiReversionParams,
    RsiReversionStrategy,
)
from ainvest.strategies.reference.trend_atr.strategy import TrendAtrParams, TrendAtrStrategy

_ET: Final = ZoneInfo("America/New_York")
BOOK_SOURCE: Final = "ainvest.strategy_books"
#: Same Paper costs as the scheduled account (bps of notional).
HALF_SPREAD_BPS: Final = Decimal("5")
SLIPPAGE_BPS: Final = Decimal("5")
FEE_BPS: Final = Decimal("10")
CASH_RESERVE_WEIGHT: Final = Decimal("0.05")
QUANTITY_STEP: Final = Decimal("0.000001")
MIN_NOTIONAL: Final = Decimal("1")
MAX_TRADES: Final = 2000
MAX_CURVE: Final = 2600
_MONEY: Final = Decimal("0.000001")
_INDICATOR: Final = Decimal("0.00000001")
_BPS: Final = Decimal("10000")


class _Strategy(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def version(self) -> str: ...

    def evaluate(self, context: StrategyContext) -> StrategyResult: ...


def _reference_strategies() -> dict[str, _Strategy]:
    return {
        MovingAverageStrategy.name: MovingAverageStrategy(MovingAverageParams()),
        RsiReversionStrategy.name: RsiReversionStrategy(RsiReversionParams()),
        TrendAtrStrategy.name: TrendAtrStrategy(TrendAtrParams()),
    }


#: First-party strategies a shadow book may run, by name.
REFERENCE_STRATEGIES: Final = tuple(_reference_strategies())

StrategyName = Literal["moving_average", "rsi_reversion", "trend_atr"]


class StrategyBooksConfig(DomainModel):
    """Operator switches for the shadow books (all optional)."""

    enabled: bool = True
    strategies: Annotated[tuple[StrategyName, ...], Field(min_length=1, max_length=8)] = (
        "moving_average",
        "rsi_reversion",
        "trend_atr",
    )
    opening_cash: Annotated[Decimal, Field(gt=0, le=10_000_000)] = Decimal("10000")


def _money(value: Decimal) -> Decimal:
    return canonicalize_decimal(value.quantize(_MONEY, rounding=ROUND_HALF_EVEN))


class BookPosition(DomainModel):
    symbol: str
    quantity: Annotated[Decimal, Field(gt=0)]
    average_cost: Annotated[Decimal, Field(gt=0)]
    last_price: Annotated[Decimal, Field(gt=0)]
    opened: date


class BookOrder(DomainModel):
    symbol: str
    side: Literal["BUY", "SELL"]
    target_weight: Annotated[Decimal, Field(ge=0, le=1)]
    strength: Decimal
    reason: str
    signalled: date


class BookTrade(DomainModel):
    session: date
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: Annotated[Decimal, Field(gt=0)]
    price: Annotated[Decimal, Field(gt=0)]
    fee: Annotated[Decimal, Field(ge=0)]
    realized_pnl: Decimal
    reason: str


class CurvePoint(DomainModel):
    session: date
    equity: Decimal
    cash: Decimal
    positions: Annotated[int, Field(ge=0)]


class StrategyBook(DomainModel):
    strategy: str
    strategy_version: str
    opening_cash: Annotated[Decimal, Field(gt=0)]
    cash: Annotated[Decimal, Field(ge=0)]
    started: date
    last_session: date
    positions: tuple[BookPosition, ...] = ()
    pending: tuple[BookOrder, ...] = ()
    trades: tuple[BookTrade, ...] = ()
    curve: tuple[CurvePoint, ...] = ()
    states: dict[str, StrategyState] = Field(default_factory=dict)

    def position(self, symbol: str) -> BookPosition | None:
        return next((p for p in self.positions if p.symbol == symbol), None)

    def equity(self, prices: Mapping[str, Decimal] | None = None) -> Decimal:
        prices = prices or {}
        return _money(
            self.cash
            + sum(
                (p.quantity * prices.get(p.symbol, p.last_price) for p in self.positions),
                Decimal("0"),
            )
        )


@dataclass(frozen=True)
class DailyBar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def session_bars(
    reads: Iterable[HistoricalsRead], *, symbol: str, sessions: Sequence[date]
) -> list[DailyBar]:
    """Daily bars of ``symbol`` on ``sessions``, oldest first, from the first
    session with a bar and with no gap after it; ``[]`` when unusable."""

    series = [
        s
        for read in reads
        for s in read.series
        if s.instrument.symbol == symbol and s.interval is HistoricalInterval.DAY
    ]
    if len(series) != 1:
        return []
    wanted = set(sessions)
    by_day: dict[date, list[DailyBar]] = {}
    for bar in series[0].bars:
        day = session_day(bar.begins_at)
        if day in wanted:
            by_day.setdefault(day, []).append(DailyBar(day, bar.open, bar.high, bar.low, bar.close))
    if any(len(v) != 1 for v in by_day.values()):
        return []
    ordered = [day for day in sessions if day in by_day]
    if not ordered:
        return []
    # A gap inside the window would silently shift every indicator.
    first = sessions.index(ordered[0])
    if list(sessions[first:]) != ordered:
        return []
    return [by_day[day][0] for day in ordered]


def _indicator(value: float) -> Decimal | None:
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return Decimal(str(value)).quantize(_INDICATOR)


def technicals(symbol: str, bars: Sequence[DailyBar], at: datetime) -> TechnicalIndicators:
    """SMA(20), SMA(50), RSI(14), ATR(14) on ``bars`` with TA-Lib, the same
    calculations and warm-up lengths as the research indicators."""

    talib = import_module("talib")
    numpy = import_module("numpy")
    close = numpy.asarray([str(b.close) for b in bars], dtype=numpy.float64)
    high = numpy.asarray([str(b.high) for b in bars], dtype=numpy.float64)
    low = numpy.asarray([str(b.low) for b in bars], dtype=numpy.float64)
    count = len(bars)
    sma_20 = _indicator(float(talib.SMA(close, timeperiod=20)[-1])) if count >= 20 else None
    sma_50 = _indicator(float(talib.SMA(close, timeperiod=50)[-1])) if count >= 50 else None
    rsi = _indicator(float(talib.RSI(close, timeperiod=14)[-1])) if count >= 15 else None
    atr = _indicator(float(talib.ATR(high, low, close, timeperiod=14)[-1])) if count >= 15 else None
    return TechnicalIndicators(
        symbol=symbol,
        sma_20=sma_20 if sma_20 is None or sma_20 > 0 else None,
        sma_50=sma_50 if sma_50 is None or sma_50 > 0 else None,
        rsi_14=rsi,
        atr_14=atr,
        provenance=Provenance(source=BOOK_SOURCE, observed_at=at, received_at=at),
    )


def session_close_time(day: date) -> datetime:
    return datetime.combine(day, time(16, 0), tzinfo=_ET).astimezone(UTC)


def _identity(symbol: str, at: datetime) -> InstrumentIdentity:
    return InstrumentIdentity(
        instrument_id=f"book_{symbol}",
        symbol=symbol,
        exchange="XNYS",
        currency="USD",
        asset_type=AssetType.EQUITY,
        identity_as_of=at,
        provider=BOOK_SOURCE,
    )


def _snapshot(book: StrategyBook, at: datetime, tag: str) -> PortfolioSnapshot:
    equity = book.equity()
    gross = canonicalize_decimal(equity - book.cash)
    positions = tuple(
        PositionSnapshot(
            instrument=_identity(p.symbol, at),
            quantity=p.quantity,
            market_value=_money(p.quantity * p.last_price),
            portfolio_weight=Decimal("0")
            if equity <= 0
            else min(Decimal("1"), (p.quantity * p.last_price / equity).quantize(_INDICATOR)),
            average_cost=p.average_cost,
        )
        for p in book.positions
    )
    return PortfolioSnapshot(
        snapshot_id=f"port_book{tag}",
        account_scope=AccountScope.PAPER,
        as_of=at,
        currency="USD",
        cash=book.cash,
        buying_power=book.cash,
        equity=equity,
        positions=positions,
        open_orders=(),
        exposure=ExposureSnapshot(
            cash=book.cash,
            equity=equity,
            gross_market_value=gross,
            net_market_value=gross,
            largest_position_weight=max(
                (p.portfolio_weight for p in positions), default=Decimal(0)
            ),
            position_count=len(positions),
        ),
        provenance=Provenance(source=BOOK_SOURCE, observed_at=at, received_at=at),
    )


def _context(
    symbol: str,
    bars: Sequence[DailyBar],
    portfolio: PortfolioSnapshot,
    state: StrategyState | None,
) -> StrategyContext:
    day = bars[-1].session
    at = session_close_time(day)
    provenance = Provenance(source=BOOK_SOURCE, observed_at=at, received_at=at)
    packet = ResearchPacket(
        research_id=f"book_{symbol.replace('.', '-')}_{day.strftime('%Y%m%d')}",
        symbol=symbol,
        as_of=at,
        market=ResearchMarketSection(
            last_price=bars[-1].close, observed_at=at, provenance=provenance
        ),
        technical=technicals(symbol, bars, at),
    )
    if state is not None and state.updated_at > at:
        state = None
    return StrategyContext(as_of=at, research=packet, portfolio=portfolio, strategy_state=state)


def _evaluate(
    book: StrategyBook,
    strategy: _Strategy,
    history: Mapping[str, Sequence[DailyBar]],
    symbols: Sequence[str],
    day: date,
    *,
    trade: bool,
) -> StrategyBook:
    """Evaluate every symbol at ``day``'s close; queue orders when ``trade``."""

    at = session_close_time(day)
    portfolio = _snapshot(book, at, f"{book.strategy[:6]}{day.strftime('%Y%m%d')}")
    states = dict(book.states)
    orders: list[BookOrder] = []
    for symbol in symbols:
        bars = [b for b in history.get(symbol, ()) if b.session <= day]
        if not bars or bars[-1].session != day:
            continue
        try:
            result = strategy.evaluate(_context(symbol, bars, portfolio, states.get(symbol)))
        except Exception:
            # One bad evaluation must not stop the other names or books.
            continue
        if result.next_state is not None:
            states[symbol] = result.next_state
        else:
            states.pop(symbol, None)
        if not trade:
            continue
        for signal in result.signals:
            held = book.position(symbol) is not None
            if signal.intent is SignalIntent.BUY and signal.target_weight:
                side: Literal["BUY", "SELL"] = "BUY"
            elif signal.intent is SignalIntent.SELL and held:
                side = "SELL"
            else:
                continue
            orders.append(
                BookOrder(
                    symbol=symbol,
                    side=side,
                    target_weight=signal.target_weight or Decimal("0"),
                    strength=signal.strength,
                    reason=signal.reason_codes[0] if signal.reason_codes else "",
                    signalled=day,
                )
            )
    return book.model_copy(update={"states": states, "pending": tuple(orders)})


def _fill(book: StrategyBook, history: Mapping[str, Sequence[DailyBar]], day: date) -> StrategyBook:
    """Fill the pending orders at ``day``'s open (sells first)."""

    opens = {
        symbol: bar.open for symbol, bars in history.items() for bar in bars if bar.session == day
    }
    cash = book.cash
    positions = {p.symbol: p for p in book.positions}
    trades = list(book.trades)
    sells = [o for o in book.pending if o.side == "SELL"]
    buys = sorted(
        (o for o in book.pending if o.side == "BUY"), key=lambda o: (-o.strength, o.symbol)
    )
    for order in sells:
        held = positions.get(order.symbol)
        price_open = opens.get(order.symbol)
        if held is None or price_open is None:
            continue
        price = _money(price_open * (1 - (HALF_SPREAD_BPS + SLIPPAGE_BPS) / _BPS))
        notional = _money(held.quantity * price)
        fee = _money(notional * FEE_BPS / _BPS)
        pnl = _money((price - held.average_cost) * held.quantity - fee)
        cash = _money(cash + notional - fee)
        del positions[order.symbol]
        trades.append(
            BookTrade(
                session=day,
                symbol=order.symbol,
                side="SELL",
                quantity=held.quantity,
                price=price,
                fee=fee,
                realized_pnl=pnl,
                reason=order.reason,
            )
        )
    equity = cash + sum(
        (p.quantity * opens.get(s, p.last_price) for s, p in positions.items()), Decimal("0")
    )
    reserve = equity * CASH_RESERVE_WEIGHT
    for order in buys:
        price_open = opens.get(order.symbol)
        if price_open is None:
            continue
        price = _money(price_open * (1 + (HALF_SPREAD_BPS + SLIPPAGE_BPS) / _BPS))
        held = positions.get(order.symbol)
        current = held.quantity * price if held is not None else Decimal("0")
        wanted = equity * order.target_weight - current
        spendable = (cash - reserve) / (1 + FEE_BPS / _BPS)
        budget = min(wanted, spendable)
        quantity = (budget / price).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
        notional = _money(quantity * price)
        if quantity <= 0 or notional < MIN_NOTIONAL:
            continue
        fee = _money(notional * FEE_BPS / _BPS)
        cash = _money(cash - notional - fee)
        if held is None:
            positions[order.symbol] = BookPosition(
                symbol=order.symbol,
                quantity=quantity,
                average_cost=price,
                last_price=price,
                opened=day,
            )
        else:
            total = held.quantity + quantity
            positions[order.symbol] = held.model_copy(
                update={
                    "quantity": canonicalize_decimal(total),
                    "average_cost": _money((held.average_cost * held.quantity + notional) / total),
                }
            )
        trades.append(
            BookTrade(
                session=day,
                symbol=order.symbol,
                side="BUY",
                quantity=quantity,
                price=price,
                fee=fee,
                realized_pnl=Decimal("0"),
                reason=order.reason,
            )
        )
    return book.model_copy(
        update={
            "cash": cash,
            "positions": tuple(positions[s] for s in sorted(positions)),
            "pending": (),
            "trades": tuple(trades[-MAX_TRADES:]),
        }
    )


def _mark(book: StrategyBook, history: Mapping[str, Sequence[DailyBar]], day: date) -> StrategyBook:
    closes = {
        symbol: bar.close for symbol, bars in history.items() for bar in bars if bar.session == day
    }
    positions = tuple(
        p.model_copy(update={"last_price": closes[p.symbol]}) if p.symbol in closes else p
        for p in book.positions
    )
    book = book.model_copy(update={"positions": positions, "last_session": day})
    point = CurvePoint(
        session=day, equity=book.equity(), cash=book.cash, positions=len(book.positions)
    )
    curve = (*[c for c in book.curve if c.session != day], point)
    return book.model_copy(update={"curve": curve[-MAX_CURVE:]})


def open_book(
    strategy: _Strategy,
    history: Mapping[str, Sequence[DailyBar]],
    symbols: Sequence[str],
    sessions: Sequence[date],
    *,
    opening_cash: Decimal,
) -> StrategyBook:
    """A new book that starts flat at the last completed session.

    The session before warms the strategies' state (so a cross on the last
    session is seen as a cross), then the last session is evaluated and its
    signals wait for the next open.
    """

    last = sessions[-1]
    book = StrategyBook(
        strategy=strategy.name,
        strategy_version=strategy.version,
        opening_cash=opening_cash,
        cash=opening_cash,
        started=last,
        last_session=last,
    )
    if len(sessions) >= 2:
        book = _evaluate(book, strategy, history, symbols, sessions[-2], trade=False)
    book = _mark(book, history, last)
    return _evaluate(book, strategy, history, symbols, last, trade=True)


def advance_book(
    book: StrategyBook,
    strategy: _Strategy,
    history: Mapping[str, Sequence[DailyBar]],
    symbols: Sequence[str],
    sessions: Sequence[date],
) -> StrategyBook:
    """Process every completed session after ``book.last_session``, in order."""

    held = [p.symbol for p in book.positions]
    universe = list(dict.fromkeys([*symbols, *held]))
    for day in sessions:
        if day <= book.last_session:
            continue
        book = _fill(book, history, day)
        book = _mark(book, history, day)
        held_now = [p.symbol for p in book.positions]
        book = _evaluate(
            book, strategy, history, list(dict.fromkeys([*universe, *held_now])), day, trade=True
        )
    return book


def update_books(
    books: Mapping[str, StrategyBook],
    *,
    history: Mapping[str, Sequence[DailyBar]],
    symbols: Sequence[str],
    sessions: Sequence[date],
    config: StrategyBooksConfig,
) -> dict[str, StrategyBook]:
    """Open missing books and advance every configured book to the last session."""

    strategies = _reference_strategies()
    out: dict[str, StrategyBook] = {}
    for name in config.strategies:
        strategy = strategies[name]
        current = books.get(name)
        if current is None or current.strategy_version != strategy.version:
            out[name] = open_book(
                strategy, history, symbols, sessions, opening_cash=config.opening_cash
            )
        else:
            out[name] = advance_book(current, strategy, history, symbols, sessions)
    return out


def book_summary(book: StrategyBook) -> dict[str, Any]:
    return {
        "strategy": book.strategy,
        "started": book.started.isoformat(),
        "last_session": book.last_session.isoformat(),
        "equity": str(book.equity()),
        "positions": [p.symbol for p in book.positions],
        "pending": [f"{o.side} {o.symbol}" for o in book.pending],
    }


__all__ = [
    "BOOK_SOURCE",
    "REFERENCE_STRATEGIES",
    "BookOrder",
    "BookPosition",
    "BookTrade",
    "CurvePoint",
    "DailyBar",
    "StrategyBook",
    "StrategyBooksConfig",
    "advance_book",
    "book_summary",
    "open_book",
    "session_bars",
    "session_close_time",
    "technicals",
    "update_books",
]
