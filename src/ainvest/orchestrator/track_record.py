# The report is written for the operator in Chinese; full-width punctuation is intended.
# ruff: noqa: RUF001
"""Daily performance track record for the scheduled Paper run.

One owner-only JSON document in the Paper state directory
(``track-record.json``) keeps:

* the Paper account's equity once per run day (after the run's fills),
* the per-strategy shadow books (:mod:`ainvest.orchestrator.strategy_books`),
* SPY closes by session, the benchmark.

From it :func:`performance` derives the numbers the daily report carries and
:func:`render_markdown` writes ``track-record.md`` beside it: total return,
SPY over the same period, excess return, maximum drawdown, closed trades and
win rate, and the Paper account's P&L by the strategy that opened each
position. Everything here is arithmetic on stored state: no reads, no clock.

The benchmark is close to close. A book's period runs from its start session
to its last processed session. The Paper account's equity is taken during the
run day (after 10:00 ET), so its SPY period runs from the last close before
its first run day to the last close before its latest run day.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from ainvest.orchestrator.paper_account import (
    PaperAccountError,
    PaperAccountState,
    load_account,
    write_private,
)
from ainvest.orchestrator.strategy_books import StrategyBook
from ainvest.schemas.common import DomainModel

TRACK_FILE: Final = "track-record.json"
REPORT_FILE: Final = "track-record.md"
BENCHMARK: Final = "SPY"
MAX_STATE_BYTES: Final = 8 * 1024 * 1024
MAX_POINTS: Final = 2600
UNTAGGED: Final = "untagged"
_PCT: Final = Decimal("0.01")


class TrackRecordError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PaperPoint(DomainModel):
    trade_date: date
    equity: Decimal
    cash: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    positions: Annotated[int, Field(ge=0)]


class TrackRecord(DomainModel):
    schema_version: Literal["1.0"] = "1.0"
    paper: tuple[PaperPoint, ...] = ()
    books: dict[str, StrategyBook] = Field(default_factory=dict)
    #: Benchmark close by session date.
    benchmark: dict[date, Decimal] = Field(default_factory=dict)

    def with_benchmark(self, closes: Mapping[date, Decimal]) -> TrackRecord:
        merged = {**self.benchmark, **closes}
        kept = dict(sorted(merged.items())[-MAX_POINTS:])
        return self.model_copy(update={"benchmark": kept})

    def with_paper_point(self, point: PaperPoint) -> TrackRecord:
        points = (*[p for p in self.paper if p.trade_date != point.trade_date], point)
        ordered = tuple(sorted(points, key=lambda p: p.trade_date))[-MAX_POINTS:]
        return self.model_copy(update={"paper": ordered})


def load_track(path: Path) -> TrackRecord:
    if not path.exists():
        return TrackRecord()
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
        raise TrackRecordError("track_file_invalid")
    try:
        return TrackRecord.model_validate_json(path.read_bytes())
    except ValueError:
        raise TrackRecordError("track_file_invalid") from None


def save_track(path: Path, track: TrackRecord) -> None:
    write_private(path, json.dumps(track.model_dump(mode="json"), indent=1, sort_keys=True))


# --- Metrics ---------------------------------------------------------------


def _pct(value: Decimal) -> str:
    return format((value * 100).quantize(_PCT), "f")


def _usd(value: Decimal) -> str:
    return format(value.quantize(_PCT), "f")


def max_drawdown(equities: Sequence[Decimal]) -> Decimal:
    """Largest peak-to-trough fall as a fraction (0 when never below a peak)."""

    peak = Decimal("0")
    worst = Decimal("0")
    for value in equities:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak)
    return worst


def benchmark_return(
    closes: Mapping[date, Decimal], *, start: date, end: date, strict: bool = False
) -> Decimal | None:
    """Close-to-close return from the last close on/before ``start`` to the
    last close on/before ``end`` (strictly before, with ``strict``)."""

    def at(day: date) -> Decimal | None:
        eligible = [d for d in closes if (d < day if strict else d <= day)]
        return closes[max(eligible)] if eligible else None

    first, last = at(start), at(end)
    if first is None or last is None or first <= 0:
        return None
    return last / first - 1


def win_rate(realized: Sequence[Decimal]) -> tuple[int, int, Decimal | None]:
    """(closed trades, winners, winners / closed)."""

    closed = len(realized)
    wins = sum(1 for value in realized if value > 0)
    return closed, wins, (Decimal(wins) / closed if closed else None)


def _block(
    *,
    opening: Decimal,
    equities: Sequence[Decimal],
    realized: Sequence[Decimal],
    spy: Decimal | None,
) -> dict[str, Any]:
    latest = equities[-1] if equities else opening
    total = latest / opening - 1
    closed, wins, rate = win_rate(realized)
    out: dict[str, Any] = {
        "equity": _usd(latest),
        "return_pct": _pct(total),
        "max_drawdown_pct": _pct(max_drawdown([opening, *equities])),
        "closed_trades": closed,
        "wins": wins,
        "win_rate_pct": None if rate is None else _pct(rate),
        "realized_pnl": _usd(sum(realized, Decimal("0"))),
    }
    if spy is not None:
        out["spy_return_pct"] = _pct(spy)
        out["excess_pct"] = _pct(total - spy)
    return out


def paper_attribution(account: PaperAccountState) -> dict[str, dict[str, str]]:
    """Realized P&L of closed trades and unrealized P&L of holdings, by the
    strategy that opened the position."""

    out: dict[str, dict[str, Any]] = {}

    def row(name: str | None) -> dict[str, Any]:
        return out.setdefault(
            name or UNTAGGED,
            {"realized": Decimal("0"), "unrealized": Decimal("0"), "closed": 0, "wins": 0},
        )

    for trade in account.trades:
        if trade.side.value == "SELL":
            item = row(trade.strategy)
            item["realized"] += trade.realized_pnl
            item["closed"] += 1
            item["wins"] += 1 if trade.realized_pnl > 0 else 0
    return {
        name: {
            "realized_pnl": _usd(values["realized"]),
            "closed_trades": str(values["closed"]),
            "wins": str(values["wins"]),
        }
        for name, values in sorted(out.items())
    }


def paper_performance(account: PaperAccountState, track: TrackRecord) -> dict[str, Any] | None:
    if not track.paper:
        return None
    first, last = track.paper[0], track.paper[-1]
    spy = benchmark_return(
        track.benchmark, start=first.trade_date, end=last.trade_date, strict=True
    )
    block = _block(
        opening=account.opening_cash,
        equities=[p.equity for p in track.paper],
        realized=[t.realized_pnl for t in account.trades if t.side.value == "SELL"],
        spy=spy,
    )
    block.update(
        {
            "started": first.trade_date.isoformat(),
            "days": len(track.paper),
            "unrealized_pnl": _usd(last.unrealized_pnl),
            "positions": last.positions,
            "by_strategy": paper_attribution(account),
        }
    )
    return block


def book_performance(book: StrategyBook, benchmark: Mapping[date, Decimal]) -> dict[str, Any]:
    spy = benchmark_return(benchmark, start=book.started, end=book.last_session)
    block = _block(
        opening=book.opening_cash,
        equities=[p.equity for p in book.curve],
        realized=[t.realized_pnl for t in book.trades if t.side == "SELL"],
        spy=spy,
    )
    block.update(
        {
            "started": book.started.isoformat(),
            "last_session": book.last_session.isoformat(),
            "sessions": len(book.curve),
            "positions": [p.symbol for p in book.positions],
            "pending": [f"{o.side} {o.symbol}" for o in book.pending],
        }
    )
    return block


def performance(account: PaperAccountState | None, track: TrackRecord) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if account is not None:
        paper = paper_performance(account, track)
        if paper is not None:
            out["paper"] = paper
    out["books"] = {
        name: book_performance(book, track.benchmark) for name, book in sorted(track.books.items())
    }
    return out


# --- Report ----------------------------------------------------------------


def _fmt(value: Any, suffix: str = "") -> str:
    return "—" if value is None else f"{value}{suffix}"


def render_markdown(account: PaperAccountState | None, track: TrackRecord) -> str:
    perf = performance(account, track)
    lines = ["# Paper 业绩记录", ""]
    paper = perf.get("paper")
    lines += ["## Paper 账户（SMA 20/50 驱动，真实行情，虚拟资金）", ""]
    if paper is None or account is None:
        lines += ["还没有运行记录。", ""]
    else:
        lines += [
            "| 指标 | 数值 |",
            "|---|---|",
            f"| 起始日 | {paper['started']}（{paper['days']} 个运行日） |",
            f"| 起始资金 | {_usd(account.opening_cash)} |",
            f"| 当前权益 | {paper['equity']} |",
            f"| 总收益 | {paper['return_pct']}% |",
            f"| 同期 SPY | {_fmt(paper.get('spy_return_pct'), '%')} |",
            f"| 超额收益 | {_fmt(paper.get('excess_pct'), '%')} |",
            f"| 最大回撤 | {paper['max_drawdown_pct']}% |",
            f"| 已平仓 / 盈利 | {paper['closed_trades']} / {paper['wins']} |",
            f"| 胜率 | {_fmt(paper['win_rate_pct'], '%')} |",
            f"| 已实现盈亏 | {paper['realized_pnl']} |",
            f"| 未实现盈亏 | {paper['unrealized_pnl']} |",
            f"| 持仓数 | {paper['positions']} |",
            "",
        ]
        if paper["by_strategy"]:
            lines += [
                "### 按策略归因（已平仓）",
                "",
                "| 策略 | 已实现盈亏 | 平仓数 | 盈利数 |",
                "|---|---|---|---|",
            ]
            for name, row in paper["by_strategy"].items():
                lines.append(
                    f"| {name} | {row['realized_pnl']} | {row['closed_trades']} | {row['wins']} |"
                )
            lines.append("")
        holdings = [f"{h.instrument.symbol}（{h.strategy or UNTAGGED}）" for h in account.holdings]
        if holdings:
            lines += [f"当前持仓：{'、'.join(holdings)}", ""]
    lines += [
        "## 策略影子账户（按日 K 线模拟，不下单，无研究费用）",
        "",
        "每个策略各有一个虚拟账户，用同一批股票、同样的费用；信号在收盘产生，下一交易日开盘成交。",
        "",
        "| 策略 | 起始 | 交易日 | 权益 | 收益 | 同期 SPY | 超额 | 最大回撤 | 平仓 | 胜率 | 持仓 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, row in perf["books"].items():
        lines.append(
            f"| {name} | {row['started']} | {row['sessions']} | {row['equity']} | "
            f"{row['return_pct']}% | {_fmt(row.get('spy_return_pct'), '%')} | "
            f"{_fmt(row.get('excess_pct'), '%')} | {row['max_drawdown_pct']}% | "
            f"{row['closed_trades']} | {_fmt(row['win_rate_pct'], '%')} | "
            f"{len(row['positions'])} |"
        )
    if not perf["books"]:
        lines.append("| — | | | | | | | | | | |")
    lines.append("")
    recent = sorted(
        ((name, t) for name, book in track.books.items() for t in book.trades),
        key=lambda item: (item[1].session, item[0], item[1].symbol),
    )[-15:]
    if recent:
        lines += [
            "### 影子账户最近成交",
            "",
            "| 日期 | 策略 | 方向 | 股票 | 价格 | 已实现 | 原因 |",
            "|---|---|---|---|---|---|---|",
        ]
        for name, t in reversed(recent):
            lines.append(
                f"| {t.session} | {name} | {t.side} | {t.symbol} | {t.price} | "
                f"{t.realized_pnl if t.side == 'SELL' else ''} | {t.reason} |"
            )
        lines.append("")
    lines += [
        "说明：收益含 10 bps 手续费和 10 bps 价差/滑点。SPY 为收盘到收盘。"
        "影子账户是模拟，只用来比较策略，不代表 Paper 账户的成交。",
        "",
    ]
    return "\n".join(lines)


def write_report(state_dir: Path, account: PaperAccountState | None, track: TrackRecord) -> None:
    write_private(state_dir / REPORT_FILE, render_markdown(account, track))


def main(argv: Sequence[str] | None = None) -> int:
    """Print the track record from a state directory (no reads, no writes)."""

    parser = argparse.ArgumentParser(prog="ainvest-track-record")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--json", action="store_true", help="print the metrics as JSON")
    namespace = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    from ainvest.orchestrator.daily_paper import ACCOUNT_FILE

    state_dir = namespace.state_dir.expanduser()
    try:
        account = load_account(state_dir / ACCOUNT_FILE)
        track = load_track(state_dir / TRACK_FILE)
    except (PaperAccountError, TrackRecordError) as exc:
        sys.stdout.write(json.dumps({"status": "error", "code": exc.code}) + "\n")
        return 2
    if namespace.json:
        sys.stdout.write(json.dumps(performance(account, track), sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_markdown(account, track))
    return 0


__all__ = [
    "BENCHMARK",
    "REPORT_FILE",
    "TRACK_FILE",
    "PaperPoint",
    "TrackRecord",
    "TrackRecordError",
    "benchmark_return",
    "book_performance",
    "load_track",
    "main",
    "max_drawdown",
    "paper_performance",
    "performance",
    "render_markdown",
    "save_track",
    "win_rate",
    "write_report",
]
