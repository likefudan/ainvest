"""Real-data research readers for the scheduled daily Paper run.

Everything here turns reads that already happened (Robinhood through the
pinned read projection, SEC EDGAR captures) into the normalized models the
research tool layer accepts. Readers do no I/O of their own; the daily runner
performs every read up front, before the research cutoff, so the model can
only see data captured by then.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from importlib import import_module
from typing import Final
from zoneinfo import ZoneInfo

from ainvest.agents.tools import HistoryInput, ReadSources, ToolScope
from ainvest.agents.tools.models import FilingPage, FundamentalsPage
from ainvest.agents.tools.sec_source import sec_filings_reader, sec_fundamentals_reader
from ainvest.data.models import NewsEventRequest, OhlcvPage, PriceAdjustment, PriceBook
from ainvest.data.providers.news import NewsAdapter, NewsPage, sec_events
from ainvest.data.providers.sec import SecEdgarAdapter
from ainvest.data.quality import BarExpectation
from ainvest.execution.robinhood.read_models import (
    HistoricalInterval,
    HistoricalsRead,
    PriceBooksRead,
)
from ainvest.schemas.common import InstrumentIdentity, Provenance, QualityFlag
from ainvest.schemas.market import MarketQuote, OhlcvBar
from ainvest.schemas.portfolio import PortfolioSnapshot

ROBINHOOD_SOURCE: Final = "robinhood_mcp"
HISTORY_SESSIONS: Final = 60
_ET: Final = ZoneInfo("America/New_York")
_VENUES: Final = {"XNYS": "NYSE", "XNAS": "NASDAQ"}


class DailySourceError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def completed_sessions(exchange: str, *, before: date, count: int) -> tuple[date, ...]:
    """The last ``count`` regular sessions that ended strictly before ``before``."""

    venue = _VENUES.get(exchange)
    if venue is None:
        raise DailySourceError("exchange_unsupported")
    library = import_module("pandas_market_calendars")
    start = before - timedelta(days=count * 2 + 20)
    schedule = library.get_calendar(venue).schedule(
        start_date=start, end_date=before - timedelta(days=1)
    )
    days = tuple(item.date() for item in schedule.index)
    if len(days) < count:
        raise DailySourceError("calendar_horizon_short")
    return days[-count:]


def history_window_start(sessions: Sequence[date]) -> str:
    """RFC 3339 start for the historicals read (midnight UTC of the first day)."""

    return f"{sessions[0].isoformat()}T00:00:00Z"


def session_day(begins_at: datetime) -> date:
    """Session date of a daily bar.

    Robinhood stamps day bars at midnight UTC of the session date
    (``2026-12-11T00:00:00Z``), which in New York is the previous evening;
    a bar that starts at any other time is dated in America/New_York.
    """
    utc = begins_at.astimezone(UTC)
    if utc.time() == time(0):
        return utc.date()
    return begins_at.astimezone(_ET).date()


def map_daily_history(
    read: HistoricalsRead,
    *,
    instrument: InstrumentIdentity,
    sessions: Sequence[date],
    as_of: datetime,
    max_age_seconds: int,
) -> HistoryInput | None:
    """Daily bars for exactly these completed sessions, or ``None`` to fail closed.

    Each provider bar must fall on one expected session date (America/New_York)
    and every expected session must have exactly one bar; today's partial bar
    and anything else is dropped. The expected grid is the provider's own bar
    start for each session, so the quality checks then compare like with like.
    """

    series = [s for s in read.series if s.instrument.symbol == instrument.symbol]
    if len(series) != 1 or series[0].interval is not HistoricalInterval.DAY:
        return None
    wanted = set(sessions)
    by_day: dict[date, list[datetime]] = {}
    for bar in series[0].bars:
        day = session_day(bar.begins_at)
        if day in wanted:
            by_day.setdefault(day, []).append(bar.begins_at)
    if set(by_day) != wanted or any(len(starts) != 1 for starts in by_day.values()):
        return None
    starts = tuple(by_day[day][0] for day in sorted(by_day))
    return HistoryInput(
        expected=BarExpectation(
            instrument=instrument,
            provider=ROBINHOOD_SOURCE,
            timeframe="1d",
            adjustment=PriceAdjustment.SPLIT,
            as_of=as_of,
            max_age_seconds=max_age_seconds,
            expected_starts=starts,
        )
    )


def daily_bars_page(
    read: HistoricalsRead, *, instrument: InstrumentIdentity
) -> Callable[[ToolScope, HistoryInput], OhlcvPage]:
    """History reader returning the bars on the request's expected grid."""

    observed = read.evidence.provenance

    def reader(scope: ToolScope, request: HistoryInput) -> OhlcvPage:
        del scope
        wanted = set(request.expected.expected_starts)
        provenance = Provenance(
            source=ROBINHOOD_SOURCE,
            observed_at=observed.observed_at,
            received_at=observed.received_at,
        )
        bars = tuple(
            OhlcvBar(
                instrument=instrument,
                interval="1d",
                bar_start=bar.begins_at,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=Decimal(bar.volume),
                provenance=provenance,
            )
            for series in read.series
            if series.instrument.symbol == instrument.symbol
            for bar in series.bars
            if bar.begins_at in wanted
        )
        return OhlcvPage(
            items=bars,
            provenance=provenance,
            instrument_id=instrument.instrument_id,
            interval="1d",
            adjustment=PriceAdjustment.SPLIT,
        )

    return reader


