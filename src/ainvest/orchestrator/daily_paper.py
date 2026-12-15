"""Scheduled daily Paper run on real data (owner-approved 2026-12-13).

Once per trading day, on the operator's Mac (launchd), during the regular
session::

    real Robinhood reads (pinned read projection) + SEC EDGAR capture
      -> Claude research (ResearchPacket, evidence-bound)
      -> strategy (isolated worker) -> sizing -> risk
      -> Paper approval (owner policy) -> pre-trade risk on a fresh quote
      -> PaperBroker fill -> persistent virtual Paper account

Execution is PaperBroker only. There is no live path: nothing here imports a
write client, and the Robinhood gateway in use is the read projection.

Owner decisions this implements (recorded in docs/runbooks/daily-paper.md):

* ``approval: paper_auto`` approves each Paper order automatically and marks it
  so in the account and report; ``pending`` stops at APPROVAL_PENDING.
* The Paper account is a standalone virtual account (default USD 10,000)
  whose fills accumulate across days, valued with real promoted quotes.

The run is idempotent per trading day: a second launch on the same day exits
with ``already_ran``. A ``KILL_SWITCH`` file in the state directory activates
the operational kill switch for both risk evaluations.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Protocol, Self
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, ValidationError, model_validator

from ainvest.agents.research_agent import (
    RESEARCH_MODEL_ID,
    ModelPort,
    ResearchAgent,
    live_check_messages_model,
)
from ainvest.agents.research_archive import ResearchArchive, ResearchBuildRequest
from ainvest.agents.research_budget import ResearchCostRates
from ainvest.agents.research_builder import build_research_archive
from ainvest.agents.research_models import ResearchLimits
from ainvest.agents.tools import ResearchTools, ToolScope
from ainvest.config import ConfigError, load_robinhood_read_account_number
from ainvest.config.yaml import load_yaml_mapping
from ainvest.data.calendar import ExchangeCalendar
from ainvest.data.calendar_port import MarketCalendar
from ainvest.data.providers.sec import SecEdgarAdapter, capture_company
from ainvest.execution import PaperCostModel
from ainvest.execution.robinhood.errors import GatewayReadError
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    load_instrument_reference,
)
from ainvest.execution.robinhood.mappers import (
    RobinhoodMappingError,
    map_equity_historicals,
    map_equity_price_books,
    map_equity_quotes,
    map_watchlist_items,
    map_watchlists,
)
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.read_models import (
    HistoricalBounds,
    HistoricalInterval,
    ListName,
)
from ainvest.orchestrator.daily_sources import (
    HISTORY_SESSIONS,
    DailySourceError,
    completed_sessions,
    history_window_start,
    map_daily_history,
    price_book,
    research_sources,
)
from ainvest.orchestrator.discovery import (
    DiscoveryConfig,
    ScreenResult,
    batches,
    screen,
    warm_state,
)
from ainvest.orchestrator.gate4_rehearsal import MarketReadPort, promote_symbols
from ainvest.orchestrator.paper_account import (
    PaperAccountError,
    PaperAccountState,
    SubmissionRecord,
    load_account,
    save_account,
    write_private,
)
from ainvest.orchestrator.paper_loop import PaperFlowConfig, run_paper_flow
from ainvest.orchestrator.pending_candidates import (
    PENDING_FILE,
    PendingQueueError,
    load_queue,
    save_queue,
    update_queue,
)
from ainvest.orchestrator.robinhood_promotion import (
    PROMOTION_SOURCE,
    PromotedQuote,
    PromotionError,
    promote_instrument,
)
from ainvest.orchestrator.strategy_books import (
    StrategyBooksConfig,
    session_bars,
    update_books,
)
from ainvest.orchestrator.track_record import (
    BENCHMARK,
    TRACK_FILE,
    PaperPoint,
    TrackRecordError,
    load_track,
    performance,
    save_track,
    write_report,
)
from ainvest.orchestrator.types import PaperFlowResult, PaperFlowTerminal
from ainvest.portfolio import SizingConfig
from ainvest.risk import (
    ExposureInputs,
    KillSwitchSnapshot,
    RecentOrderSubmission,
    RiskRuleConfig,
    SectorAssignment,
)
from ainvest.risk.config_file import load_risk_rule_config
from ainvest.schemas.common import DomainModel, Provenance, Symbol
from ainvest.schemas.market import MarketQuote
from ainvest.schemas.portfolio import PortfolioSnapshot
from ainvest.schemas.strategy import StrategyContext, StrategyState
from ainvest.strategies.reference.moving_average.strategy import MovingAverageStrategy

_ET: Final = ZoneInfo("America/New_York")
MAX_WATCHLIST: Final = 5
#: Screened symbols; with watchlist and holdings this stays within one or two
#: historicals reads (75 symbols each).
MAX_UNIVERSE: Final = 100
MAX_LISTS: Final = 5
#: Outside-universe names screened per run from Robinhood lists.
MAX_LIST_SYMBOLS: Final = 150
MAX_QUOTE_AGE_SECONDS: Final = 15
#: Most symbols one price-book read accepts.
PRICE_BOOK_BATCH: Final = 4
RESEARCH_MAX_AGE_SECONDS: Final = 120
KILL_SWITCH_FILE: Final = "KILL_SWITCH"
#: Skip the opening half hour, when spreads are widest. The launchd job fires
#: every 30 minutes; the first launch at or after this time does the work.
NOT_BEFORE_ET: Final = time(10, 0)
ACCOUNT_FILE: Final = "paper-account.json"
FEE_BPS: Final = Decimal("10")
# Claude Opus 5.5 list price (USD per million tokens); same as the live check.
RATES: Final = ResearchCostRates(
    version="claude-opus-5-5-list-2026-12",
    input_usd_per_million=Decimal(4),
    output_usd_per_million=Decimal(20),
)
RESEARCH_LIMITS: Final = ResearchLimits(
    required_tools=("quote", "history", "indicators", "concentration")
)
# Two attempts at the full per-run ceiling: the most one symbol can cost.
WORST_CASE_RESEARCH_USD: Final = 2 * RATES.estimate(
    RESEARCH_LIMITS.input_tokens, RESEARCH_LIMITS.output_tokens
)


class WatchItem(DomainModel):
    symbol: Symbol
    #: SEC Central Index Key; without it the research has no filings.
    cik: Annotated[str, Field(pattern=r"^[0-9]{1,10}$")] | None = None


class DailyPaperConfig(DomainModel):
    schema_version: Literal["1.0"] = "1.0"
    approval: Literal["paper_auto", "pending"]
    opening_cash: Annotated[Decimal, Field(gt=0, le=10_000_000)] = Decimal("10000")
    monthly_research_budget_usd: Annotated[Decimal, Field(gt=0, le=1000)] = Decimal("20")
    #: Researched every run, whatever the screen says.
    watchlist: Annotated[tuple[WatchItem, ...], Field(max_length=MAX_WATCHLIST)] = ()
    #: Screened every run; only today's strongest setups are researched.
    universe: Annotated[tuple[WatchItem, ...], Field(max_length=MAX_UNIVERSE)] = ()
    discovery: DiscoveryConfig = DiscoveryConfig()
    #: Robinhood lists (curated, or the owner's own) matched by exact name.
    #: Their names outside the universe only feed the pending-approval queue.
    lists: Annotated[tuple[ListName, ...], Field(max_length=MAX_LISTS)] = ()
    #: Per-strategy shadow books on daily bars (track record; no orders).
    strategy_books: StrategyBooksConfig = StrategyBooksConfig()

    @model_validator(mode="after")
    def _symbols_are_listed_once(self) -> Self:
        if not self.watchlist and not self.universe:
            raise ValueError("watchlist or universe is required")
        for items in (self.watchlist, self.universe):
            symbols = [item.symbol for item in items]
            if len(symbols) != len(set(symbols)):
                raise ValueError("duplicate symbol")
        return self

    def item_for(self, symbol: str) -> WatchItem:
        for item in (*self.watchlist, *self.universe):
            if item.symbol == symbol:
                return item
        return WatchItem(symbol=symbol)


class DailyReadPort(MarketReadPort, Protocol):
    async def read_popular_watchlists(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_watchlists(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_watchlist_items(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_historicals(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_price_book(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...


SecCapture = Callable[[WatchItem, PromotedQuote], SecEdgarAdapter | None]


@dataclass
class SymbolReport:
    symbol: str
    stage: str = "start"
    code: str | None = None
    proofs: dict[str, Any] = field(default_factory=dict)
    sec: str = "not_configured"
    research_status: str | None = None
    research_error: str | None = None
    research_flags: list[str] = field(default_factory=list)
    research_cost_usd: str | None = None
    research_id: str | None = None
    #: Why this symbol was researched today: watchlist, candidate or holding.
    reason: str | None = None
    signal: str | None = None
    terminal: str | None = None
    flow_error: str | None = None
    trade: dict[str, str] | None = None

    def to_json(self) -> dict[str, Any]:
        return {key: value for key, value in self.__dict__.items() if value not in (None, [], {})}


@dataclass
class DailyReport:
    trade_date: str
    status: str = "error"
    code: str | None = None
    approval: str | None = None
    kill_switch: bool = False
    discovery: dict[str, Any] = field(default_factory=dict)
    symbols: list[SymbolReport] = field(default_factory=list)
    account: dict[str, str] = field(default_factory=dict)
    performance: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "command": "daily_paper",
                "trade_date": self.trade_date,
                "status": self.status,
                "code": self.code,
                "approval": self.approval,
                "kill_switch": self.kill_switch,
                "discovery": self.discovery,
                "execution": "paper_only",
                "symbols": [item.to_json() for item in self.symbols],
                "account": self.account,
                "performance": self.performance,
            },
            sort_keys=True,
            ensure_ascii=False,
        )


class DailyRunFailure(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def precheck(
    state_dir: Path, now: datetime, *, calendar: MarketCalendar | None = None
) -> str | None:
    """Why this launch should do nothing, checked before any gateway read."""

    today = now.astimezone(_ET).date()
    calendar = calendar or ExchangeCalendar(valid_from=today, valid_through=today)
    if not calendar.is_regular_session_open(now):
        return "market_closed"
    if now.astimezone(_ET).time() < NOT_BEFORE_ET:
        return "too_early"
    account = load_account(state_dir / ACCOUNT_FILE)
    if account is not None and account.last_run_date == today:
        return "already_ran"
    return None


def _month(day: date) -> str:
    return day.strftime("%Y-%m")


def _compact(day: date) -> str:
    return day.strftime("%Y%m%d")


def _kill_switch(state_dir: Path, now: datetime) -> KillSwitchSnapshot:
    if (state_dir / KILL_SWITCH_FILE).exists():
        return KillSwitchSnapshot(
            operational_active=True, reason="operator KILL_SWITCH file present", updated_at=now
        )
    return KillSwitchSnapshot()


def _account_summary(
    account: PaperAccountState, snapshot: PortfolioSnapshot | None
) -> dict[str, str]:
    summary = {
        "opening_cash": str(account.opening_cash),
        "cash": str(account.cash),
        "realized_pnl": str(account.realized_pnl),
        "fees_paid": str(account.fees_paid),
        "trades": str(len(account.trades)),
        "holdings": ",".join(f"{h.instrument.symbol}:{h.quantity}" for h in account.holdings),
    }
    if snapshot is not None:
        summary["equity"] = str(snapshot.equity)
        summary["total_return_pct"] = str(
            ((snapshot.equity / account.opening_cash - 1) * 100).quantize(Decimal("0.01"))
        )
    return summary


def _today_trading(account: PaperAccountState, day: date) -> tuple[Decimal, Decimal]:
    trades = [t for t in account.trades if t.trade_date == day]
    turnover = sum((t.quantity * t.price for t in trades), Decimal("0"))
    realized = sum((t.realized_pnl for t in trades), Decimal("0"))
    return turnover, realized


def _unrealized(snapshot: PortfolioSnapshot) -> Decimal:
    return sum(
        (
            p.market_value - (p.average_cost or Decimal("0")) * p.quantity
            for p in snapshot.positions
        ),
        Decimal("0"),
    )


def _recent_submissions(
    account: PaperAccountState, now: datetime
) -> tuple[RecentOrderSubmission, ...]:
    horizon = now - timedelta(days=1)
    return tuple(
        RecentOrderSubmission(
            client_order_id=item.client_order_id,
            order_hash=item.order_hash,
            instrument_id=item.instrument_id,
            symbol=item.symbol,
            side=item.side,
            submitted_at=item.submitted_at,
            proposal_id=item.proposal_id,
        )
        for item in account.submissions
        if item.submitted_at >= horizon
    )


def _signal_reason(result: PaperFlowResult) -> str | None:
    for step in result.steps:
        if step.name == "evaluate_strategy":
            intents = step.payload.get("intents") or []
            reasons = step.payload.get("reason_codes") or []
            return " ".join([*map(str, intents), *map(str, reasons)]) or None
    return None


@dataclass
class DailyRunner:
    client: DailyReadPort
    account_number: SecretStr
    config: DailyPaperConfig
    risk_config: RiskRuleConfig
    reference: InstrumentReferenceTable
    state_dir: Path
    model: ModelPort | None
    sec_capture: SecCapture
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    calendar: MarketCalendar | None = None
    max_reference_age: timedelta = timedelta(days=90)

    async def run(self) -> DailyReport:
        now = self.clock()
        today = now.astimezone(_ET).date()
        report = DailyReport(trade_date=today.isoformat(), approval=self.config.approval)
        skip = precheck(self.state_dir, now, calendar=self.calendar)
        if skip is not None:
            report.status, report.code = "skipped", skip
            return report
        account_path = self.state_dir / ACCOUNT_FILE
        account = load_account(account_path) or PaperAccountState.open(
            opening_cash=self.config.opening_cash, now=now
        )
        kill = _kill_switch(self.state_dir, now)
        report.kill_switch = kill.is_active

        watch = [item.symbol for item in self.config.watchlist]
        universe = [item.symbol for item in self.config.universe]
        held = [h.instrument.symbol for h in account.holdings]

        # --- Screen: one batch of completed daily bars, no model calls -----
        sessions = completed_sessions("XNYS", before=today, count=HISTORY_SESSIONS)
        known = {*watch, *held, *universe}
        sources, lists_report = await self._list_symbols()
        outside = [s for s in sources if s not in known][:MAX_LIST_SYMBOLS]
        everything = list(dict.fromkeys([*watch, *held, *universe, *outside]))
        reads = [
            map_equity_historicals(
                await self.client.read_equity_historicals(
                    {
                        "symbols": chunk,
                        "start_time": history_window_start(sessions),
                        "interval": HistoricalInterval.DAY.value,
                        "bounds": HistoricalBounds.REGULAR.value,
                        "adjustment_type": "split",
                    }
                ),
                received_at=self.clock(),
                expected_symbols=tuple(chunk),
                expected_interval=HistoricalInterval.DAY,
                expected_bounds=HistoricalBounds.REGULAR,
            )
            for chunk in batches(everything)
        ]
        history = {
            symbol: read
            for read, chunk in zip(reads, batches(everything), strict=True)
            for symbol in chunk
        }
        screened = screen(
            reads,
            universe=universe,
            always=watch,
            held=held,
            stored_states=account.strategy_states,
            extra=outside,
            sessions=sessions,
            config=self.config.discovery,
        )
        report.discovery = screened.summary(universe=len(universe))
        if self.config.lists:
            report.discovery["lists"] = {**lists_report, "outside_universe": len(outside)}
            report.discovery.update(
                self._queue_pending(screened, sources, outside, universe, today)
            )
        reasons = {
            **{s: "candidate" for s in screened.candidates},
            **{s: "holding" for s in screened.holdings_triggered},
            **{s: "watchlist" for s in watch},
        }
        focus = list(dict.fromkeys([*watch, *screened.holdings_triggered, *screened.candidates]))

        # --- Proofs for today's research list and every holding -------------
        promoted, proofs, _ = await self._promote(list(dict.fromkeys([*focus, *held])))
        for symbol in focus:
            report.symbols.append(
                SymbolReport(symbol=symbol, proofs=proofs.get(symbol, {}), reason=reasons[symbol])
            )
        if any(symbol not in promoted for symbol in held):
            # A holding we cannot value would corrupt every risk input.
            report.code = "holding_unpromoted"
            report.account = _account_summary(account, None)
            return report

        books: dict[str, Any] = {}
        for chunk in batches([s for s in focus if s in promoted], PRICE_BOOK_BATCH):
            read = map_equity_price_books(
                await self.client.read_equity_price_book({"symbols": chunk}),
                received_at=self.clock(),
                expected_symbols=tuple(chunk),
            )
            books.update(dict.fromkeys(chunk, read))

        for line in report.symbols:
            symbol = line.symbol
            target = promoted.get(symbol)
            if target is None:
                line.stage, line.code = "proofs", "target_not_promoted"
                continue
            try:
                account = await self._symbol(
                    self.config.item_for(symbol),
                    line,
                    target=target,
                    account=account,
                    history=history[symbol],
                    books=books[symbol],
                    sessions=sessions,
                    today=today,
                    kill=kill,
                    state=self._state_for(symbol, account, screened, held),
                )
            except (PromotionError, PaperAccountError, DailySourceError) as exc:
                line.code = str(getattr(exc, "code", exc))
            except RobinhoodMappingError as exc:
                line.code = f"mapping_{exc.code.value}"
            except GatewayReadError as exc:
                line.code = f"gateway_{exc.code.value}"
            save_account(account_path, account)

        account = account.model_copy(
            update={
                "run_count": account.run_count + 1,
                "last_run_date": today,
            }
        )
        save_account(account_path, account)
        final, _, _ = await self._promote(
            list(dict.fromkeys(h.instrument.symbol for h in account.holdings))
        )
        snapshot = None
        try:
            snapshot = account.snapshot(
                quotes={k: v.quote for k, v in final.items()},
                as_of=self.clock(),
                snapshot_id=f"port_daily{_compact(today)}",
            )
        except PaperAccountError:
            snapshot = None
        report.account = _account_summary(account, snapshot)
        report.performance = await self._track(
            account, snapshot, reads=reads, screened=screened, sessions=sessions, today=today
        )
        report.status = "ok"
        return report

    async def _track(
        self,
        account: PaperAccountState,
        snapshot: PortfolioSnapshot | None,
        *,
        reads: Sequence[Any],
        screened: ScreenResult,
        sessions: Sequence[date],
        today: date,
    ) -> dict[str, Any]:
        """Advance the shadow books, record today's Paper equity, write the report.

        Bookkeeping only: a failure here is reported and never fails the run,
        whose fills are already saved.
        """

        path = self.state_dir / TRACK_FILE
        try:
            track = load_track(path)
        except TrackRecordError as exc:
            return {"error": exc.code}
        # On a failed read the record keeps its earlier closes; SPY may lag.
        with contextlib.suppress(GatewayReadError, RobinhoodMappingError):
            track = track.with_benchmark(await self._benchmark(sessions))
        try:
            books_config = self.config.strategy_books
            if books_config.enabled:
                symbols = [
                    symbol
                    for item in (*self.config.watchlist, *self.config.universe)
                    if (row := screened.rows.get(symbol := item.symbol)) is not None
                    and row.excluded is None
                ]
                held = [p.symbol for book in track.books.values() for p in book.positions]
                history = {
                    symbol: session_bars(reads, symbol=symbol, sessions=sessions)
                    for symbol in dict.fromkeys([*symbols, *held])
                }
                track = track.model_copy(
                    update={
                        "books": update_books(
                            track.books,
                            history=history,
                            symbols=symbols,
                            sessions=sessions,
                            config=books_config,
                        )
                    }
                )
            if snapshot is not None:
                track = track.with_paper_point(
                    PaperPoint(
                        trade_date=today,
                        equity=snapshot.equity,
                        cash=snapshot.cash,
                        realized_pnl=account.realized_pnl,
                        unrealized_pnl=_unrealized(snapshot),
                        positions=len(snapshot.positions),
                    )
                )
            save_track(path, track)
            write_report(self.state_dir, account, track)
            return performance(account, track)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return {"error": f"unexpected_{type(exc).__name__}"}

    async def _benchmark(self, sessions: Sequence[date]) -> dict[date, Decimal]:
        read = map_equity_historicals(
            await self.client.read_equity_historicals(
                {
                    "symbols": [BENCHMARK],
                    "start_time": history_window_start(sessions),
                    "interval": HistoricalInterval.DAY.value,
                    "bounds": HistoricalBounds.REGULAR.value,
                    "adjustment_type": "split",
                }
            ),
            received_at=self.clock(),
            expected_symbols=(BENCHMARK,),
            expected_interval=HistoricalInterval.DAY,
            expected_bounds=HistoricalBounds.REGULAR,
        )
        return {
            bar.session: bar.close
            for bar in session_bars([read], symbol=BENCHMARK, sessions=sessions)
        }

    async def _list_symbols(self) -> tuple[dict[str, list[str]], dict[str, Any]]:
        """Symbols on the configured Robinhood lists, with the lists naming each.

        A failing list read never stops the run: discovery from lists is a
        suggestion source, so the error is reported and the run goes on.
        """

        sources: dict[str, list[str]] = {}
        if not self.config.lists:
            return sources, {}
        report: dict[str, Any] = {"matched": [], "missing": []}
        try:
            found: dict[str, str] = {}
            for read in (self.client.read_popular_watchlists, self.client.read_watchlists):
                for item in map_watchlists(await read({}), received_at=self.clock()).lists:
                    found.setdefault(item.name, item.list_id)
            for name in self.config.lists:
                list_id = found.get(name)
                if list_id is None:
                    report["missing"].append(name)
                    continue
                items = map_watchlist_items(
                    await self.client.read_watchlist_items({"list_id": list_id}),
                    received_at=self.clock(),
                    list_id=list_id,
                )
                report["matched"].append(name)
                for symbol in items.symbols:
                    sources.setdefault(symbol, []).append(name)
        except RobinhoodMappingError as exc:
            report["error"] = f"mapping_{exc.code.value}"
        except GatewayReadError as exc:
            report["error"] = f"gateway_{exc.code.value}"
        report["symbols"] = len(sources)
        return sources, report

    def _queue_pending(
        self,
        screened: ScreenResult,
        sources: Mapping[str, Sequence[str]],
        outside: Sequence[str],
        universe: Sequence[str],
        today: date,
    ) -> dict[str, Any]:
        path = self.state_dir / PENDING_FILE
        try:
            queue = load_queue(path)
        except PendingQueueError as exc:
            return {"pending_error": exc.code}
        queue, added = update_queue(
            queue,
            today=today,
            rows=screened.rows,
            sources=sources,
            outside=outside,
            universe=universe,
        )
        save_queue(path, queue)
        return {"pending_added": added, "pending_total": len(queue.entries)}

    def _state_for(
        self,
        symbol: str,
        account: PaperAccountState,
        screened: ScreenResult,
        held: Sequence[str],
    ) -> StrategyState | None:
        """Strategy state to evaluate ``symbol`` with today.

        Holdings and watchlist symbols keep their stored state (so an exit
        missed on a failed day is still caught), warm-started from the bars
        when there is none. A new candidate is always warm-started from the
        bars: an old stored relationship could hide the cross that selected it.
        """

        stored = account.strategy_states.get(symbol)
        keep = symbol in held or any(item.symbol == symbol for item in self.config.watchlist)
        if keep and stored is not None:
            return stored
        return warm_state(screened.rows.get(symbol), as_of=self.clock()) or (
            stored if keep else None
        )

    async def _promote(
        self, symbols: Sequence[str]
    ) -> tuple[dict[str, PromotedQuote], dict[str, dict[str, Any]], datetime]:
        if not symbols:
            return {}, {}, self.clock()
        return await promote_symbols(
            self.client,
            account=self.account_number,
            symbols=symbols,
            reference=self.reference,
            calendar=self.calendar
            or ExchangeCalendar(
                valid_from=self.clock().astimezone(_ET).date(),
                valid_through=self.clock().astimezone(_ET).date(),
            ),
            clock=self.clock,
            max_reference_age=self.max_reference_age,
            max_quote_age_seconds=MAX_QUOTE_AGE_SECONDS,
        )

    def _snapshot(
        self, account: PaperAccountState, quotes: Mapping[str, PromotedQuote], tag: str
    ) -> PortfolioSnapshot:
        moment = self.clock()
        return account.snapshot(
            quotes={k: v.quote for k, v in quotes.items()},
            as_of=moment,
            snapshot_id=f"port_{tag}{moment.strftime('%H%M%S')}",
        )

    async def _symbol(
        self,
        item: WatchItem,
        line: SymbolReport,
        *,
        target: PromotedQuote,
        account: PaperAccountState,
        history: Any,
        books: Any,
        sessions: Sequence[date],
        today: date,
        kill: KillSwitchSnapshot,
        state: StrategyState | None,
    ) -> PaperAccountState:
        symbol = item.symbol
        held = [h.instrument.symbol for h in account.holdings]
        tag = f"{_compact(today)}{symbol.replace('.', '')}"

        # --- Research on real data -------------------------------------
        line.stage = "research"
        if self.model is None:
            line.code = "research_disabled"
            return account
        month = _month(today)
        spent = account.research_spend.get(month, Decimal("0"))
        if spent + WORST_CASE_RESEARCH_USD > self.config.monthly_research_budget_usd:
            line.code = "research_budget_exhausted"
            return account
        sec = None
        if item.cik is not None:
            sec = await asyncio.to_thread(self.sec_capture, item, target)
            line.sec = "captured" if sec is not None else "unavailable"
        quotes = {symbol: target}
        if held:
            refreshed, _, _ = await self._promote(list(dict.fromkeys([symbol, *held])))
            quotes = refreshed
            if symbol not in quotes or any(h not in quotes for h in held):
                line.code = "target_not_promoted"
                return account
            target = quotes[symbol]
        portfolio = self._snapshot(account, quotes, "rsch")
        as_of = self.clock()
        history_input = map_daily_history(
            history,
            instrument=target.quote.instrument,
            sessions=sessions,
            as_of=as_of,
            max_age_seconds=RESEARCH_MAX_AGE_SECONDS,
        )
        if history_input is None:
            line.code = "history_invalid"
            return account
        scope = ToolScope(
            run_id=f"rsch_{tag}",
            instrument=target.quote.instrument,
            as_of=as_of,
            max_age_seconds=RESEARCH_MAX_AGE_SECONDS,
        )
        sources = research_sources(
            quote=target.quote,
            portfolio=portfolio,
            history=history,
            book=price_book(books, instrument=target.quote.instrument),
            sec=sec,
            captured_at=as_of,
        )
        started = self.clock()
        with ResearchTools(scope, sources) as tools:
            result = await ResearchAgent(self.model, limits=RESEARCH_LIMITS).run(
                tools, history=history_input
            )
            completed = max(self.clock(), started)
            archive = build_research_archive(
                ResearchBuildRequest(
                    scope=scope,
                    limits=RESEARCH_LIMITS,
                    history=history_input,
                    started_at=max(started, as_of),
                    completed_at=max(completed, as_of),
                    code_version="daily-paper-v1",
                    config_version=f"{RESEARCH_MODEL_ID}-effort-medium",
                ),
                result,
                tools=tools,
            )
        cost = RATES.estimate(result.record.input_tokens, result.record.output_tokens)
        account = account.model_copy(
            update={"research_spend": {**account.research_spend, month: spent + cost}}
        )
        self._archive(today, symbol, archive)
        payload = archive.payload
        line.research_status = payload.status
        line.research_error = payload.error_code
        line.research_cost_usd = str(cost)
        packet = payload.packet
        if packet is None:
            line.code = "research_failed"
            return account
        line.research_flags = [str(flag) for flag in packet.quality_flags]
        line.research_id = packet.research_id

        # --- Strategy -> risk -> Paper ------------------------------------
        line.stage = "paper_flow"
        refreshed, _, _ = await self._promote(list(dict.fromkeys([symbol, *held])))
        if symbol not in refreshed or any(h not in refreshed for h in held):
            line.code = "target_not_promoted"
            return account
        target = refreshed[symbol]
        portfolio = self._snapshot(account, refreshed, "flow")
        flow_as_of = portfolio.as_of
        turnover, realized = _today_trading(account, today)
        identity = target.identity
        sizing = SizingConfig(
            quantity_increment=identity.quantity_increment,
            price_increment=identity.price_increment,
            min_notional=Decimal("1"),
            max_notional=self.risk_config.exposure.max_order_notional,
            cash_reserve=(
                portfolio.equity * self.risk_config.exposure.min_cash_reserve_weight
            ).quantize(Decimal("0.01")),
        )
        loop = asyncio.get_running_loop()

        def refresh() -> MarketQuote:
            future = asyncio.run_coroutine_threadsafe(self._fresh_quote(target), loop)
            return future.result(timeout=30)

        flow = PaperFlowConfig(
            context=StrategyContext(
                as_of=flow_as_of,
                research=packet,
                portfolio=portfolio,
                strategy_state=state,
            ),
            quote=target.quote,
            portfolio=portfolio,
            risk_config=self.risk_config,
            sizing_config=sizing,
            instrument=promote_instrument(identity),
            as_of=flow_as_of,
            inject_approval=self.config.approval == "paper_auto",
            opening_cash=portfolio.cash,
            cost_model=PaperCostModel(
                fee_bps=FEE_BPS, half_spread_bps=Decimal("5"), slippage_bps=Decimal("5")
            ),
            exposure_inputs=ExposureInputs(
                sectors=tuple(
                    SectorAssignment(
                        instrument_id=proof.identity.identity.instrument_id, sector=row.sector
                    )
                    for proof in refreshed.values()
                    if (row := self.reference.row_for(proof.identity.identity.symbol)) is not None
                    and row.sector is not None
                ),
                daily_turnover_to_date=turnover,
                daily_realized_pnl=realized,
                daily_unrealized_pnl=_unrealized(portfolio),
            ),
            kill_switch=kill,
            pretrade_refresh=refresh,
            recent_submissions=_recent_submissions(account, flow_as_of),
            correlation_id=f"corr_{tag}",
            candidate_id=f"cand_{tag}",
            proposal_id=f"ordp_{tag}",
            proposal_risk_id=f"risk_{tag}prop",
            pretrade_risk_id=f"risk_{tag}pret",
            challenge_id=f"apch_{tag}",
            approval_event_id=f"apev_{tag}",
            client_order_id=f"client_ord_{tag}",
            reconciliation_id=f"recon_{tag}",
        )
        flow_result = await asyncio.to_thread(run_paper_flow, flow)
        return self._settle(
            line,
            account,
            flow_result,
            symbol=symbol,
            today=today,
            flow_as_of=flow_as_of,
            target=target,
            research_id=packet.research_id,
        )

    def _settle(
        self,
        line: SymbolReport,
        account: PaperAccountState,
        result: PaperFlowResult,
        *,
        symbol: str,
        today: date,
        flow_as_of: datetime,
        target: PromotedQuote,
        research_id: str,
    ) -> PaperAccountState:
        line.terminal = result.terminal.value
        line.flow_error = result.error
        line.signal = _signal_reason(result)
        line.stage = "done"
        if result.next_strategy_state is not None:
            account = account.model_copy(
                update={
                    "strategy_states": {
                        **account.strategy_states,
                        symbol: result.next_strategy_state,
                    }
                }
            )
        proposal = result.proposal
        if proposal is not None and result.client_order_id is not None and result.fills:
            account = account.model_copy(
                update={
                    "submissions": (
                        *account.submissions,
                        SubmissionRecord(
                            client_order_id=result.client_order_id,
                            order_hash=proposal.order_hash,
                            instrument_id=proposal.instrument_id,
                            symbol=proposal.symbol,
                            side=proposal.side,
                            submitted_at=flow_as_of,
                            proposal_id=proposal.proposal_id,
                        ),
                    )[-200:]
                }
            )
        if result.terminal in (PaperFlowTerminal.FILLED, PaperFlowTerminal.PARTIALLY_FILLED):
            assert proposal is not None
            if result.conservation_ok is not True:
                line.code = "reconciliation_failed"
                return account
            account = account.apply_fills(
                result.fills,
                side=proposal.side,
                instrument=target.quote.instrument,
                fee_bps=FEE_BPS,
                trade_date=today,
                proposal_id=proposal.proposal_id,
                research_id=research_id,
                # The scheduled Paper flow evaluates the SMA crossover only.
                strategy=MovingAverageStrategy.name,
            )
            line.trade = {
                "side": proposal.side.value,
                "quantity": str(result.filled_quantity),
                "price": str(result.fills[-1].price),
            }
        return account

    async def _fresh_quote(self, target: PromotedQuote) -> MarketQuote:
        symbol = target.quote.instrument.symbol
        result = await self.client.read_equity_quotes({"symbols": [symbol]})
        received = self.clock()
        quotes = map_equity_quotes(
            result, received_at=received, max_quote_age_seconds=MAX_QUOTE_AGE_SECONDS
        )
        quote = next((q for q in quotes.quotes if q.symbol == symbol), None)
        if quote is None or quote.bid is None or quote.ask is None:
            raise DailySourceError("pretrade_quote_unavailable")
        if quotes.evidence.manifest_digest != target.identity.manifest_digest:
            raise DailySourceError("pretrade_manifest_mismatch")
        return MarketQuote(
            instrument=target.quote.instrument,
            last_price=quote.last_price,
            bid=quote.bid,
            ask=quote.ask,
            currency=target.quote.currency,
            provenance=Provenance(
                source=PROMOTION_SOURCE,
                observed_at=quotes.evidence.provenance.observed_at,
                received_at=received,
            ),
        )

    def _archive(self, day: date, symbol: str, archive: ResearchArchive) -> None:
        path = self.state_dir / "research" / day.isoformat() / f"{symbol}.json"
        write_private(path, archive.model_dump_json())


def load_daily_config(path: Path) -> DailyPaperConfig:
    try:
        return DailyPaperConfig.model_validate(load_yaml_mapping(path))
    except (ConfigError, ValidationError, OSError):
        raise DailyRunFailure("daily_config_invalid") from None


def sec_capture_from_contact(contact: str | None) -> SecCapture:
    def capture(item: WatchItem, target: PromotedQuote) -> SecEdgarAdapter | None:
        if contact is None or item.cik is None:
            return None
        try:
            return capture_company(
                instrument=target.quote.instrument,
                cik=item.cik,
                identity=SecretStr(contact),
                timeout_seconds=30,
            )
        except Exception:
            # Research then sees an explicitly partial, empty filings view.
            return None

    return capture


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ainvest-daily-paper")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--secrets-dir", type=Path, required=True)
    parser.add_argument("--risk-config", type=Path, required=True)
    parser.add_argument("--instrument-reference", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--max-reference-age-days", type=int, default=90)
    return parser


GatewayFactory = Callable[[], AbstractAsyncContextManager[Any]]
ModelFactory = Callable[[str], ModelPort]


async def _run_cli(
    namespace: argparse.Namespace,
    gateway_factory: GatewayFactory,
    model_factory: ModelFactory,
    environ: dict[str, str],
    clock: Callable[[], datetime],
    calendar: MarketCalendar | None,
) -> DailyReport:
    if namespace.max_reference_age_days <= 0:
        raise DailyRunFailure("max_reference_age_invalid")
    config = load_daily_config(namespace.config)
    try:
        risk = load_risk_rule_config(namespace.risk_config)
        reference = load_instrument_reference(namespace.instrument_reference)
        account = load_robinhood_read_account_number(
            env_file=namespace.env_file, secrets_dir=namespace.secrets_dir
        )
    except ConfigError as exc:
        raise DailyRunFailure(exc.code.lower()) from None
    if account is None:
        raise DailyRunFailure("account_binding_missing")
    # Credentials come in through the launchd wrapper (from the macOS
    # Keychain) and are removed from the environment before any other work.
    key = environ.pop("ANTHROPIC_API_KEY", "")
    contact = environ.pop("AINVEST_SEC_CONTACT", "") or None
    model = model_factory(key) if key else None
    state_dir = namespace.state_dir.expanduser()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = clock()
    skip = precheck(state_dir, now, calendar=calendar)
    if skip is not None:
        # Nothing to do; never open the gateway or write a report.
        report = DailyReport(trade_date=now.astimezone(_ET).date().isoformat())
        report.status, report.code, report.approval = "skipped", skip, config.approval
        return report
    async with gateway_factory() as gateway:
        runner = DailyRunner(
            client=gateway.client,
            account_number=account,
            config=config,
            risk_config=risk,
            reference=reference,
            state_dir=state_dir,
            model=model,
            sec_capture=sec_capture_from_contact(contact),
            clock=clock,
            calendar=calendar,
            max_reference_age=timedelta(days=namespace.max_reference_age_days),
        )
        report = await runner.run()
    reports = state_dir / "reports"
    write_private(reports / f"{report.trade_date}.json", report.to_json() + "\n")
    with (reports / "history.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(report.to_json() + "\n")
    os.chmod(reports / "history.jsonl", 0o600)
    return report


def _write_error(code: str) -> None:
    sys.stdout.write(json.dumps({"command": "daily_paper", "status": "error", "code": code}) + "\n")


def main(
    argv: Sequence[str] | None = None,
    *,
    gateway_factory: GatewayFactory | None = None,
    model_factory: ModelFactory = live_check_messages_model,
    environ: dict[str, str] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    calendar: MarketCalendar | None = None,
) -> int:
    namespace = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if gateway_factory is None:  # pragma: no cover - real gateway only on the operator Mac
        from ainvest.execution.robinhood.composition import open_read_gateway

        gateway_factory = open_read_gateway
    env = os.environ if environ is None else environ
    try:
        report = asyncio.run(
            _run_cli(namespace, gateway_factory, model_factory, env, clock, calendar)  # type: ignore[arg-type]
        )
    except DailyRunFailure as exc:
        _write_error(exc.code)
        return 2
    except GatewayReadError as exc:
        _write_error(f"gateway_{exc.code.value}")
        return 2
    except RobinhoodMappingError as exc:
        _write_error(f"mapping_{exc.code.value}")
        return 2
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        _write_error(f"unexpected_{type(exc).__name__}")
        return 2
    sys.stdout.write(report.to_json() + "\n")
    return 0 if report.status in ("ok", "skipped") else 1


__all__ = [
    "DailyPaperConfig",
    "DailyReport",
    "DailyRunFailure",
    "DailyRunner",
    "WatchItem",
    "build_parser",
    "load_daily_config",
    "main",
]
