"""Promote proven Robinhood reads into Paper-flow inputs (P06-T2 Part 2).

This is the only path from Robinhood display reads into Strategy/Sizer/Risk.
It consumes the three promotion proofs and refuses everything else:

* a quote is promoted only with a verified :class:`RegularSessionProof` for
  that exact quote result and a verified :class:`CanonicalInstrumentProof`
  built from the same tradability read and manifest;
* the instrument is promoted only from a canonical identity proof. ETFs fail
  closed until the reference records leveraged/inverse status;
* the portfolio is promoted only from a :class:`BoundAccountSnapshot`
  (request-bound Agentic account). It must hold only cash and equities whose
  identity and price were promoted in the same run; other asset classes,
  unpaged results, dollar-based open orders, or a provider equity value that
  disagrees with the recomputed position value all fail closed. The result
  is Paper-scoped with buying power capped at cash; the attached binding
  proof records its Agentic-account origin.

Execution is never chosen here: :func:`promoted_paper_flow_config` always
leaves ``write_port`` unset, so ``run_paper_flow`` uses ``PaperBroker``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Final

from ainvest.execution.robinhood.account_binding import AccountBindingProof, BoundAccountSnapshot
from ainvest.execution.robinhood.identity_proof import (
    CanonicalInstrumentProof,
    IdentityProofResult,
)
from ainvest.execution.robinhood.mappers import (
    RobinhoodMappingError,
    map_equity_positions,
    map_open_equity_orders,
    map_portfolio,
)
from ainvest.execution.robinhood.read_models import (
    EquityQuoteRead,
    RobinhoodReadEvidence,
)
from ainvest.execution.robinhood.session_proof import SessionProofResult
from ainvest.orchestrator.paper_loop import PaperFlowConfig
from ainvest.portfolio import SizingConfig
from ainvest.risk import ExposureInputs, InstrumentMetadata, RiskRuleConfig
from ainvest.schemas.common import AssetType, Provenance, ensure_utc
from ainvest.schemas.market import MarketQuote
from ainvest.schemas.portfolio import (
    AccountScope,
    ExposureSnapshot,
    OpenOrderSnapshot,
    PortfolioSnapshot,
    PositionSnapshot,
)
from ainvest.schemas.strategy import StrategyContext

PROMOTION_SOURCE: Final = "robinhood_mcp"
_WEIGHT_QUANT: Final = Decimal("0.000001")
_MONEY_QUANT: Final = Decimal("0.000001")
DEFAULT_EQUITY_TOLERANCE: Final = Decimal("0.01")


class PromotionFailure(StrEnum):
    """Stable, value-free reasons a read could not be promoted into Paper."""

    SESSION_UNVERIFIED = "session_unverified"
    IDENTITY_UNVERIFIED = "identity_unverified"
    SYMBOL_MISMATCH = "symbol_mismatch"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    ETF_LEVERAGE_UNKNOWN = "etf_leverage_unknown"
    NON_EQUITY_HOLDINGS = "non_equity_holdings"
    CURRENCY_UNSUPPORTED = "currency_unsupported"
    RESULT_PAGINATED = "result_paginated"
    POSITION_UNPROMOTED = "position_unpromoted"
    OPEN_ORDER_UNPROMOTED = "open_order_unpromoted"
    EQUITY_VALUE_MISMATCH = "equity_value_mismatch"
    READ_INVALID = "read_invalid"
    FUTURE_INPUT = "future_input"


class PromotionError(Exception):
    def __init__(self, code: PromotionFailure) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True)
class PromotedQuote:
    quote: MarketQuote
    identity: CanonicalInstrumentProof
    session_proof_digest: str


def promote_quote(
    quote: EquityQuoteRead,
    *,
    quote_evidence: RobinhoodReadEvidence,
    session: SessionProofResult,
    identity: IdentityProofResult,
) -> PromotedQuote:
    """Return a Paper-eligible quote or raise ``PromotionError``."""

    if not session.verified or session.proof is None:
        raise PromotionError(PromotionFailure.SESSION_UNVERIFIED)
    if not identity.verified or identity.proof is None:
        raise PromotionError(PromotionFailure.IDENTITY_UNVERIFIED)
    proof, id_proof = session.proof, identity.proof
    if not quote.symbol == proof.symbol == id_proof.identity.symbol:
        raise PromotionError(PromotionFailure.SYMBOL_MISMATCH)
    if (
        proof.quote_result_digest != quote_evidence.result_digest
        or proof.tradability_result_digest != id_proof.tradability_result_digest
        or not proof.manifest_digest == id_proof.manifest_digest == quote_evidence.manifest_digest
    ):
        raise PromotionError(PromotionFailure.EVIDENCE_MISMATCH)
    if quote.bid is None or quote.ask is None:
        raise PromotionError(PromotionFailure.SESSION_UNVERIFIED)
    market_quote = MarketQuote(
        instrument=id_proof.identity,
        last_price=quote.last_price,
        bid=quote.bid,
        ask=quote.ask,
        currency=id_proof.identity.currency,
        provenance=Provenance(
            source=PROMOTION_SOURCE,
            observed_at=quote_evidence.provenance.observed_at,
            received_at=proof.received_at,
        ),
    )
    return PromotedQuote(
        quote=market_quote,
        identity=id_proof,
        session_proof_digest=proof.quote_result_digest,
    )


def promote_instrument(identity: CanonicalInstrumentProof) -> InstrumentMetadata:
    """Risk metadata from a canonical identity proof (long-only, cash, no options)."""

    if identity.identity.asset_type is not AssetType.EQUITY:
        raise PromotionError(PromotionFailure.ETF_LEVERAGE_UNKNOWN)
    ident = identity.identity
    return InstrumentMetadata(
        instrument_id=ident.instrument_id,
        symbol=ident.symbol,
        exchange=ident.exchange,
        currency=ident.currency,
        asset_type=ident.asset_type,
        tradable=True,
        price_increment=identity.price_increment,
        quantity_increment=identity.quantity_increment,
        is_leveraged_or_inverse=False,
        allows_short=False,
        allows_margin=False,
        is_option=False,
        is_crypto=False,
    )


@dataclass(frozen=True)
class PromotedPortfolio:
    portfolio: PortfolioSnapshot
    binding: AccountBindingProof


def _q(value: Decimal, quant: Decimal) -> Decimal:
    return value.quantize(quant, rounding=ROUND_HALF_EVEN)


def promote_portfolio(
    snapshot: BoundAccountSnapshot,
    *,
    quotes: Mapping[str, PromotedQuote],
    received_at: datetime | str,
    as_of: datetime | str,
    snapshot_id: str,
    equity_tolerance: Decimal = DEFAULT_EQUITY_TOLERANCE,
) -> PromotedPortfolio:
    """Bound account snapshot → strict long-only cash/equity PortfolioSnapshot."""

    moment = ensure_utc(as_of)
    received = ensure_utc(received_at)
    if received > moment:
        raise PromotionError(PromotionFailure.FUTURE_INPUT)
    try:
        portfolio = map_portfolio(snapshot.portfolio, received_at=received)
        positions = map_equity_positions(snapshot.positions, received_at=received)
        orders = map_open_equity_orders(snapshot.orders, received_at=received)
    except RobinhoodMappingError:
        raise PromotionError(PromotionFailure.READ_INVALID) from None

    if portfolio.currency != "USD" or portfolio.buying_power.currency != "USD":
        raise PromotionError(PromotionFailure.CURRENCY_UNSUPPORTED)
    others = (
        portfolio.options_value,
        portfolio.futures_value,
        portfolio.event_contracts_value,
        portfolio.crypto_value,
        portfolio.mutual_funds_value,
        portfolio.fixed_income_value,
    )
    if any(value != 0 for value in others):
        raise PromotionError(PromotionFailure.NON_EQUITY_HOLDINGS)
    if positions.has_more or orders.has_more:
        raise PromotionError(PromotionFailure.RESULT_PAGINATED)
    for evidence in (portfolio.evidence, positions.evidence, orders.evidence):
        if evidence.manifest_digest != snapshot.proof.manifest_digest:
            raise PromotionError(PromotionFailure.EVIDENCE_MISMATCH)

    valued: list[tuple[PromotedQuote, Decimal, Decimal | None, Decimal]] = []
    for position in positions.positions:
        promoted = quotes.get(position.symbol)
        if promoted is None:
            raise PromotionError(PromotionFailure.POSITION_UNPROMOTED)
        market_value = _q(position.quantity * promoted.quote.last_price, _MONEY_QUANT)
        valued.append((promoted, position.quantity, position.average_buy_price, market_value))

    gross = sum((item[3] for item in valued), Decimal("0"))
    tolerance = max(gross * equity_tolerance, Decimal("1"))
    if abs(portfolio.equity_value - gross) > tolerance:
        raise PromotionError(PromotionFailure.EQUITY_VALUE_MISMATCH)

    cash = portfolio.cash
    equity = cash + gross
    position_rows: list[PositionSnapshot] = []
    for promoted, quantity, average_cost, market_value in valued:
        weight = Decimal("0") if equity == 0 else _q(market_value / equity, _WEIGHT_QUANT)
        position_rows.append(
            PositionSnapshot(
                instrument=promoted.identity.identity,
                quantity=quantity,
                market_value=market_value,
                portfolio_weight=weight,
                average_cost=average_cost,
            )
        )

    open_rows: list[OpenOrderSnapshot] = []
    for order in orders.open_orders:
        promoted = quotes.get(order.symbol)
        if (
            promoted is None
            or order.quantity is None
            or promoted.identity.identity.instrument_id != order.instrument_id
        ):
            raise PromotionError(PromotionFailure.OPEN_ORDER_UNPROMOTED)
        open_rows.append(
            OpenOrderSnapshot(
                order_id=order.order_id,
                instrument=promoted.identity.identity,
                side=order.side,
                quantity=order.quantity,
                submitted_at=order.created_at,
                limit_price=order.limit_price,
                symbol=order.symbol,
            )
        )

    observed = min(
        e.provenance.observed_at for e in (portfolio.evidence, positions.evidence, orders.evidence)
    )
    largest = max((row.portfolio_weight for row in position_rows), default=Decimal("0"))
    result = PortfolioSnapshot(
        snapshot_id=snapshot_id,
        # Execution is Paper, so the snapshot is Paper-scoped; the binding
        # proof records that the values came from the bound Agentic account.
        account_scope=AccountScope.PAPER,
        as_of=moment,
        currency="USD",
        cash=cash,
        # Cash-only Paper: never more than settled cash, whatever margin
        # buying power the provider reports.
        buying_power=min(portfolio.buying_power.amount, cash),
        equity=equity,
        positions=tuple(position_rows),
        open_orders=tuple(open_rows),
        exposure=ExposureSnapshot(
            cash=cash,
            equity=equity,
            gross_market_value=gross,
            net_market_value=gross,
            largest_position_weight=largest,
            position_count=len(position_rows),
        ),
        provenance=Provenance(source=PROMOTION_SOURCE, observed_at=observed, received_at=received),
    )
    return PromotedPortfolio(portfolio=result, binding=snapshot.proof)


def promoted_paper_flow_config(
    *,
    context: StrategyContext,
    quote: PromotedQuote,
    portfolio: PromotedPortfolio,
    risk_config: RiskRuleConfig,
    sizing_config: SizingConfig,
    exposure_inputs: ExposureInputs,
    as_of: datetime,
) -> PaperFlowConfig:
    """Paper-flow inputs from promoted reads. Execution is always PaperBroker."""

    if context.symbol != quote.quote.instrument.symbol:
        raise PromotionError(PromotionFailure.SYMBOL_MISMATCH)
    moment = ensure_utc(as_of)
    if quote.quote.provenance.received_at > moment or portfolio.portfolio.as_of > moment:
        raise PromotionError(PromotionFailure.FUTURE_INPUT)
    bound_context = context.model_copy(update={"portfolio": portfolio.portfolio})
    return PaperFlowConfig(
        context=StrategyContext.model_validate(bound_context.model_dump()),
        quote=quote.quote,
        portfolio=portfolio.portfolio,
        risk_config=risk_config,
        sizing_config=sizing_config,
        instrument=promote_instrument(quote.identity),
        as_of=moment,
        exposure_inputs=exposure_inputs,
        opening_cash=portfolio.portfolio.cash,
        write_port=None,
    )


__all__ = [
    "DEFAULT_EQUITY_TOLERANCE",
    "PROMOTION_SOURCE",
    "PromotedPortfolio",
    "PromotedQuote",
    "PromotionError",
    "PromotionFailure",
    "promote_instrument",
    "promote_portfolio",
    "promote_quote",
    "promoted_paper_flow_config",
]
