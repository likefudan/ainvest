"""Proven Robinhood reads drive a Paper-only flow (P06-T2 Part 2)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Mapping
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from ainvest.data.calendar_port import FakeMarketCalendar
from ainvest.execution.robinhood.account_binding import (
    BoundAccountSnapshot,
    read_request_bound_snapshot,
)
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    ReviewedInstrument,
    verify_instrument_identity,
)
from ainvest.execution.robinhood.mappers import (
    map_closed_equity_orders,
    map_equity_quotes,
    map_equity_tradability,
)
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.prose import discard_provider_prose
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.session_proof import verify_regular_session
from ainvest.orchestrator import PaperFlowTerminal, run_paper_flow
from ainvest.orchestrator.fixtures import (
    make_exposure_inputs,
    make_risk_config,
    make_sizing_config,
    make_strategy_context,
)
from ainvest.orchestrator.robinhood_promotion import (
    PromotedQuote,
    PromotionError,
    PromotionFailure,
    promote_instrument,
    promote_portfolio,
    promote_quote,
    promoted_paper_flow_config,
)
from ainvest.risk import AllowlistEntry
from ainvest.schemas.common import AssetType, ensure_utc
from ainvest.schemas.portfolio import AccountScope

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "rh_mcp" / "current"
# Monday 2026-08-10 11:00 America/New_York: regular session.
TRADE_AT = "2026-08-10T15:00:00Z"
QUOTE_AT = "2026-08-10T15:00:01Z"
RECEIVED_AT = "2026-08-10T15:00:03Z"
AS_OF = ensure_utc("2026-08-10T15:00:05Z")
ACCOUNT = SecretStr("SENSITIVE-1234")
INSTRUMENT_ID = "instrument-aapl-123"


def _raw(name: str) -> dict[str, Any]:
    for part in ("p06-t1-part1", "p06-t1-part2"):
        path = FIXTURES / part / f"{name}.json"
        if path.exists():
            return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    raise FileNotFoundError(name)


def _gateway(capability: str, raw: Mapping[str, Any], digest: str) -> GatewayReadResult:
    payload = discard_provider_prose(dict(raw))
    assert isinstance(payload, dict)
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=EXPECTED_MANIFEST_DIGEST,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=f"sha256:{digest * 64}",
        observed_at=RECEIVED_AT,
        payload=payload,
        warnings=(),
    )


def _portfolio_raw(*, options: str = "0", equity: str = "841.60") -> dict[str, Any]:
    raw = _raw("get_portfolio")
    data = raw["data"]
    data.update(
        options_value=options,
        crypto_value="0",
        equity_value=equity,
        cash="9000.00",
    )
    data["total_value"] = str(Decimal(equity) + Decimal("9000.00") + Decimal(options))
    data["buying_power"]["buying_power"] = "9000.00"
    return raw


class _AccountClient:
    def __init__(
        self, *, portfolio: dict[str, Any], orders: dict[str, Any], positions: dict[str, Any]
    ) -> None:
        self._portfolio = portfolio
        self._orders = orders
        self._positions = positions

    async def read_accounts(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        return _gateway("get_accounts", _raw("get_accounts"), "1")

    async def read_portfolio(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        return _gateway("get_portfolio", self._portfolio, "2")

    async def read_equity_positions(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        return _gateway("get_equity_positions", self._positions, "3")

    async def read_equity_orders(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        return _gateway("get_equity_orders", self._orders, "4")


def _snapshot(
    *,
    portfolio: dict[str, Any] | None = None,
    orders: dict[str, Any] | None = None,
    positions: dict[str, Any] | None = None,
) -> BoundAccountSnapshot:
    client = _AccountClient(
        portfolio=portfolio or _portfolio_raw(),
        orders=orders or _raw("get_equity_orders"),
        positions=positions or _raw("get_equity_positions"),
    )
    return asyncio.run(read_request_bound_snapshot(client, account=ACCOUNT))


def _promoted_quote(*, asset_type: str = "EQUITY") -> PromotedQuote:
    quotes_raw = _raw("get_equity_quotes")
    quote = quotes_raw["data"]["results"][0]["quote"]
    quote.update(venue_last_trade_time=TRADE_AT, venue_bid_time=QUOTE_AT, venue_ask_time=QUOTE_AT)
    quotes = map_equity_quotes(
        _gateway("get_equity_quotes", quotes_raw, "5"),
        received_at=RECEIVED_AT,
        max_quote_age_seconds=15,
    )
    tradability = map_equity_tradability(
        _gateway("get_equity_tradability", _raw("get_equity_tradability"), "6"),
        received_at=RECEIVED_AT,
        expected_symbols=("AAPL", "MSFT"),
    )
    closed_raw = json.loads(
        (FIXTURES / "p06-t1-part2" / "get_equity_orders.json").read_text(encoding="utf-8")
    )
    orders = map_closed_equity_orders(
        _gateway("get_equity_orders", closed_raw, "7"), received_at=RECEIVED_AT
    )
    session = verify_regular_session(
        quotes.quotes[0],
        quote_evidence=quotes.evidence,
        tradability=tradability.tradabilities[0],
        tradability_evidence=tradability.evidence,
        received_at=RECEIVED_AT,
        calendar=FakeMarketCalendar(),
    )
    reference = InstrumentReferenceTable(
        reference_version="test-1",
        instruments=(
            ReviewedInstrument.model_validate(
                {
                    "symbol": "AAPL",
                    "robinhood_instrument_id": INSTRUMENT_ID,
                    "exchange_mic": "XNAS",
                    "currency": "USD",
                    "asset_type": asset_type,
                    "country": "US",
                    "price_increment": "0.01",
                    "quantity_increment": "1",
                    "reviewed_at": "2026-08-01T00:00:00Z",
                    "reviewed_by": "owner",
                }
            ),
        ),
    )
    identity = verify_instrument_identity(
        "AAPL",
        reference=reference,
        observed=orders.closed_orders[0].instrument,
        observed_evidence=orders.evidence,
        tradability=tradability.tradabilities[0],
        tradability_evidence=tradability.evidence,
        now=AS_OF,
        max_reference_age=timedelta(days=90),
    )
    return promote_quote(
        quotes.quotes[0], quote_evidence=quotes.evidence, session=session, identity=identity
    )


@pytest.mark.integration
def test_held_position_and_open_order_are_promoted_with_canonical_identity() -> None:
    quote = _promoted_quote()
    promoted = promote_portfolio(
        _snapshot(),
        quotes={"AAPL": quote},
        received_at=RECEIVED_AT,
        as_of=AS_OF,
        snapshot_id="port_rhpromoted0001",
    )
    portfolio = promoted.portfolio
    assert portfolio.account_scope is AccountScope.PAPER
    assert portfolio.buying_power <= portfolio.cash
    assert portfolio.positions[0].instrument.instrument_id == INSTRUMENT_ID
    assert portfolio.positions[0].market_value == Decimal("840.40")
    assert portfolio.equity == Decimal("9840.40")
    assert [order.order_id for order in portfolio.open_orders] == ["order-open-123"]
    assert promoted.binding.binding == "request_bound"


@pytest.mark.integration
def test_proven_reads_drive_paper_flow_to_simulated_fill() -> None:
    quote = _promoted_quote()
    empty_orders = _raw("get_equity_orders")
    empty_orders["data"]["orders"] = []
    empty_positions = _raw("get_equity_positions")
    empty_positions["data"]["positions"] = []
    promoted = promote_portfolio(
        _snapshot(
            portfolio=_portfolio_raw(equity="0"),
            orders=empty_orders,
            positions=empty_positions,
        ),
        quotes={"AAPL": quote},
        received_at=RECEIVED_AT,
        as_of=AS_OF,
        snapshot_id="port_rhpromoted0007",
    )
    risk_config = make_risk_config(
        allowlist=(
            AllowlistEntry(
                instrument_id=INSTRUMENT_ID,
                symbol="AAPL",
                exchange="XNAS",
                currency="USD",
                asset_type=AssetType.EQUITY,
            ),
        )
    )
    context = make_strategy_context().model_copy(update={"as_of": AS_OF})
    config = promoted_paper_flow_config(
        context=context,
        quote=quote,
        portfolio=promoted,
        risk_config=risk_config,
        sizing_config=make_sizing_config(),
        exposure_inputs=make_exposure_inputs(instrument_id=INSTRUMENT_ID),
        as_of=AS_OF,
    )
    assert config.write_port is None
    assert config.instrument.instrument_id == INSTRUMENT_ID
    assert config.context.portfolio == promoted.portfolio

    pending = run_paper_flow(config)
    assert pending.terminal is PaperFlowTerminal.APPROVAL_PENDING, pending.error

    approved = run_paper_flow(dataclasses.replace(config, inject_approval=True))
    assert approved.terminal in {
        PaperFlowTerminal.FILLED,
        PaperFlowTerminal.PARTIALLY_FILLED,
    }, approved.error


@pytest.mark.integration
def test_portfolio_with_non_equity_holdings_or_mismatch_fails_closed() -> None:
    quote = _promoted_quote()
    with pytest.raises(PromotionError) as other_assets:
        promote_portfolio(
            _snapshot(portfolio=_portfolio_raw(options="200.00")),
            quotes={"AAPL": quote},
            received_at=RECEIVED_AT,
            as_of=AS_OF,
            snapshot_id="port_rhpromoted0002",
        )
    assert other_assets.value.code is PromotionFailure.NON_EQUITY_HOLDINGS

    with pytest.raises(PromotionError) as mismatch:
        promote_portfolio(
            _snapshot(portfolio=_portfolio_raw(equity="1200.00")),
            quotes={"AAPL": quote},
            received_at=RECEIVED_AT,
            as_of=AS_OF,
            snapshot_id="port_rhpromoted0003",
        )
    assert mismatch.value.code is PromotionFailure.EQUITY_VALUE_MISMATCH

    with pytest.raises(PromotionError) as unpromoted:
        promote_portfolio(
            _snapshot(),
            quotes={},
            received_at=RECEIVED_AT,
            as_of=AS_OF,
            snapshot_id="port_rhpromoted0004",
        )
    assert unpromoted.value.code is PromotionFailure.POSITION_UNPROMOTED


@pytest.mark.integration
def test_paginated_or_dollar_orders_fail_closed() -> None:
    quote = _promoted_quote()
    paged = _raw("get_equity_orders")
    paged["data"]["next"] = "cursor-2"
    with pytest.raises(PromotionError) as page:
        promote_portfolio(
            _snapshot(orders=paged),
            quotes={"AAPL": quote},
            received_at=RECEIVED_AT,
            as_of=AS_OF,
            snapshot_id="port_rhpromoted0005",
        )
    assert page.value.code in {PromotionFailure.RESULT_PAGINATED, PromotionFailure.READ_INVALID}

    other = deepcopy(_raw("get_equity_orders"))
    other["data"]["orders"][0]["instrument_id"] = "instrument-other-999"
    with pytest.raises(PromotionError) as foreign:
        promote_portfolio(
            _snapshot(orders=other),
            quotes={"AAPL": quote},
            received_at=RECEIVED_AT,
            as_of=AS_OF,
            snapshot_id="port_rhpromoted0006",
        )
    assert foreign.value.code in {
        PromotionFailure.OPEN_ORDER_UNPROMOTED,
        PromotionFailure.READ_INVALID,
    }


@pytest.mark.integration
def test_unverified_proofs_and_etfs_are_refused() -> None:
    quote = _promoted_quote()
    with pytest.raises(PromotionError) as etf:
        promote_instrument(_promoted_quote(asset_type="ETF").identity)
    assert etf.value.code is PromotionFailure.ETF_LEVERAGE_UNKNOWN

    from ainvest.execution.robinhood.identity_proof import IdentityProofFailure, IdentityProofResult
    from ainvest.execution.robinhood.session_proof import SessionProofFailure, SessionProofResult

    unverified_session = SessionProofResult(
        symbol="AAPL", verified=False, failures=(SessionProofFailure.CALENDAR_UNKNOWN,)
    )
    unverified_identity = IdentityProofResult(
        symbol="AAPL", verified=False, failures=(IdentityProofFailure.REFERENCE_MISSING,)
    )
    quotes_raw = _raw("get_equity_quotes")
    read = map_equity_quotes(
        _gateway("get_equity_quotes", quotes_raw, "5"),
        received_at=RECEIVED_AT,
        max_quote_age_seconds=86_400,
    )
    with pytest.raises(PromotionError) as session:
        promote_quote(
            read.quotes[0],
            quote_evidence=read.evidence,
            session=unverified_session,
            identity=unverified_identity,
        )
    assert session.value.code is PromotionFailure.SESSION_UNVERIFIED
    assert quote.quote.instrument.instrument_id == INSTRUMENT_ID
