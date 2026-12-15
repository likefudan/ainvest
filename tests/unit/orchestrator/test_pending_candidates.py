"""Pending-approval queue: what gets queued, staleness, rejection memory."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from ainvest.orchestrator.discovery import ScreenRow, Setup
from ainvest.orchestrator.pending_candidates import PendingQueue, update_queue

DAY = date(2026, 12, 14)


def _row(symbol: str, setup: Setup, excluded: str | None = None) -> ScreenRow:
    return ScreenRow(
        symbol=symbol,
        setup=setup,
        excluded=excluded,
        gap_pct=Decimal("-0.5"),
        momentum_pct=Decimal("3"),
        avg_dollar_volume=Decimal("5e7"),
    )


@pytest.mark.unit
def test_only_eligible_setups_outside_the_universe_are_queued() -> None:
    rows = {
        "UP": _row("UP", Setup.CROSS_UP),
        "NEAR": _row("NEAR", Setup.NEAR_CROSS_UP),
        "FLAT": _row("FLAT", Setup.ABOVE),
        "THIN": _row("THIN", Setup.CROSS_UP, excluded="illiquid"),
        "POOL": _row("POOL", Setup.CROSS_UP),
    }
    queue, added = update_queue(
        PendingQueue(),
        today=DAY,
        rows=rows,
        sources={"UP": ["Daily Movers"]},
        outside=["UP", "NEAR", "FLAT", "THIN", "POOL", "MISSING"],
        universe=["POOL"],
    )
    assert added == ["UP", "NEAR"]
    assert {e.symbol for e in queue.entries} == {"UP", "NEAR"}

    again, added = update_queue(
        queue,
        today=DAY + timedelta(days=1),
        rows=rows,
        sources={},
        outside=["UP"],
        universe=["NEAR"],  # accepted into the universe meanwhile
    )
    assert added == []
    [entry] = again.entries
    assert entry.symbol == "UP" and entry.times_seen == 2 and entry.lists == ("Daily Movers",)

    stale, _ = update_queue(
        again, today=DAY + timedelta(days=30), rows={}, sources={}, outside=[], universe=[]
    )
    assert stale.entries == ()


@pytest.mark.unit
def test_rejected_symbols_stay_out_for_thirty_days() -> None:
    rows = {"UP": _row("UP", Setup.CROSS_UP)}
    queue = PendingQueue(rejected={"UP": DAY})
    kept, added = update_queue(
        queue, today=DAY + timedelta(days=5), rows=rows, sources={}, outside=["UP"], universe=[]
    )
    assert added == [] and "UP" in kept.rejected
    later, added = update_queue(
        queue, today=DAY + timedelta(days=31), rows=rows, sources={}, outside=["UP"], universe=[]
    )
    assert added == ["UP"] and later.rejected == {}
