"""Per-strategy shadow books on daily bars."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal

import pytest

from ainvest.orchestrator.strategy_books import (
    DailyBar,
    StrategyBook,
    StrategyBooksConfig,
    advance_book,
    open_book,
    session_bars,
    session_close_time,
    update_books,
)
from ainvest.schemas.strategy import SignalIntent, StrategyContext
from ainvest.strategies import StrategyResult
from ainvest.strategies.reference._signals import make_signal

START = date(2026, 6, 1)


def _sessions(count: int) -> list[date]:
    days: list[date] = []
    day = START
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _bars(
    sessions: list[date], closes: list[Decimal], gap: Decimal = Decimal("1")
) -> list[DailyBar]:
    """Each session opens ``gap`` above the previous close (to see which price fills)."""

    out, prev = [], closes[0]
    for day, close in zip(sessions, closes, strict=True):
        open_ = prev + gap
        out.append(DailyBar(day, open_, max(open_, close) + 1, min(open_, close) - 1, close))
        prev = close
    return out


class _Scripted:
    """A strategy that emits a scripted intent per (symbol, session)."""

    name = "scripted"
    version = "1.0.0"

    def __init__(self, script: Callable[[str, date], tuple[SignalIntent, Decimal | None]]) -> None:
        self.script = script
        self.seen: list[tuple[str, date]] = []

    def evaluate(self, context: StrategyContext) -> StrategyResult:
        day = context.as_of.date()
        self.seen.append((context.symbol, day))
        intent, weight = self.script(context.symbol, day)
        if context.symbol == "BOOM":
            raise RuntimeError("broken evaluation")
        return StrategyResult(
            signals=(
                make_signal(
                    context,
                    strategy=self.name,
                    version=self.version,
                    intent=intent,
                    strength=Decimal("0.5") if intent is SignalIntent.BUY else Decimal("0"),
                    reason=f"SCRIPT_{intent.value}",
                    target_weight=weight,
                    ttl=timedelta(minutes=30),
                ),
            )
        )


@pytest.mark.unit
def test_session_bars_rejects_gaps_but_allows_a_late_listing() -> None:
    from ainvest.execution.robinhood.read_models import HistoricalsRead

    sessions = _sessions(5)

    def read(days: list[date]) -> HistoricalsRead:
        observed = "2026-07-01T15:00:00Z"
        return HistoricalsRead.model_validate(
            {
                "series": [
                    {
                        "instrument": {"symbol": "AAPL"},
                        "interval": "day",
                        "bounds": "regular",
                        "bars": [
                            {
                                "begins_at": f"{d.isoformat()}T00:00:00Z",
                                "open": "10",
                                "high": "11",
                                "low": "9",
                                "close": "10.5",
                                "volume": "100",
                            }
                            for d in days
                        ],
                    }
                ],
                "evidence": {
                    "manifest_digest": f"sha256:{'a' * 64}",
                    "schema_digest": f"sha256:{'b' * 64}",
                    "result_digest": f"sha256:{'c' * 64}",
                    "provenance": {
                        "source": "robinhood_mcp",
                        "observed_at": observed,
                        "received_at": observed,
                    },
                },
            }
        )

    full = session_bars([read(sessions)], symbol="AAPL", sessions=sessions)
    assert [b.session for b in full] == sessions and full[-1].close == Decimal("10.5")
    late = session_bars([read(sessions[2:])], symbol="AAPL", sessions=sessions)
    assert [b.session for b in late] == sessions[2:]
    gap = [*sessions[:2], *sessions[3:]]
    assert session_bars([read(gap)], symbol="AAPL", sessions=sessions) == []
    assert session_bars([read(sessions)], symbol="MSFT", sessions=sessions) == []


def _flat(n: int) -> list[Decimal]:
    return [Decimal("100")] * n


@pytest.mark.unit
def test_a_signal_fills_at_the_next_open_with_paper_costs() -> None:
    sessions = _sessions(4)
    closes = [Decimal("100"), Decimal("100"), Decimal("104"), Decimal("110")]
    history = {"AAPL": _bars(sessions, closes)}
    buy_on = sessions[1]
    strategy = _Scripted(
        lambda s, d: (
            (SignalIntent.BUY, Decimal("0.10")) if d == buy_on else (SignalIntent.HOLD, None)
        )
    )
    book = open_book(strategy, history, ["AAPL"], sessions[:2], opening_cash=Decimal("10000"))
    assert book.started == sessions[1] and book.cash == Decimal("10000")
    assert [o.symbol for o in book.pending] == ["AAPL"] and book.positions == ()
    assert [p.equity for p in book.curve] == [Decimal("10000")]
    # Warm-up evaluated the session before, without trading.
    assert (("AAPL", sessions[0]) in strategy.seen) and len(book.trades) == 0

    book = advance_book(book, strategy, history, ["AAPL"], sessions[:3])
    trade = book.trades[0]
    # Session 3 opens at 101 (previous close 100 + 1); buy pays 10 bps over it.
    assert trade.session == sessions[2] and trade.side == "BUY"
    assert trade.price == Decimal("101.101")
    assert trade.quantity * trade.price <= Decimal("1000")
    assert trade.fee == (trade.quantity * trade.price * Decimal("0.001")).quantize(
        Decimal("0.000001")
    )
    position = book.positions[0]
    assert position.last_price == Decimal("104") and book.last_session == sessions[2]
    assert book.curve[-1].equity == book.cash + position.quantity * Decimal("104")


@pytest.mark.unit
def test_sells_fill_before_buys_and_buys_keep_the_cash_reserve() -> None:
    sessions = _sessions(4)
    history = {s: _bars(sessions, _flat(4)) for s in ("AAPL", "MSFT", "NVDA")}

    def script(symbol: str, day: date) -> tuple[SignalIntent, Decimal | None]:
        if day == sessions[1]:
            return (
                (SignalIntent.BUY, Decimal("0.60"))
                if symbol == "AAPL"
                else (
                    SignalIntent.HOLD,
                    None,
                )
            )
        if day == sessions[2]:
            if symbol == "AAPL":
                return SignalIntent.SELL, Decimal("0")
            return SignalIntent.BUY, Decimal("0.60")
        return SignalIntent.HOLD, None

    strategy = _Scripted(script)
    book = open_book(strategy, history, list(history), sessions[:2], opening_cash=Decimal("10000"))
    book = advance_book(book, strategy, history, list(history), sessions)
    sides = [(t.session, t.side, t.symbol) for t in book.trades]
    assert sides[0] == (sessions[2], "BUY", "AAPL")
    # Session 4: AAPL sells first, then MSFT gets 60% and NVDA what is left
    # above the 5% reserve.
    assert sides[1:] == [
        (sessions[3], "SELL", "AAPL"),
        (sessions[3], "BUY", "MSFT"),
        (sessions[3], "BUY", "NVDA"),
    ]
    equity = book.equity()
    assert book.cash >= equity * Decimal("0.05") - Decimal("0.01")
    assert book.trades[1].realized_pnl < 0  # costs only on a flat market


@pytest.mark.unit
def test_a_missed_day_is_caught_up_in_order_and_a_failing_name_is_skipped() -> None:
    sessions = _sessions(6)
    history = {s: _bars(sessions, _flat(6)) for s in ("AAPL", "BOOM")}
    strategy = _Scripted(lambda s, d: (SignalIntent.HOLD, None))
    book = open_book(strategy, history, list(history), sessions[:2], opening_cash=Decimal("10000"))
    book = advance_book(book, strategy, history, list(history), sessions)
    assert [p.session for p in book.curve] == sessions[1:]
    assert book.last_session == sessions[-1]
    again = advance_book(book, strategy, history, list(history), sessions)
    assert again.curve == book.curve


@pytest.mark.unit
def test_update_books_opens_each_configured_strategy_and_reopens_on_version_change() -> None:
    sessions = _sessions(60)
    closes = [Decimal(100 + i) for i in range(60)]
    history = {"AAPL": _bars(sessions, closes)}
    config = StrategyBooksConfig()
    books = update_books(
        {}, history=history, symbols=["AAPL"], sessions=sessions[:59], config=config
    )
    assert set(books) == {"moving_average", "rsi_reversion", "trend_atr"}
    # A steady rise: the trend book wants AAPL at the next open.
    assert [o.symbol for o in books["trend_atr"].pending] == ["AAPL"]
    advanced = update_books(
        books, history=history, symbols=["AAPL"], sessions=sessions, config=config
    )
    assert advanced["trend_atr"].positions[0].symbol == "AAPL"
    stale = {"trend_atr": advanced["trend_atr"].model_copy(update={"strategy_version": "0.9.0"})}
    reopened = update_books(
        stale,
        history=history,
        symbols=["AAPL"],
        sessions=sessions,
        config=StrategyBooksConfig(strategies=("trend_atr",)),
    )
    assert set(reopened) == {"trend_atr"} and reopened["trend_atr"].positions == ()
    assert reopened["trend_atr"].started == sessions[-1]


@pytest.mark.unit
def test_book_round_trips_as_json_and_close_time_is_after_the_session() -> None:
    sessions = _sessions(3)
    history = {"AAPL": _bars(sessions, _flat(3))}
    strategy = _Scripted(lambda s, d: (SignalIntent.HOLD, None))
    book = open_book(strategy, history, ["AAPL"], sessions, opening_cash=Decimal("10000"))
    assert StrategyBook.model_validate_json(book.model_dump_json()) == book
    assert session_close_time(date(2026, 12, 15)).isoformat() == "2026-12-15T21:00:00+00:00"
