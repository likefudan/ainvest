"""Track record metrics, persistence and report."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ainvest.orchestrator.paper_account import PaperAccountState, save_account
from ainvest.orchestrator.strategy_books import BookTrade, CurvePoint, StrategyBook
from ainvest.orchestrator.track_record import (
    REPORT_FILE,
    TRACK_FILE,
    PaperPoint,
    TrackRecord,
    TrackRecordError,
    benchmark_return,
    load_track,
    main,
    max_drawdown,
    performance,
    render_markdown,
    save_track,
    win_rate,
    write_report,
)
from ainvest.schemas.common import ensure_utc

D = [date(2026, 12, d) for d in (1, 2, 3, 4, 7)]


@pytest.mark.unit
def test_max_drawdown_and_win_rate() -> None:
    values = [Decimal(v) for v in ("100", "120", "90", "130", "117")]
    assert max_drawdown(values) == Decimal("0.25")
    assert max_drawdown([Decimal("100"), Decimal("101")]) == 0
    assert win_rate([Decimal("5"), Decimal("-1"), Decimal("0")]) == (3, 1, Decimal(1) / 3)
    assert win_rate([]) == (0, 0, None)


@pytest.mark.unit
def test_benchmark_return_uses_the_last_close_on_or_before_each_day() -> None:
    closes = {D[0]: Decimal("500"), D[1]: Decimal("510"), D[3]: Decimal("550")}
    assert benchmark_return(closes, start=D[0], end=D[4]) == Decimal("0.1")
    assert benchmark_return(closes, start=D[1], end=D[3], strict=True) == Decimal("510") / 500 - 1
    assert benchmark_return(closes, start=D[0], end=D[0], strict=True) is None


def _book() -> StrategyBook:
    return StrategyBook(
        strategy="trend_atr",
        strategy_version="1.0.0",
        opening_cash=Decimal("10000"),
        cash=Decimal("10500"),
        started=D[0],
        last_session=D[3],
        curve=(
            CurvePoint(session=D[0], equity=Decimal("10000"), cash=Decimal("10000"), positions=0),
            CurvePoint(session=D[1], equity=Decimal("9800"), cash=Decimal("9000"), positions=1),
            CurvePoint(session=D[3], equity=Decimal("10500"), cash=Decimal("10500"), positions=0),
        ),
        trades=(
            BookTrade(
                session=D[3],
                symbol="AAPL",
                side="SELL",
                quantity=Decimal("1"),
                price=Decimal("200"),
                fee=Decimal("0.2"),
                realized_pnl=Decimal("500"),
                reason="ATR_TRAILING_STOP",
            ),
        ),
    )


@pytest.mark.unit
def test_performance_compares_books_and_paper_with_spy(tmp_path: Path) -> None:
    account = PaperAccountState.open(
        opening_cash=Decimal("10000"), now=ensure_utc("2026-12-01T15:00:00Z")
    )
    track = TrackRecord(books={"trend_atr": _book()}).with_benchmark(
        {D[0]: Decimal("600"), D[3]: Decimal("612")}
    )
    for day, equity in ((D[1], "10000"), (D[4], "10100"), (D[4], "10200")):
        track = track.with_paper_point(
            PaperPoint(
                trade_date=day,
                equity=Decimal(equity),
                cash=Decimal(equity),
                realized_pnl=Decimal("0"),
                unrealized_pnl=Decimal("0"),
                positions=0,
            )
        )
    assert [p.trade_date for p in track.paper] == [D[1], D[4]]  # one point per day
    perf = performance(account, track)
    book = perf["books"]["trend_atr"]
    assert book["return_pct"] == "5.00" and book["spy_return_pct"] == "2.00"
    assert book["excess_pct"] == "3.00" and book["max_drawdown_pct"] == "2.00"
    assert book["closed_trades"] == 1 and book["win_rate_pct"] == "100.00"
    paper = perf["paper"]
    # SPY from the close before 12-02 (12-01) to the close before 12-07 (12-04).
    assert paper["return_pct"] == "2.00" and paper["spy_return_pct"] == "2.00"
    assert paper["days"] == 2 and paper["win_rate_pct"] is None

    text = render_markdown(account, track)
    assert "trend_atr" in text and "| 总收益 | 2.00% |" in text and "ATR_TRAILING_STOP" in text
    save_track(tmp_path / TRACK_FILE, track)
    assert load_track(tmp_path / TRACK_FILE) == track
    write_report(tmp_path, account, track)
    for name in (TRACK_FILE, REPORT_FILE):
        assert (tmp_path / name).stat().st_mode & 0o077 == 0


@pytest.mark.unit
def test_empty_and_invalid_state(tmp_path: Path) -> None:
    assert load_track(tmp_path / TRACK_FILE) == TrackRecord()
    assert "还没有运行记录" in render_markdown(None, TrackRecord())
    (tmp_path / TRACK_FILE).write_text("{not json")
    with pytest.raises(TrackRecordError):
        load_track(tmp_path / TRACK_FILE)


@pytest.mark.unit
def test_cli_prints_the_report_without_any_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ainvest.orchestrator.daily_paper import ACCOUNT_FILE

    save_account(
        tmp_path / ACCOUNT_FILE,
        PaperAccountState.open(
            opening_cash=Decimal("10000"), now=ensure_utc("2026-12-01T15:00:00Z")
        ),
    )
    save_track(tmp_path / TRACK_FILE, TrackRecord(books={"trend_atr": _book()}))
    assert main(["--state-dir", str(tmp_path)]) == 0
    assert "策略影子账户" in capsys.readouterr().out
    assert main(["--state-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["books"]["trend_atr"]["return_pct"] == "5.00"
    (tmp_path / TRACK_FILE).write_text("[]")
    assert main(["--state-dir", str(tmp_path)]) == 2
