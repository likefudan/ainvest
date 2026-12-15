"""Persistent virtual Paper account for the scheduled daily run.

The owner chose (2026-12-13) a standalone virtual account: it starts from a
configured amount of virtual cash, every Paper fill accumulates into it across
days, and it is valued with real promoted quotes. It is never a mirror of the
Robinhood account and never reaches a broker.

State is one JSON document, written atomically with owner-only permissions.
Money math follows ``ainvest.portfolio.ledger`` (average cost, fees reduce
realized P&L on sells and are paid from cash on buys).
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field

from ainvest.schemas.broker import BrokerFill
from ainvest.schemas.common import (
    DomainModel,
    InstrumentIdentity,
    OrderSide,
    Provenance,
    canonicalize_decimal,
    ensure_utc,
)
from ainvest.schemas.market import MarketQuote
from ainvest.schemas.portfolio import (
    AccountScope,
    ExposureSnapshot,
    PortfolioSnapshot,
    PositionSnapshot,
)
from ainvest.schemas.strategy import StrategyState

ACCOUNT_SOURCE: Final = "ainvest.paper_account"
MAX_STATE_BYTES: Final = 4 * 1024 * 1024
_MONEY: Final = Decimal("0.000001")
_WEIGHT: Final = Decimal("0.00000001")


class PaperAccountError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _money(value: Decimal) -> Decimal:
    return canonicalize_decimal(value.quantize(_MONEY, rounding=ROUND_HALF_EVEN))


class PaperHolding(DomainModel):
    instrument: InstrumentIdentity
    quantity: Annotated[Decimal, Field(gt=0)]
    average_cost: Annotated[Decimal, Field(gt=0)]
    #: Strategy whose signal opened the position (None before tagging existed).
    strategy: str | None = None


class PaperTrade(DomainModel):
    trade_date: date
    filled_at: datetime
    symbol: str
    side: OrderSide
    quantity: Annotated[Decimal, Field(gt=0)]
    price: Annotated[Decimal, Field(gt=0)]
    fee: Annotated[Decimal, Field(ge=0)]
    realized_pnl: Decimal
    fill_id: str
    proposal_id: str
    research_id: str
    approval: Literal["paper_auto"]
    #: Strategy the trade is attributed to: the signal's strategy on a buy,
    #: the strategy that opened the position on a sell.
    strategy: str | None = None


class SubmissionRecord(DomainModel):
    """Enough of each Paper submission to feed pre-trade duplicate checks."""

    client_order_id: str
    order_hash: str
    instrument_id: str
    symbol: str
    side: OrderSide
    submitted_at: datetime
    proposal_id: str


class PaperAccountState(DomainModel):
    schema_version: Literal["1.0"] = "1.0"
    created_at: datetime
    opening_cash: Annotated[Decimal, Field(gt=0)]
    cash: Annotated[Decimal, Field(ge=0)]
    realized_pnl: Decimal = Decimal("0")
    fees_paid: Annotated[Decimal, Field(ge=0)] = Decimal("0")
    holdings: tuple[PaperHolding, ...] = ()
    trades: tuple[PaperTrade, ...] = ()
    submissions: tuple[SubmissionRecord, ...] = ()
    strategy_states: dict[str, StrategyState] = Field(default_factory=dict)
    #: Known research spend per calendar month ("YYYY-MM"), list-price USD.
    research_spend: dict[str, Decimal] = Field(default_factory=dict)
    run_count: Annotated[int, Field(ge=0)] = 0
    last_run_date: date | None = None

    @classmethod
    def open(cls, *, opening_cash: Decimal, now: datetime) -> PaperAccountState:
        return cls(created_at=ensure_utc(now), opening_cash=opening_cash, cash=opening_cash)

    def holding(self, instrument_id: str) -> PaperHolding | None:
        return next((h for h in self.holdings if h.instrument.instrument_id == instrument_id), None)

    def snapshot(
        self, *, quotes: Mapping[str, MarketQuote], as_of: datetime, snapshot_id: str
    ) -> PortfolioSnapshot:
        """Value the account with promoted quotes; an unquoted holding fails closed."""

        moment = ensure_utc(as_of)
        valued: list[tuple[PaperHolding, Decimal]] = []
        for holding in self.holdings:
            quote = quotes.get(holding.instrument.symbol)
            if quote is None or quote.instrument != holding.instrument:
                raise PaperAccountError("holding_unquoted")
            valued.append((holding, _money(holding.quantity * quote.last_price)))
        gross = sum((value for _, value in valued), Decimal("0"))
        equity = canonicalize_decimal(self.cash + gross)
        positions = tuple(
            PositionSnapshot(
                instrument=holding.instrument,
                quantity=holding.quantity,
                market_value=value,
                portfolio_weight=Decimal("0")
                if equity == 0
                else canonicalize_decimal((value / equity).quantize(_WEIGHT)),
                average_cost=holding.average_cost,
            )
            for holding, value in valued
        )
        return PortfolioSnapshot(
            snapshot_id=snapshot_id,
            account_scope=AccountScope.PAPER,
            as_of=moment,
            currency="USD",
            cash=self.cash,
            buying_power=self.cash,
            equity=equity,
            positions=positions,
            open_orders=(),
            exposure=ExposureSnapshot(
                cash=self.cash,
                equity=equity,
                gross_market_value=gross,
                net_market_value=gross,
                largest_position_weight=max(
                    (p.portfolio_weight for p in positions), default=Decimal("0")
                ),
                position_count=len(positions),
            ),
            provenance=Provenance(source=ACCOUNT_SOURCE, observed_at=moment, received_at=moment),
        )

    def apply_fills(
        self,
        fills: tuple[BrokerFill, ...],
        *,
        side: OrderSide,
        instrument: InstrumentIdentity,
        fee_bps: Decimal,
        trade_date: date,
        proposal_id: str,
        research_id: str,
        strategy: str | None = None,
    ) -> PaperAccountState:
        """Return the account after these fills; never partially applied."""

        cash, realized, fees_paid = self.cash, self.realized_pnl, self.fees_paid
        holdings = {h.instrument.instrument_id: h for h in self.holdings}
        trades = list(self.trades)
        known = {t.fill_id for t in self.trades}
        for fill in sorted(fills, key=lambda f: (f.filled_at, f.fill_id)):
            if fill.fill_id in known:
                raise PaperAccountError("duplicate_fill")
            notional = _money(fill.quantity * fill.price)
            fee = _money(notional * fee_bps / Decimal("10000"))
            current = holdings.get(instrument.instrument_id)
            pnl = Decimal("0")
            attributed = strategy
            if side is OrderSide.BUY:
                debit = notional + fee
                if debit > cash:
                    raise PaperAccountError("insufficient_cash")
                cash -= debit
                if current is None:
                    holdings[instrument.instrument_id] = PaperHolding(
                        instrument=instrument,
                        quantity=fill.quantity,
                        average_cost=fill.price,
                        strategy=strategy,
                    )
                else:
                    quantity = current.quantity + fill.quantity
                    cost = current.average_cost * current.quantity + notional
                    holdings[instrument.instrument_id] = current.model_copy(
                        update={
                            "quantity": canonicalize_decimal(quantity),
                            "average_cost": _money(cost / quantity),
                        }
                    )
            else:
                if current is None or fill.quantity > current.quantity:
                    raise PaperAccountError("insufficient_position")
                attributed = current.strategy or strategy
                pnl = _money((fill.price - current.average_cost) * fill.quantity - fee)
                cash += notional - fee
                realized += pnl
                left = canonicalize_decimal(current.quantity - fill.quantity)
                if left == 0:
                    del holdings[instrument.instrument_id]
                else:
                    holdings[instrument.instrument_id] = current.model_copy(
                        update={"quantity": left}
                    )
            fees_paid += fee
            known.add(fill.fill_id)
            trades.append(
                PaperTrade(
                    trade_date=trade_date,
                    filled_at=fill.filled_at,
                    symbol=instrument.symbol,
                    side=side,
                    quantity=fill.quantity,
                    price=fill.price,
                    fee=fee,
                    realized_pnl=pnl,
                    fill_id=fill.fill_id,
                    proposal_id=proposal_id,
                    research_id=research_id,
                    approval="paper_auto",
                    strategy=attributed,
                )
            )
        return self.model_copy(
            update={
                "cash": _money(cash),
                "realized_pnl": _money(realized),
                "fees_paid": _money(fees_paid),
                "holdings": tuple(holdings[key] for key in sorted(holdings)),
                "trades": tuple(trades),
            }
        )


def load_account(path: Path) -> PaperAccountState | None:
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
        raise PaperAccountError("account_file_invalid")
    try:
        return PaperAccountState.model_validate_json(path.read_bytes())
    except ValueError:
        raise PaperAccountError("account_file_invalid") from None


def write_private(path: Path, text: str) -> None:
    """Atomic owner-only write (0600) in the same directory."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save_account(path: Path, state: PaperAccountState) -> None:
    write_private(path, json.dumps(state.model_dump(mode="json"), indent=1, sort_keys=True))


__all__ = [
    "ACCOUNT_SOURCE",
    "PaperAccountError",
    "PaperAccountState",
    "PaperHolding",
    "PaperTrade",
    "SubmissionRecord",
    "load_account",
    "save_account",
    "write_private",
]
