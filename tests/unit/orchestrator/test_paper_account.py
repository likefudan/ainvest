"""Virtual Paper account money math and persistence."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ainvest.orchestrator.paper_account import (
    PaperAccountError,
    PaperAccountState,
    load_account,
    save_account,
)
from ainvest.schemas.broker import BrokerFill
from ainvest.schemas.common import AssetType, InstrumentIdentity, OrderSide, ensure_utc

NOW = ensure_utc("2026-08-10T15:00:00Z")
AAPL = InstrumentIdentity(
    instrument_id="instrument-aapl-123",
    symbol="AAPL",
    exchange="XNAS",
    currency="USD",
    asset_type=AssetType.EQUITY,
    identity_as_of=NOW,
)


def _fill(fill_id: str, qty: str, price: str) -> BrokerFill:
    return BrokerFill(
        fill_id=fill_id,
        broker_order_id="paper_1",
        quantity=Decimal(qty),
        price=Decimal(price),
        filled_at=NOW,
    )


def _apply(state: PaperAccountState, side: OrderSide, *fills: BrokerFill) -> PaperAccountState:
    return state.apply_fills(
        fills,
        side=side,
        instrument=AAPL,
        fee_bps=Decimal("10"),
        trade_date=date(2026, 8, 10),
        proposal_id="ordp_test0001",
        research_id="rsch_test0001",
    )


@pytest.mark.unit
def test_buy_average_cost_then_sell_realizes_pnl_net_of_fee(tmp_path: Path) -> None:
    state = PaperAccountState.open(opening_cash=Decimal("10000"), now=NOW)
    state = _apply(state, OrderSide.BUY, _fill("fill_1", "2", "100"), _fill("fill_2", "2", "110"))
    assert state.holdings[0].average_cost == Decimal("105")
    assert state.cash == Decimal("10000") - Decimal("420") - Decimal("0.42")
    state = _apply(state, OrderSide.SELL, _fill("fill_3", "4", "120"))
    assert state.holdings == ()
    assert state.realized_pnl == Decimal("60") - Decimal("0.48")
    assert state.cash == Decimal("10059.10")
    path = tmp_path / "acct.json"
    save_account(path, state)
    assert path.stat().st_mode & 0o077 == 0
    assert load_account(path) == state


@pytest.mark.unit
def test_rejects_oversell_overspend_and_duplicate_fill() -> None:
    state = PaperAccountState.open(opening_cash=Decimal("100"), now=NOW)
    with pytest.raises(PaperAccountError, match="insufficient_cash"):
        _apply(state, OrderSide.BUY, _fill("fill_1", "1", "100"))
    with pytest.raises(PaperAccountError, match="insufficient_position"):
        _apply(state, OrderSide.SELL, _fill("fill_1", "1", "10"))
    state = _apply(state, OrderSide.BUY, _fill("fill_1", "1", "10"))
    with pytest.raises(PaperAccountError, match="duplicate_fill"):
        _apply(state, OrderSide.BUY, _fill("fill_1", "1", "10"))


@pytest.mark.unit
def test_unquoted_holding_fails_closed() -> None:
    state = PaperAccountState.open(opening_cash=Decimal("1000"), now=NOW)
    state = _apply(state, OrderSide.BUY, _fill("fill_1", "1", "10"))
    with pytest.raises(PaperAccountError, match="holding_unquoted"):
        state.snapshot(quotes={}, as_of=NOW, snapshot_id="port_test0001")


@pytest.mark.unit
def test_sell_is_attributed_to_the_strategy_that_opened_the_position() -> None:
    state = PaperAccountState.open(opening_cash=Decimal("10000"), now=NOW)
    state = state.apply_fills(
        (_fill("fill_1", "1", "100"),),
        side=OrderSide.BUY,
        instrument=AAPL,
        fee_bps=Decimal("10"),
        trade_date=date(2026, 8, 10),
        proposal_id="ordp_test0001",
        research_id="rsch_test0001",
        strategy="moving_average",
    )
    assert state.holdings[0].strategy == "moving_average"
    state = state.apply_fills(
        (_fill("fill_2", "1", "110"),),
        side=OrderSide.SELL,
        instrument=AAPL,
        fee_bps=Decimal("10"),
        trade_date=date(2026, 8, 11),
        proposal_id="ordp_test0002",
        research_id="rsch_test0002",
        strategy="other",
    )
    assert [t.strategy for t in state.trades] == ["moving_average", "moving_average"]
    # Accounts saved before tagging existed still load.
    legacy = state.model_dump(mode="json")
    for trade in legacy["trades"]:
        del trade["strategy"]
    assert PaperAccountState.model_validate(legacy).trades[0].strategy is None
