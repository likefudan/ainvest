"""Deterministic daily screen: setups, filters, ranking and warm start."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from ainvest.orchestrator.discovery import (
    DiscoveryConfig,
    ScreenRow,
    Setup,
    batches,
    score,
    screen,
    warm_state,
)
from ainvest.schemas.common import ensure_utc
from ainvest.strategies.reference.moving_average.strategy import (
    previous_fast_above,
    relationship_state,
)

VOL = [Decimal(10**6)] * 60
NOW = ensure_utc("2026-08-10T15:00:00Z")


def _cross_up(slope: Decimal = Decimal("0.5")) -> list[Decimal]:
    falling = [Decimal("220") - Decimal(i) * slope for i in range(59)]
    for jump in range(1, 400):
        closes = [*falling, falling[-1] + Decimal(jump)]
        if score("X", closes, VOL, DiscoveryConfig()).setup is Setup.CROSS_UP:
            return closes
    raise AssertionError


def test_setups() -> None:
    config = DiscoveryConfig()
    rising = [Decimal(100 + i) for i in range(60)]
    falling = [Decimal(200 - i) for i in range(60)]
    assert score("X", rising, VOL, config).setup is Setup.ABOVE
    assert score("X", falling, VOL, config).setup is Setup.BELOW
    row = score("X", _cross_up(), VOL, config)
    assert row.setup is Setup.CROSS_UP
    assert row.fast_above is True and row.previous_fast_above is False
    # Mirror image of a cross up is a cross down.
    down = [Decimal(400) - c for c in _cross_up()]
    assert score("X", down, VOL, config).setup is Setup.CROSS_DOWN


def test_near_cross_needs_a_small_closing_gap() -> None:
    # Flat, then a mild dip that is recovering: SMA 20 just under SMA 50.
    closes = [Decimal(100)] * 40 + [Decimal(99)] * 18 + [Decimal("100.5"), Decimal(101)]
    row = score("X", closes, VOL, DiscoveryConfig())
    assert row.setup is Setup.NEAR_CROSS_UP
    assert score("X", closes, VOL, DiscoveryConfig(near_cross_pct=Decimal(0))).setup is (
        Setup.BELOW
    )


def test_filters_only_block_candidacy() -> None:
    cheap = [c / 100 for c in _cross_up()]
    row = score("X", cheap, VOL, DiscoveryConfig())
    assert row.excluded == "price_below_min" and row.setup is Setup.CROSS_UP
    thin = score("X", _cross_up(), [Decimal(1)] * 60, DiscoveryConfig())
    assert thin.excluded == "illiquid" and thin.previous_fast_above is False
    assert score("X", _cross_up()[-40:], VOL, DiscoveryConfig()).excluded == "history_short"


def _reads(series: dict[str, list[Decimal]], sessions: list[date]) -> list[object]:
    from ainvest.execution.robinhood.read_models import HistoricalsRead

    observed = "2026-08-10T15:00:00Z"
    return [
        HistoricalsRead.model_validate(
            {
                "series": [
                    {
                        "instrument": {"symbol": symbol},
                        "interval": "day",
                        "bounds": "regular",
                        "bars": [
                            {
                                "begins_at": f"{day.isoformat()}T00:00:00Z",
                                "open": str(close),
                                "high": str(close),
                                "low": str(close),
                                "close": str(close),
                                "volume": "1000000",
                            }
                            for day, close in zip(sessions, closes, strict=True)
                        ],
                    }
                    for symbol, closes in series.items()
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
    ]


def test_screen_ranks_crosses_by_momentum_and_skips_quiet_holdings() -> None:
    sessions = [date(2026, 5, 1) + timedelta(days=i) for i in range(60)]
    steep, mild = _cross_up(Decimal("0.5")), _cross_up(Decimal("0.1"))
    rising = [Decimal(100 + i) for i in range(60)]
    reads = _reads({"A": mild, "B": steep, "C": steep, "H": rising, "W": rising}, sessions)
    result = screen(
        reads,  # type: ignore[arg-type]
        universe=["A", "B", "C", "H", "W", "MISSING"],
        always=["W"],
        held=["H", "C"],
        stored_states={"H": relationship_state(fast_above=True, as_of=NOW)},
        sessions=sessions,
        config=DiscoveryConfig(max_candidates=1),
    )
    # C is held (no stored state: researched), W is always researched.
    assert result.holdings_triggered == ["C"]
    assert result.holdings_quiet == ["H"]
    assert len(result.candidates) == 1 and result.candidates[0] in {"A", "B"}
    assert result.rows["MISSING"].excluded == "history_unavailable"
    summary = result.summary(universe=6)
    assert summary["excluded"] == {"history_unavailable": 1}


def test_warm_state_records_previous_relationship() -> None:
    row = ScreenRow(symbol="X", setup=Setup.CROSS_UP, fast_above=True, previous_fast_above=False)
    assert previous_fast_above(warm_state(row, as_of=NOW)) is False
    assert warm_state(ScreenRow(symbol="X", excluded="history_short"), as_of=NOW) is None
    assert warm_state(None, as_of=NOW) is None


def test_batches() -> None:
    assert batches(list("abcde"), 2) == [["a", "b"], ["c", "d"], ["e"]]
    assert batches([], 75) == []
