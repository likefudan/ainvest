"""Scheduled daily Paper run over a fake read gateway and a scripted model.

No network, no real model, no broker: proves real-data composition (daily
bars, price book, quotes) -> research -> strategy -> risk -> Paper fill ->
persistent virtual account, across several trading days.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from ainvest.agents.research_agent import AgentContext
from ainvest.agents.research_models import ModelReply
from ainvest.data.calendar_port import FakeMarketCalendar
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    ReviewedInstrument,
)
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.prose import discard_provider_prose
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.orchestrator.daily_paper import (
    ACCOUNT_FILE,
    KILL_SWITCH_FILE,
    DailyPaperConfig,
    DailyRunner,
    WatchItem,
)
from ainvest.orchestrator.daily_sources import completed_sessions
from ainvest.orchestrator.fixtures import make_risk_config
from ainvest.orchestrator.paper_account import load_account
from ainvest.risk import AllowlistEntry, RiskRuleConfig
from ainvest.schemas.common import AssetType, ensure_utc
from ainvest.schemas.strategy import StrategyState, StrategyStateItem, StrategyStateValueKind

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "rh_mcp" / "current"
ACCOUNT = SecretStr("SENSITIVE-1234")
INSTRUMENT_ID = "instrument-aapl-123"
DAY1 = ensure_utc("2026-08-10T15:00:05Z")


def _raw(name: str) -> dict[str, Any]:
    for part in ("p06-t1-part1", "p06-t1-part2"):
        path = FIXTURES / part / f"{name}.json"
        if path.exists():
            return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    raise FileNotFoundError(name)


class _Client:
    """Reads for one moment; ``rising`` picks the daily-bar trend."""

    # Robinhood stamps day bars at midnight UTC of the session date.
    bar_time = "T00:00:00Z"

    def __init__(
        self,
        *,
        now: str,
        rising: bool = True,
        closes: Mapping[str, list[Decimal]] | None = None,
    ) -> None:
        self.now = ensure_utc(now)
        self.rising = rising
        self.closes = closes
        self.calls: list[str] = []
        self.history_symbols: list[list[str]] = []

    def _stamp(self, seconds: int) -> str:
        return (self.now - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    def _result(self, capability: str, raw: Mapping[str, Any], digest: str) -> GatewayReadResult:
        self.calls.append(capability)
        payload = discard_provider_prose(dict(raw))
        assert isinstance(payload, dict)
        return GatewayReadResult(
            capability=capability,
            manifest_version=PINNED_MANIFEST_VERSION,
            manifest_digest=EXPECTED_MANIFEST_DIGEST,
            schema_digest=f"sha256:{'b' * 64}",
            result_digest=f"sha256:{digest * 64}",
            observed_at=self._stamp(3),
            payload=payload,
            warnings=(),
        )

    async def read_equity_quotes(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        raw = _raw("get_equity_quotes")
        raw["data"]["results"][0]["quote"].update(
            venue_last_trade_time=self._stamp(5),
            venue_bid_time=self._stamp(4),
            venue_ask_time=self._stamp(4),
        )
        return self._result("get_equity_quotes", raw, "5")

    async def read_equity_tradability(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        raw = _raw("get_equity_tradability")
        raw["data"]["not_found"] = []
        return self._result("get_equity_tradability", raw, "6")

    async def read_search(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        raw = {
            "data": {
                "results": [
                    {
                        "instrument_id": INSTRUMENT_ID,
                        "symbol": "AAPL",
                        "name": "Apple",
                        "simple_name": "Apple",
                    }
                ],
                "currency_pairs": [],
                "market_indexes": [],
            }
        }
        return self._result("search", raw, "7")

    async def read_popular_watchlists(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        lists = [
            {"id": "list-movers-01", "display_name": "Daily Movers", "item_count": 3},
            {"id": "list-popular-01", "display_name": "100 Most Popular", "item_count": 1},
        ]
        return self._result("get_popular_watchlists", {"data": {"lists": lists}}, "a")

    async def read_watchlists(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        lists = [{"id": "list-mine-01", "display_name": "Mine", "owner_type": "custom",
                  "item_count": 1, "description": "provider prose is dropped"}]  # fmt: skip
        return self._result("get_watchlists", {"data": {"watchlists": lists}}, "b")

    async def read_watchlist_items(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        assert arguments is not None
        items = {
            "list-movers-01": [
                {"object_id": "o1", "object_type": "instrument", "symbol": "NVDA"},
                {"object_id": "o2", "object_type": "instrument", "symbol": "AAPL"},
                {"object_id": "o3", "object_type": "currency_pair", "symbol": "BTC-USD"},
            ],
            "list-mine-01": [
                {"object_id": "o4", "object_type": "instrument", "symbol": "QUIET"},
            ],
        }[arguments["list_id"]]
        return self._result(
            "get_watchlist_items",
            {"data": {"items": items, "has_futures_contracts": False}},
            "c",
        )

    async def read_equity_price_book(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        raw = _raw("get_equity_price_book")
        raw["data"]["books"][0]["updated_at"] = self._stamp(4)
        raw["data"]["errors"] = []
        return self._result("get_equity_price_book", raw, "8")

    async def read_equity_historicals(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        assert arguments is not None and arguments["interval"] == "day"
        self.history_symbols.append(list(arguments["symbols"]))
        sessions = completed_sessions("XNYS", before=self.now.date(), count=70)
        if self.closes is None:
            closes = {
                "AAPL": [
                    Decimal("150") + (Decimal(i) if self.rising else Decimal(70 - i))
                    for i in range(70)
                ]
            }
        else:
            closes = dict(self.closes)
        results = [
            {
                "symbol": symbol,
                "interval": "day",
                "bounds": "regular",
                "bars": self._bars(sessions, closes[symbol]),
            }
            for symbol in arguments["symbols"]
            if symbol in closes
        ]
        raw = {
            "data": {
                "results": results,
                "not_found": [s for s in arguments["symbols"] if s not in closes],
            }
        }
        return self._result("get_equity_historicals", raw, "9")

    def _bars(self, sessions: Any, closes: list[Decimal]) -> list[dict[str, Any]]:
        bars = []
        for day, close in zip(sessions, closes, strict=True):
            bars.append(
                {
                    "begins_at": f"{day.isoformat()}{self.bar_time}",
                    "open_price": str(close),
                    "close_price": str(close),
                    "high_price": str(close + 1),
                    "low_price": str(close - 1),
                    "volume": 1_000_000,
                    "session": "reg",
                    "interpolated": False,
                }
            )
        # Today's still-forming bar must be ignored.
        bars.append(
            {
                "begins_at": f"{self.now.date().isoformat()}{self.bar_time}",
                "open_price": "999",
                "close_price": "999",
                "high_price": "999",
                "low_price": "999",
                "volume": 1,
                "session": "reg",
                "interpolated": False,
            }
        )
        return bars


async def _model(context: AgentContext) -> ModelReply:
    quote = await context.tools.quote()
    await context.tools.history()
    await context.tools.indicators()
    await context.tools.concentration()
    await context.tools.price_book()
    await context.tools.news()
    citation = quote.evidence[0]
    body = json.dumps(
        {
            "schema_version": "1.0",
            "bull_case": [
                {
                    "text": citation.summary,
                    "evidence_ids": [citation.evidence_id],
                    "kind": "observation",
                }
            ],
            "bear_case": [],
            "risks": [],
            "open_questions": [],
        }
    )
    return ModelReply(
        output_json=body,
        request_ids=("req_daily",),
        response_ids=("resp_daily",),
        input_tokens=20_000,
        output_tokens=1_000,
        requests=1,
    )


def _reference() -> InstrumentReferenceTable:
    return InstrumentReferenceTable(
        reference_version="test-1",
        instruments=(
            ReviewedInstrument.model_validate(
                {
                    "symbol": "AAPL",
                    "robinhood_instrument_id": INSTRUMENT_ID,
                    "exchange_mic": "XNAS",
                    "currency": "USD",
                    "asset_type": "EQUITY",
                    "country": "US",
                    "price_increment": "0.01",
                    "quantity_increment": "1",
                    "reviewed_at": "2026-08-01T00:00:00Z",
                    "reviewed_by": "owner",
                    "sector": "TECH",
                }
            ),
        ),
    )


def _risk() -> RiskRuleConfig:
    return make_risk_config(
        allowlist=(
            AllowlistEntry(
                instrument_id=INSTRUMENT_ID,
                symbol="AAPL",
                exchange="XNAS",
                currency="USD",
                asset_type=AssetType.EQUITY,
            ),
        ),
        max_order_notional="1500",
    )


def _run(
    state_dir: Path,
    *,
    now: str,
    rising: bool = True,
    approval: str = "paper_auto",
    model: Any = _model,
) -> dict[str, Any]:
    client = _Client(now=now, rising=rising)
    runner = DailyRunner(
        client=client,
        account_number=ACCOUNT,
        config=DailyPaperConfig(
            approval=cast(Any, approval), watchlist=(WatchItem(symbol="AAPL"),)
        ),
        risk_config=_risk(),
        reference=_reference(),
        state_dir=state_dir,
        model=model,
        sec_capture=lambda item, target: None,
        clock=lambda: client.now,
        calendar=FakeMarketCalendar(),
    )
    text = asyncio.run(runner.run()).to_json()
    assert "SENSITIVE" not in text
    return cast(dict[str, Any], json.loads(text))


def _prime(state_dir: Path, fast_above: bool) -> None:
    path = state_dir / ACCOUNT_FILE
    account = load_account(path)
    assert account is not None
    state = StrategyState(
        strategy="moving_average",
        strategy_version="1.0.0",
        updated_at=DAY1,
        entries=(
            StrategyStateItem(
                key="fast_above_slow",
                kind=StrategyStateValueKind.BOOLEAN,
                boolean_value=fast_above,
            ),
        ),
    )
    path.write_text(
        account.model_copy(update={"strategy_states": {"AAPL": state}}).model_dump_json()
    )


@pytest.mark.integration
def test_first_day_initialises_strategy_and_is_idempotent(tmp_path: Path) -> None:
    report = _run(tmp_path, now="2026-08-10T15:00:05Z")
    assert report["status"] == "ok", report
    line = report["symbols"][0]
    assert line["research_status"] in ("complete", "partial"), line
    assert line["terminal"] == "NO_TRADE" and "flow_error" not in line
    # Warm-started from the daily bars: the steady rise has no fresh cross.
    assert "SMA_NO_CROSS" in line["signal"]
    assert line["reason"] == "watchlist"
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None and "AAPL" in account.strategy_states
    assert account.cash == Decimal("10000") and account.last_run_date == date(2026, 8, 10)
    assert (tmp_path / "research" / "2026-08-10" / "AAPL.json").stat().st_mode & 0o077 == 0
    again = _run(tmp_path, now="2026-08-10T16:00:05Z")
    assert again["status"] == "skipped" and again["code"] == "already_ran"


@pytest.mark.integration
def test_cross_buys_then_reverse_cross_sells_in_the_virtual_account(tmp_path: Path) -> None:
    _run(tmp_path, now="2026-08-10T15:00:05Z")
    _prime(tmp_path, fast_above=False)
    bought = _run(tmp_path, now="2026-08-11T15:00:05Z")
    line = bought["symbols"][0]
    assert line["terminal"] == "FILLED", line
    assert line["trade"]["side"] == "BUY"
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None and len(account.holdings) == 1
    assert account.cash < Decimal("10000")
    assert account.trades[0].approval == "paper_auto"
    assert len(account.submissions) == 1

    sold = _run(tmp_path, now="2026-08-12T15:00:05Z", rising=False)
    line = sold["symbols"][0]
    assert line["terminal"] == "FILLED", line
    assert line["trade"]["side"] == "SELL"
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None and account.holdings == ()
    assert account.fees_paid > 0
    assert sold["account"]["trades"] == "2"
    # Track record: both trades attributed to the SMA crossover, one equity
    # point per run day, and a shadow book for every reference strategy.
    assert [t.strategy for t in account.trades] == ["moving_average", "moving_average"]
    perf = sold["performance"]
    assert perf["paper"]["days"] == 3 and perf["paper"]["closed_trades"] == 1
    assert perf["paper"]["by_strategy"]["moving_average"]["closed_trades"] == "1"
    assert set(perf["books"]) == {"moving_average", "rsi_reversion", "trend_atr"}
    assert all(book["last_session"] == "2026-08-11" for book in perf["books"].values())
    report = tmp_path / "track-record.md"
    assert report.stat().st_mode & 0o077 == 0 and "moving_average" in report.read_text()


@pytest.mark.integration
def test_pending_approval_and_kill_switch_never_fill(tmp_path: Path) -> None:
    _run(tmp_path, now="2026-08-10T15:00:05Z", approval="pending")
    _prime(tmp_path, fast_above=False)
    pending = _run(tmp_path, now="2026-08-11T15:00:05Z", approval="pending")
    assert pending["symbols"][0]["terminal"] == "APPROVAL_PENDING"

    _prime(tmp_path, fast_above=False)
    (tmp_path / KILL_SWITCH_FILE).touch()
    killed = _run(tmp_path, now="2026-08-12T15:00:05Z")
    assert killed["kill_switch"] is True
    # Proposal-phase risk is advisory for the kill switch; pre-trade blocks it.
    assert killed["symbols"][0]["terminal"] in ("RISK_REJECTED", "PRE_TRADE_REJECTED")
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None and account.trades == ()


@pytest.mark.integration
def test_no_model_or_budget_means_no_research_and_no_trade(tmp_path: Path) -> None:
    report = _run(tmp_path, now="2026-08-10T15:00:05Z", model=None)
    assert report["symbols"][0]["code"] == "research_disabled"
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None
    spent = account.model_copy(update={"research_spend": {"2026-08": Decimal("19.9")}})
    (tmp_path / ACCOUNT_FILE).write_text(spent.model_dump_json())
    report = _run(tmp_path, now="2026-08-11T15:00:05Z")
    assert report["symbols"][0]["code"] == "research_budget_exhausted"


def _cli_args(tmp_path: Path) -> list[str]:
    import os

    (tmp_path / "daily.yaml").write_text(
        "schema_version: '1.0'\napproval: paper_auto\nwatchlist:\n  - symbol: AAPL\n"
    )
    (tmp_path / "risk.yaml").write_text(_risk().model_dump_json())
    (tmp_path / "ref.yaml").write_text(_reference().model_dump_json())
    (tmp_path / "env").write_text("")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    account = secrets / "ROBINHOOD_READ_ACCOUNT_NUMBER"
    account.write_text("SENSITIVE-1234")
    os.chmod(account, 0o600)
    return [
        "--config", str(tmp_path / "daily.yaml"),
        "--env-file", str(tmp_path / "env"),
        "--secrets-dir", str(secrets),
        "--risk-config", str(tmp_path / "risk.yaml"),
        "--instrument-reference", str(tmp_path / "ref.yaml"),
        "--state-dir", str(tmp_path / "state"),
    ]  # fmt: skip


@pytest.mark.integration
def test_cli_runs_once_and_consumes_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ainvest.orchestrator.daily_paper import main

    client = _Client(now="2026-08-10T15:00:05Z")
    opened: list[bool] = []
    keys: list[str] = []

    @asynccontextmanager
    async def gateway() -> Any:
        opened.append(True)
        yield SimpleNamespace(client=client)

    def factory(key: str) -> Any:
        keys.append(key)
        return _model

    env = {"ANTHROPIC_API_KEY": "sk-test", "OTHER": "x"}
    args = _cli_args(tmp_path)
    kwargs: dict[str, Any] = {
        "gateway_factory": gateway,
        "model_factory": factory,
        "environ": env,
        "clock": lambda: client.now,
        "calendar": FakeMarketCalendar(),
    }
    assert main(args, **kwargs) == 0
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["status"] == "ok" and out["symbols"][0]["research_status"]
    assert keys == ["sk-test"] and "ANTHROPIC_API_KEY" not in env
    assert "SENSITIVE" not in json.dumps(out)
    reports = tmp_path / "state" / "reports"
    assert (reports / "2026-08-10.json").stat().st_mode & 0o077 == 0
    assert len((reports / "history.jsonl").read_text().splitlines()) == 1

    # Same day again: skipped before the gateway opens.
    assert main(args, **{**kwargs, "environ": {}}) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["code"] == "already_ran"
    assert opened == [True]


@pytest.mark.integration
def test_cli_before_ten_does_not_open_the_gateway(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ainvest.orchestrator.daily_paper import main

    def never() -> Any:
        raise AssertionError("gateway must not open")

    code = main(
        _cli_args(tmp_path),
        gateway_factory=never,
        environ={},
        clock=lambda: ensure_utc("2026-08-10T13:45:00Z"),
        calendar=FakeMarketCalendar(),
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out)["code"] == "too_early"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("mapping", "mapping_invalid_value"),
        ("unexpected", "unexpected_RuntimeError"),
    ],
)
def test_cli_failure_still_prints_one_summary_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: str, code: str
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ainvest.execution.robinhood.mappers import MappingErrorCode, RobinhoodMappingError
    from ainvest.orchestrator.daily_paper import main

    failure: Exception = (
        RobinhoodMappingError(MappingErrorCode.INVALID_VALUE)
        if error == "mapping"
        else RuntimeError("boom")
    )

    @asynccontextmanager
    async def gateway() -> Any:
        yield SimpleNamespace(client=_Failing(failure))

    result = main(
        _cli_args(tmp_path),
        gateway_factory=gateway,
        model_factory=lambda key: _model,
        environ={"ANTHROPIC_API_KEY": "sk-test"},
        clock=lambda: ensure_utc("2026-08-10T15:00:05Z"),
        calendar=FakeMarketCalendar(),
    )
    assert result == 2
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out == {"command": "daily_paper", "status": "error", "code": code}


class _Failing:
    def __init__(self, failure: Exception) -> None:
        self._failure = failure

    def __getattr__(self, name: str) -> Any:
        async def fail(*args: Any, **kwargs: Any) -> Any:
            raise self._failure

        return fail


class _SlowSearchClient(_Client):
    """The search read lands after the quote reads, as on the real gateway."""

    async def read_search(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.now += timedelta(seconds=5)
        return await super().read_search(arguments)


@pytest.mark.integration
def test_cli_search_observed_after_quotes_still_promotes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ainvest.orchestrator.daily_paper import main

    client = _SlowSearchClient(now="2026-08-10T15:00:05Z")

    @asynccontextmanager
    async def gateway() -> Any:
        yield SimpleNamespace(client=client)

    result = main(
        _cli_args(tmp_path),
        gateway_factory=gateway,
        model_factory=lambda key: _model,
        environ={"ANTHROPIC_API_KEY": "sk-test"},
        clock=lambda: client.now,
        calendar=FakeMarketCalendar(),
    )
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == 0, out
    assert out["status"] == "ok"


class _OpenStampedClient(_Client):
    bar_time = "T14:30:00Z"


@pytest.mark.integration
def test_cli_accepts_day_bars_stamped_at_the_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ainvest.orchestrator.daily_paper import main

    client = _OpenStampedClient(now="2026-08-10T15:00:05Z")

    @asynccontextmanager
    async def gateway() -> Any:
        yield SimpleNamespace(client=client)

    assert (
        main(
            _cli_args(tmp_path),
            gateway_factory=gateway,
            model_factory=lambda key: _model,
            environ={"ANTHROPIC_API_KEY": "sk-test"},
            clock=lambda: client.now,
            calendar=FakeMarketCalendar(),
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["status"] == "ok" and out["symbols"][0]["research_status"]


def _cross_up_closes() -> list[Decimal]:
    """Falls for 69 sessions, then one close lifts SMA 20 over SMA 50."""

    from ainvest.orchestrator.discovery import DiscoveryConfig, Setup, score

    falling = [Decimal("220") - Decimal(i) / 2 for i in range(69)]
    for jump in range(1, 400):
        closes = [*falling, falling[-1] + Decimal(jump)]
        row = score("AAPL", closes[-60:], [Decimal(10**6)] * 60, DiscoveryConfig())
        if row.setup is Setup.CROSS_UP:
            return closes
    raise AssertionError("no cross found")


def _discovery_run(
    state_dir: Path,
    *,
    now: str,
    closes: Mapping[str, list[Decimal]],
    lists: tuple[str, ...] = (),
) -> Any:
    client = _Client(now=now, closes=closes)
    runner = DailyRunner(
        client=client,
        account_number=ACCOUNT,
        config=DailyPaperConfig.model_validate(
            {
                "approval": "paper_auto",
                "universe": [{"symbol": s} for s in ("MSFT", "AAPL", "XOM")],
                "discovery": {"max_candidates": 2},
                "lists": list(lists),
            }
        ),
        risk_config=_risk(),
        reference=_reference(),
        state_dir=state_dir,
        model=_model,
        sec_capture=lambda item, target: None,
        clock=lambda: client.now,
        calendar=FakeMarketCalendar(),
    )
    report = json.loads(asyncio.run(runner.run()).to_json())
    return report, client


@pytest.mark.integration
def test_universe_screen_researches_only_a_fresh_cross_and_buys_on_first_sight(
    tmp_path: Path,
) -> None:
    rising = [Decimal("100") + Decimal(i) for i in range(70)]
    report, client = _discovery_run(
        tmp_path,
        now="2026-08-10T15:00:05Z",
        closes={"AAPL": _cross_up_closes(), "MSFT": rising},
    )
    assert report["status"] == "ok", report
    found = report["discovery"]
    assert [c["symbol"] for c in found["candidates"]] == ["AAPL"]
    assert found["excluded"] == {"history_unavailable": 1}
    assert found["setups"] == {"cross_up": 1, "above": 1}
    # One batched historicals read for the whole universe, one for the benchmark.
    assert client.history_symbols == [["MSFT", "AAPL", "XOM"], ["SPY"]]
    [line] = report["symbols"]
    assert line["symbol"] == "AAPL" and line["reason"] == "candidate"
    # Warm start: the very cross that selected it is acted on.
    assert line["terminal"] == "FILLED", line
    assert line["trade"]["side"] == "BUY"
    account = load_account(tmp_path / ACCOUNT_FILE)
    assert account is not None and [h.instrument.symbol for h in account.holdings] == ["AAPL"]

    # Next day: the holding's relationship is unchanged, so nothing is
    # researched (no model cost), but it is still promoted and valued.
    calm = [*_cross_up_closes()[1:], _cross_up_closes()[-1] + 1]
    quiet, _ = _discovery_run(tmp_path, now="2026-08-11T15:00:05Z", closes={"AAPL": calm})
    assert quiet["status"] == "ok", quiet
    assert quiet["symbols"] == []
    assert quiet["discovery"]["holdings_quiet"] == ["AAPL"]
    assert "equity" in quiet["account"]


@pytest.mark.integration
def test_held_symbol_crossing_down_is_researched_and_sold(tmp_path: Path) -> None:
    _discovery_run(tmp_path, now="2026-08-10T15:00:05Z", closes={"AAPL": _cross_up_closes()})
    falling = [Decimal("300") - Decimal(i) for i in range(70)]
    report, _ = _discovery_run(tmp_path, now="2026-08-11T15:00:05Z", closes={"AAPL": falling})
    assert report["discovery"]["holdings_triggered"] == ["AAPL"]
    [line] = report["symbols"]
    assert line["reason"] == "holding" and line["trade"]["side"] == "SELL", line


def test_config_needs_watchlist_or_universe_and_no_duplicates() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DailyPaperConfig.model_validate({"approval": "pending"})
    with pytest.raises(ValidationError):
        DailyPaperConfig.model_validate(
            {"approval": "pending", "universe": [{"symbol": "A"}, {"symbol": "A"}]}
        )


@pytest.mark.integration
def test_list_names_outside_the_universe_only_enter_the_pending_queue(tmp_path: Path) -> None:
    from ainvest.orchestrator.pending_candidates import PENDING_FILE, load_queue

    rising = [Decimal("100") + Decimal(i) for i in range(70)]
    report, client = _discovery_run(
        tmp_path,
        now="2026-08-10T15:00:05Z",
        closes={"AAPL": rising, "NVDA": _cross_up_closes(), "QUIET": rising},
        lists=("Daily Movers", "Mine", "Gone"),
    )
    assert report["status"] == "ok", report
    found = report["discovery"]
    assert found["lists"]["matched"] == ["Daily Movers", "Mine"]
    assert found["lists"]["missing"] == ["Gone"]
    # AAPL is in the universe; NVDA and QUIET are outside it.
    assert found["lists"]["outside_universe"] == 2
    assert found["pending_added"] == ["NVDA"] and found["pending_total"] == 1
    # Screened, never researched or promoted.
    assert report["symbols"] == []
    assert found["candidates"] == []
    assert "get_equity_quotes" not in client.calls
    queue = load_queue(tmp_path / PENDING_FILE)
    [entry] = queue.entries
    assert entry.symbol == "NVDA" and entry.lists == ("Daily Movers",)
    assert entry.setup == "cross_up"
    assert (tmp_path / PENDING_FILE).stat().st_mode & 0o077 == 0


class _BrokenLists(_Client):
    async def read_watchlist_items(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        from ainvest.execution.robinhood.errors import GatewayReadError, GatewayReadErrorCode

        raise GatewayReadError(GatewayReadErrorCode.NOT_READY)


@pytest.mark.integration
def test_a_failing_list_read_does_not_stop_the_run(tmp_path: Path) -> None:
    client = _BrokenLists(now="2026-08-10T15:00:05Z")
    runner = DailyRunner(
        client=client,
        account_number=ACCOUNT,
        config=DailyPaperConfig.model_validate(
            {
                "approval": "paper_auto",
                "watchlist": [{"symbol": "AAPL"}],
                "lists": ["Daily Movers"],
            }
        ),
        risk_config=_risk(),
        reference=_reference(),
        state_dir=tmp_path,
        model=_model,
        sec_capture=lambda item, target: None,
        clock=lambda: client.now,
        calendar=FakeMarketCalendar(),
    )
    report = json.loads(asyncio.run(runner.run()).to_json())
    assert report["status"] == "ok"
    assert report["discovery"]["lists"]["error"] == "gateway_not_ready"
    assert report["symbols"][0]["research_status"]
