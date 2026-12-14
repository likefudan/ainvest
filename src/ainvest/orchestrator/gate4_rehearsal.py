"""Gate 4 rehearsal: real Robinhood reads → proofs → promotion → Paper flow (P06-T3).

Run on the operator's Mac, where the Read Broker credential lives::

    uv run --extra broker ainvest-gate4-rehearsal \\
      --env-file ~/.config/ainvest/staging.env \\
      --secrets-dir ~/.config/ainvest/secrets \\
      --risk-config ~/.config/ainvest/risk-rules.yaml \\
      --instrument-reference ~/.config/ainvest/instrument-reference.yaml \\
      --research-packet research.json --symbol AAPL

It opens only the pinned read projection, builds the session, identity and
request-bound account proofs, promotes the reads, and runs the Paper flow
**without** an approval, so it stops at ``APPROVAL_PENDING`` (or an earlier
fail-closed terminal). Nothing is submitted, not even to PaperBroker. The JSON
report holds proof verdicts, failure codes, digests and the terminal state;
it never contains the account value, provider text or credentials.

Daily turnover comes from today's executions on closed orders and unrealized
P&L from promoted positions (unknown cost basis stays unknown, so the
daily-loss rule rejects). Realized P&L is not in the read projection and is
assumed zero; that is acceptable only because the rehearsal stops before any
submission, and the report says so.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

from pydantic import SecretStr, ValidationError

from ainvest.config import ConfigError, load_robinhood_read_account_number
from ainvest.data.calendar import ExchangeCalendar
from ainvest.data.calendar_port import MarketCalendar
from ainvest.execution.robinhood.account_binding import (
    AccountBindingError,
    AccountReadPort,
    read_request_bound_snapshot,
)
from ainvest.execution.robinhood.errors import GatewayReadError
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    load_instrument_reference,
    verify_instrument_identity,
)
from ainvest.execution.robinhood.mappers import (
    RobinhoodMappingError,
    map_closed_equity_orders,
    map_equity_positions,
    map_equity_quotes,
    map_equity_tradability,
    map_instrument_search,
    map_open_equity_orders,
)
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.session_proof import verify_regular_session
from ainvest.orchestrator.paper_loop import run_paper_flow
from ainvest.orchestrator.robinhood_promotion import (
    PromotedQuote,
    PromotionError,
    promote_portfolio,
    promote_quote,
    promoted_paper_flow_config,
)
from ainvest.portfolio import SizingConfig
from ainvest.risk import ExposureInputs, RiskRuleConfig, SectorAssignment
from ainvest.risk.config_file import load_risk_rule_config
from ainvest.schemas.portfolio import PortfolioSnapshot
from ainvest.schemas.research import ResearchPacket, parse_research_packet
from ainvest.schemas.strategy import StrategyContext, StrategyState

_ET: Final = ZoneInfo("America/New_York")
MAX_SYMBOLS: Final = 20
MAX_RESEARCH_BYTES: Final = 1024 * 1024
DEFAULT_MAX_REFERENCE_AGE: Final = timedelta(days=90)
DEFAULT_MAX_QUOTE_AGE_SECONDS: Final = 15


class MarketReadPort(Protocol):
    """The reads ``promote_symbols`` needs; no account reads."""

    async def read_equity_quotes(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_tradability(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_search(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...


class RehearsalReadPort(AccountReadPort, Protocol):
    async def read_equity_quotes(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_tradability(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_search(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...


class Gate4RehearsalFailure(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass
class Gate4Report:
    symbol: str
    status: str = "error"
    stage: str = "start"
    code: str | None = None
    proofs: dict[str, dict[str, Any]] = field(default_factory=dict)
    terminal: str | None = None
    flow_error: str | None = None
    daily_inputs: str = "turnover_and_unrealized_from_account_realized_assumed_zero"
    execution: str = "paper_not_submitted"

    def to_json(self) -> str:
        return json.dumps(
            {
                "command": "gate4_rehearsal",
                "symbol": self.symbol,
                "status": self.status,
                "stage": self.stage,
                "code": self.code,
                "proofs": self.proofs,
                "terminal": self.terminal,
                "flow_error": self.flow_error,
                "daily_inputs": self.daily_inputs,
                "execution": self.execution,
                "read_only": True,
            },
            sort_keys=True,
        )


def _symbols_in_scope(
    symbol: str, snapshot_positions: Sequence[str], orders: Sequence[str]
) -> list[str]:
    ordered = list(dict.fromkeys([symbol, *snapshot_positions, *orders]))
    if len(ordered) > MAX_SYMBOLS:
        raise Gate4RehearsalFailure("too_many_symbols")
    return ordered


async def promote_symbols(
    client: MarketReadPort,
    *,
    account: SecretStr,
    symbols: Sequence[str],
    reference: InstrumentReferenceTable,
    calendar: MarketCalendar,
    clock: Callable[[], datetime],
    max_reference_age: timedelta,
    max_quote_age_seconds: int,
) -> tuple[dict[str, PromotedQuote], dict[str, dict[str, Any]], datetime]:
    """Read quotes/tradability/search and promote each symbol that proves out.

    Returns the promoted quotes, a value-free proof verdict per symbol and the
    receive time of the quote reads. A symbol that fails a proof is simply
    absent from the promoted map.
    """

    quotes_result = await client.read_equity_quotes({"symbols": list(symbols)})
    tradability_result = await client.read_equity_tradability(
        {"account_number": account.get_secret_value(), "symbols": list(symbols)}
    )
    # Every read happens before the single receive time, so no read's provider
    # observation can postdate it (provenance requires received_at >= observed_at).
    search_results = {
        item: await client.read_search({"query": item, "limit": 10}) for item in symbols
    }
    received = clock()
    quotes = map_equity_quotes(
        quotes_result, received_at=received, max_quote_age_seconds=max_quote_age_seconds
    )
    tradabilities = map_equity_tradability(
        tradability_result, received_at=received, expected_symbols=tuple(symbols)
    )
    quote_by_symbol = {q.symbol: q for q in quotes.quotes}
    trad_by_symbol = {t.instrument.symbol: t for t in tradabilities.tradabilities}

    proofs: dict[str, dict[str, Any]] = {}
    promoted: dict[str, PromotedQuote] = {}
    for item in symbols:
        quote = quote_by_symbol.get(item)
        trad = trad_by_symbol.get(item)
        if quote is None:
            proofs[item] = {"verified": False, "failures": ["quote_missing"]}
            continue
        search = map_instrument_search(
            search_results[item],
            received_at=received,
            symbol=item,
        )
        session = verify_regular_session(
            quote,
            quote_evidence=quotes.evidence,
            tradability=trad,
            tradability_evidence=tradabilities.evidence if trad is not None else None,
            received_at=received,
            calendar=calendar,
        )
        identity = verify_instrument_identity(
            item,
            reference=reference,
            observed=search.instrument,
            observed_evidence=search.evidence,
            tradability=trad,
            tradability_evidence=tradabilities.evidence if trad is not None else None,
            now=received,
            max_reference_age=max_reference_age,
        )
        proofs[item] = {
            "session": [f.value for f in session.failures] or "verified",
            "identity": [f.value for f in identity.failures] or "verified",
        }
        if session.verified and identity.verified:
            promoted[item] = promote_quote(
                quote, quote_evidence=quotes.evidence, session=session, identity=identity
            )
    return promoted, proofs, received


async def run_gate4_rehearsal(
    *,
    client: RehearsalReadPort,
    account: SecretStr,
    symbol: str,
    research: ResearchPacket,
    reference: InstrumentReferenceTable,
    risk_config: RiskRuleConfig,
    calendar: MarketCalendar,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    max_reference_age: timedelta = DEFAULT_MAX_REFERENCE_AGE,
    max_quote_age_seconds: int = DEFAULT_MAX_QUOTE_AGE_SECONDS,
    strategy_state: StrategyState | None = None,
) -> Gate4Report:
    """Run one read-only rehearsal and return a value-free report."""

    report = Gate4Report(symbol=symbol)
    if research.symbol != symbol:
        report.stage, report.code = "inputs", "research_symbol_mismatch"
        return report
    try:
        report.stage = "account_binding"
        snapshot = await read_request_bound_snapshot(client, account=account)
        report.proofs["account_binding"] = {
            "verified": True,
            "binding": snapshot.proof.binding,
            "accounts_before_digest": snapshot.proof.accounts_before_digest,
        }
        received = clock()
        held = [
            p.symbol
            for p in map_equity_positions(snapshot.positions, received_at=received).positions
        ]
        open_symbols = [
            o.symbol
            for o in map_open_equity_orders(snapshot.orders, received_at=received).open_orders
        ]
        symbols = _symbols_in_scope(symbol, held, open_symbols)

        report.stage = "market_reads"
        promoted, proofs, received = await promote_symbols(
            client,
            account=account,
            symbols=symbols,
            reference=reference,
            calendar=calendar,
            clock=clock,
            max_reference_age=max_reference_age,
            max_quote_age_seconds=max_quote_age_seconds,
        )
        report.proofs.update(proofs)
        report.stage = "proofs"

        if symbol not in promoted:
            report.stage, report.code = "proofs", "target_not_promoted"
            return report

        report.stage = "promotion"
        as_of = clock()
        portfolio = promote_portfolio(
            snapshot,
            quotes=promoted,
            received_at=received,
            as_of=as_of,
            snapshot_id=f"port_gate4{as_of.strftime('%Y%m%d%H%M%S')}",
        )
        identity_proof = promoted[symbol].identity
        sizing = SizingConfig(
            quantity_increment=identity_proof.quantity_increment,
            price_increment=identity_proof.price_increment,
            min_notional=Decimal("1"),
            max_notional=risk_config.exposure.max_order_notional,
            cash_reserve=(
                portfolio.portfolio.equity * risk_config.exposure.min_cash_reserve_weight
            ).quantize(Decimal("0.01")),
        )
        context = StrategyContext(
            as_of=as_of,
            research=research,
            portfolio=portfolio.portfolio,
            strategy_state=strategy_state,
        )
        config = promoted_paper_flow_config(
            context=context,
            quote=promoted[symbol],
            portfolio=portfolio,
            risk_config=risk_config,
            sizing_config=sizing,
            exposure_inputs=ExposureInputs(
                sectors=tuple(
                    SectorAssignment(
                        instrument_id=proof.identity.identity.instrument_id, sector=row.sector
                    )
                    for proof in promoted.values()
                    if (row := reference.row_for(proof.identity.identity.symbol)) is not None
                    and row.sector is not None
                ),
                daily_turnover_to_date=_turnover_today(snapshot.orders, received),
                daily_realized_pnl=Decimal("0"),
                daily_unrealized_pnl=_unrealized(portfolio.portfolio),
            ),
            as_of=as_of,
        )

        report.stage = "paper_flow"
        result = run_paper_flow(config)
        report.terminal = result.terminal.value
        report.flow_error = result.error
        report.status = "ok"
        report.stage = "done"
        return report
    except AccountBindingError as exc:
        report.code = exc.code.value
    except PromotionError as exc:
        report.code = exc.code.value
    except RobinhoodMappingError as exc:
        report.code = f"mapping_{exc.code.value}"
    except GatewayReadError as exc:
        report.code = f"gateway_{exc.code.value}"
    except Gate4RehearsalFailure as exc:
        report.code = exc.code
    except (ValidationError, ValueError):
        report.code = "invalid_input"
    return report


def _turnover_today(orders: GatewayReadResult, received: datetime) -> Decimal:
    """Executed notional today (America/New_York) from closed equity orders."""

    day = received.astimezone(_ET).date()
    closed = map_closed_equity_orders(orders, received_at=received)
    return sum(
        (
            execution.price * execution.quantity
            for order in closed.closed_orders
            for execution in order.executions
            if execution.timestamp.astimezone(_ET).date() == day
        ),
        Decimal("0"),
    )


def _unrealized(portfolio: PortfolioSnapshot) -> Decimal | None:
    """Open P&L from promoted positions; unknown cost basis stays unknown (None)."""

    total = Decimal("0")
    for position in portfolio.positions:
        if position.average_cost is None:
            return None
        total += position.market_value - position.average_cost * position.quantity
    return total


def _load_json(path: Path, code: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_RESEARCH_BYTES:
        raise Gate4RehearsalFailure(code)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise Gate4RehearsalFailure(code) from None
    if not isinstance(raw, dict):
        raise Gate4RehearsalFailure(code)
    return raw


def _load_research(path: Path) -> ResearchPacket:
    try:
        return parse_research_packet(_load_json(path, "research_file_invalid"))
    except (ValueError, ValidationError):
        raise Gate4RehearsalFailure("research_file_invalid") from None


def _load_state(path: Path | None) -> StrategyState | None:
    if path is None:
        return None
    try:
        return StrategyState.model_validate(_load_json(path, "strategy_state_invalid"))
    except (ValueError, ValidationError):
        raise Gate4RehearsalFailure("strategy_state_invalid") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ainvest-gate4-rehearsal")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--secrets-dir", type=Path, required=True)
    parser.add_argument("--risk-config", type=Path, required=True)
    parser.add_argument("--instrument-reference", type=Path, required=True)
    parser.add_argument("--research-packet", type=Path, required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--strategy-state", type=Path)
    parser.add_argument("--max-reference-age-days", type=int, default=90)
    return parser


GatewayFactory = Callable[[], AbstractAsyncContextManager[Any]]


async def _run_cli(namespace: argparse.Namespace, gateway_factory: GatewayFactory) -> Gate4Report:
    symbol = str(namespace.symbol).strip().upper()
    if namespace.max_reference_age_days <= 0:
        raise Gate4RehearsalFailure("max_reference_age_invalid")
    try:
        risk = load_risk_rule_config(namespace.risk_config)
        reference = load_instrument_reference(namespace.instrument_reference)
        account = load_robinhood_read_account_number(
            env_file=namespace.env_file, secrets_dir=namespace.secrets_dir
        )
    except ConfigError as exc:
        raise Gate4RehearsalFailure(exc.code.lower()) from None
    if account is None:
        raise Gate4RehearsalFailure("account_binding_missing")
    research = _load_research(namespace.research_packet)
    state = _load_state(namespace.strategy_state)
    today: date = datetime.now(UTC).date()
    async with gateway_factory() as gateway:
        return await run_gate4_rehearsal(
            client=gateway.client,
            account=account,
            symbol=symbol,
            research=research,
            reference=reference,
            risk_config=risk,
            calendar=ExchangeCalendar(valid_from=today, valid_through=today),
            max_reference_age=timedelta(days=namespace.max_reference_age_days),
            strategy_state=state,
        )


def main(
    argv: Sequence[str] | None = None,
    *,
    gateway_factory: GatewayFactory | None = None,
) -> int:
    namespace = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if gateway_factory is None:  # pragma: no cover - real gateway only on the operator Mac
        from ainvest.execution.robinhood.composition import open_read_gateway

        gateway_factory = open_read_gateway
    try:
        report = asyncio.run(_run_cli(namespace, gateway_factory))
    except Gate4RehearsalFailure as exc:
        sys.stdout.write(
            json.dumps({"command": "gate4_rehearsal", "status": "error", "code": exc.code}) + "\n"
        )
        return 2
    except GatewayReadError as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "command": "gate4_rehearsal",
                    "status": "error",
                    "code": f"gateway_{exc.code.value}",
                }
            )
            + "\n"
        )
        return 2
    sys.stdout.write(report.to_json() + "\n")
    return 0 if report.status == "ok" else 1


__all__ = [
    "Gate4RehearsalFailure",
    "Gate4Report",
    "MarketReadPort",
    "RehearsalReadPort",
    "build_parser",
    "main",
    "promote_symbols",
    "run_gate4_rehearsal",
]
