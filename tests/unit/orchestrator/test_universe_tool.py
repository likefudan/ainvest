"""Batch universe review: resolve -> draft -> approve -> apply."""

from __future__ import annotations

import io
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from ainvest.execution.robinhood import instrument_reference_tool as reference_tool
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.orchestrator.daily_paper import load_daily_config
from ainvest.orchestrator.universe_tool import parse_sec_tickers, run
from ainvest.risk.config_file import load_risk_rule_config

NOW = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)
NASDAQ = (
    "Symbol|Security Name|Market Category|Test Issue|Financial Status|"
    "Round Lot Size|ETF|NextShares\n"
    "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n"
    "QQQ|Invesco QQQ Trust|G|N|N|100|Y|N\n"
)
OTHER = (
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    "IBM|International Business Machines|N|IBM|N|100|N|IBM\n"
)
IDS = {"AAPL": "id-aapl-0001", "IBM": "id-ibm-0002", "QQQ": "id-qqq-0003"}


class _Search:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def read_search(self, arguments: dict[str, Any]) -> GatewayReadResult:
        symbol = arguments["query"]
        self.queries.append(symbol)
        results = (
            [{"instrument_id": IDS[symbol], "symbol": symbol, "name": symbol}]
            if symbol in IDS
            else []
        )
        return GatewayReadResult(
            capability="search",
            manifest_version=PINNED_MANIFEST_VERSION,
            manifest_digest=EXPECTED_MANIFEST_DIGEST,
            schema_digest=f"sha256:{'b' * 64}",
            result_digest=f"sha256:{'c' * 64}",
            observed_at="2026-12-14T15:59:59Z",
            payload={"data": {"results": results, "currency_pairs": [], "market_indexes": []}},
            warnings=(),
        )


def _call(argv: list[str], **kwargs: Any) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    code = run(argv, out=out, clock=lambda: NOW, **kwargs)
    return code, json.loads(out.getvalue())


@pytest.mark.unit
def test_sec_tickers_drop_ambiguous_rows() -> None:
    text = json.dumps(
        {
            "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"},
            "1": {"cik_str": 1, "ticker": "DUP", "title": "a"},
            "2": {"cik_str": 2, "ticker": "DUP", "title": "b"},
        }
    )
    assert parse_sec_tickers(text) == {"AAPL": "320193"}


@pytest.mark.unit
def test_batch_review_keeps_reference_and_allowlist_in_step(tmp_path: Path) -> None:
    (tmp_path / "universe.yaml").write_text(
        "universe:\n"
        "  - {symbol: AAPL, sector: TECH}\n"
        "  - {symbol: IBM, sector: TECH}\n"
        "  - {symbol: QQQ, sector: FUND}\n"
        "  - {symbol: NOPE, sector: TECH}\n"
    )
    (tmp_path / "tickers.json").write_text(
        json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}})
    )
    (tmp_path / "nasdaq.txt").write_text(NASDAQ)
    (tmp_path / "other.txt").write_text(OTHER)
    client = _Search()

    @asynccontextmanager
    async def gateway() -> Any:
        yield SimpleNamespace(client=client)

    code, report = _call(
        [
            "resolve",
            "--universe",
            str(tmp_path / "universe.yaml"),
            "--sec-tickers",
            str(tmp_path / "tickers.json"),
            "--out",
            str(tmp_path / "ids.yaml"),
        ],
        gateway_factory=gateway,
    )
    assert code == 0, report
    assert report["resolved"] == 3 and report["unresolved"] == {"NOPE": "search_no_exact_match"}
    assert client.queries == ["AAPL", "IBM", "QQQ", "NOPE"]

    code, report = _call(
        [
            "draft",
            "--universe",
            str(tmp_path / "universe.yaml"),
            "--ids",
            str(tmp_path / "ids.yaml"),
            "--nasdaq-listed",
            str(tmp_path / "nasdaq.txt"),
            "--other-listed",
            str(tmp_path / "other.txt"),
            "--out",
            str(tmp_path / "draft.yaml"),
        ]
    )
    assert code == 0, report
    assert report["written"] == 2
    assert report["unresolved"]["QQQ"] == "etf_not_allowed"

    out = io.StringIO()
    assert (
        reference_tool.run(
            [
                "approve",
                "--draft",
                str(tmp_path / "draft.yaml"),
                "--reviewer",
                "Ke-Li",
                "--version",
                "2026-12-14.2",
                "--out",
                str(tmp_path / "table.yaml"),
            ],
            out=out,
            now=NOW,
        )
        == 0
    ), out.getvalue()

    risk_example = Path(__file__).resolve().parents[3] / "config" / "risk-rules.example.yaml"
    (tmp_path / "daily.yaml").write_text(
        "approval: paper_auto\nwatchlist:\n  - symbol: AAPL\n    cik: '320193'\n"
    )
    code, report = _call(
        [
            "apply",
            "--table",
            str(tmp_path / "table.yaml"),
            "--ids",
            str(tmp_path / "ids.yaml"),
            "--daily-config",
            str(tmp_path / "daily.yaml"),
            "--risk-config",
            str(risk_example),
            "--out-dir",
            str(tmp_path / "new"),
        ]
    )
    assert code == 0, report
    daily = load_daily_config(tmp_path / "new" / "daily-paper.yaml")
    assert [(i.symbol, i.cik) for i in daily.universe] == [("AAPL", "320193"), ("IBM", None)]
    risk = load_risk_rule_config(tmp_path / "new" / "risk-rules.yaml")
    assert {(e.symbol, e.instrument_id) for e in risk.eligibility.allowlist} == {
        ("AAPL", "id-aapl-0001"),
        ("IBM", "id-ibm-0002"),
    }
    assert (tmp_path / "new" / "risk-rules.yaml").stat().st_mode & 0o077 == 0
    # Never overwrites.
    code, report = _call(
        [
            "apply",
            "--table",
            str(tmp_path / "table.yaml"),
            "--ids",
            str(tmp_path / "ids.yaml"),
            "--daily-config",
            str(tmp_path / "daily.yaml"),
            "--risk-config",
            str(risk_example),
            "--out-dir",
            str(tmp_path / "new"),
        ]
    )
    assert code == 2 and report["error"] == "output_exists"
    assert yaml.safe_load((tmp_path / "ids.yaml").read_text())["ciks"] == {"AAPL": "320193"}