def price_book(read: PriceBooksRead, *, instrument: InstrumentIdentity) -> PriceBook | None:
    entry = next((b for b in read.books if b.instrument.symbol == instrument.symbol), None)
    if entry is None:
        return None
    flags = () if entry.bids and entry.asks else (QualityFlag.MISSING_FIELDS,)
    return PriceBook(
        instrument=instrument,
        bids=tuple(sorted(entry.bids, key=lambda level: level.price, reverse=True)),
        asks=tuple(sorted(entry.asks, key=lambda level: level.price)),
        provenance=Provenance(
            source=ROBINHOOD_SOURCE,
            observed_at=entry.updated_at,
            received_at=read.evidence.provenance.received_at,
            quality_flags=flags,
        ),
    )


def _empty_filings(instrument: InstrumentIdentity, captured: datetime) -> FilingPage:
    # An unavailable capture is shown as an empty, partial view (the tool
    # always flags filings PARTIAL); it never claims the company filed nothing.
    return FilingPage(
        instrument=instrument,
        items=(),
        provenance=Provenance(
            source="sec_edgar",
            observed_at=captured,
            received_at=captured,
            quality_flags=(QualityFlag.PARTIAL,),
        ),
        has_more=True,
    )


def research_sources(
    *,
    quote: MarketQuote,
    portfolio: PortfolioSnapshot,
    history: HistoricalsRead,
    book: PriceBook | None,
    sec: SecEdgarAdapter | None,
    captured_at: datetime,
) -> ReadSources:
    """Bind every research tool to data read before the cutoff."""

    instrument = quote.instrument

    filings: Callable[[ToolScope], FilingPage]
    fundamentals: Callable[[ToolScope], FundamentalsPage]
    if sec is not None:
        filings = sec_filings_reader(sec)
        fundamentals = sec_fundamentals_reader(sec)
        records = sec_events(sec.get_filings(as_of=captured_at), symbol=instrument.symbol)
        news_captured = sec.provenance.received_at
    else:

        def filings(scope: ToolScope) -> FilingPage:
            return _empty_filings(instrument, captured_at)

        def fundamentals(scope: ToolScope) -> FundamentalsPage:
            page = _empty_filings(instrument, captured_at)
            return FundamentalsPage(
                instrument=instrument, items=(), provenance=page.provenance, has_more=True
            )

        records = ()
        news_captured = captured_at
    adapter = NewsAdapter(records=records, captured_at=news_captured)

    def news(scope: ToolScope) -> NewsPage:
        return adapter.get_news_events(
            NewsEventRequest(start_at=scope.as_of - timedelta(days=30), end_at=scope.as_of)
        )

    def book_reader(scope: ToolScope) -> PriceBook:
        if book is None:
            raise DailySourceError("price_book_unavailable")
        return book

    return ReadSources(
        quote=lambda scope: quote,
        price_book=book_reader,
        history=daily_bars_page(history, instrument=instrument),
        filings=filings,
        fundamentals=fundamentals,
        news=news,
        portfolio=lambda scope: portfolio,
    )


__all__ = [
    "HISTORY_SESSIONS",
    "ROBINHOOD_SOURCE",
    "DailySourceError",
    "completed_sessions",
    "daily_bars_page",
    "history_window_start",
    "map_daily_history",
    "price_book",
    "research_sources",
    "session_day",
]