@pytest.mark.unit
def test_example_universe_is_valid() -> None:
    from ainvest.orchestrator.universe_tool import load_universe

    path = Path(__file__).resolve().parents[3] / "config" / "universe.example.yaml"
    universe = load_universe(path)
    assert 40 <= len(universe.universe) <= 75
    assert "AAPL" in {item.symbol for item in universe.universe}


@pytest.mark.unit
def test_pending_accept_and_reject(tmp_path: Path) -> None:
    from datetime import date

    from ainvest.orchestrator.pending_candidates import (
        PENDING_FILE,
        PendingEntry,
        PendingQueue,
        load_queue,
        save_queue,
    )

    def entry(symbol: str) -> PendingEntry:
        return PendingEntry(
            symbol=symbol,
            first_seen=date(2026, 12, 14),
            last_seen=date(2026, 12, 14),
            times_seen=1,
            lists=("Daily Movers",),
            setup="cross_up",
        )

    state = tmp_path / "state"
    save_queue(state / PENDING_FILE, PendingQueue(entries=(entry("NVDA"), entry("XYZ"))))
    universe = tmp_path / "universe.yaml"
    universe.write_text("# mine\nuniverse:\n  - {symbol: AAPL, sector: TECH}\n")

    code, report = _call(["pending", "--state-dir", str(state)])
    assert code == 0 and [e["symbol"] for e in report["entries"]] == ["NVDA", "XYZ"]

    code, report = _call(
        ["accept", "--state-dir", str(state), "--universe", str(universe), "--symbol", "NVDA"]
    )
    assert code == 2 and report["error"] == "sector_required"
    code, report = _call(
        ["accept", "--state-dir", str(state), "--universe", str(universe), "--symbol", "nvda=tech"]
    )
    assert code == 0, report
    assert universe.read_text().startswith("# mine\n")
    assert "  - {symbol: NVDA, sector: TECH}" in universe.read_text()

    code, report = _call(["reject", "--state-dir", str(state), "--symbol", "XYZ"])
    assert code == 0
    queue = load_queue(state / PENDING_FILE)
    assert queue.entries == () and queue.rejected == {"XYZ": NOW.date()}
    code, report = _call(["reject", "--state-dir", str(state), "--symbol", "XYZ"])
    assert code == 2 and report["error"] == "symbol_not_pending"
