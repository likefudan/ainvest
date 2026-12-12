"""Draft/approve/check workflow for the reviewed instrument reference."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from ainvest.execution.robinhood.identity_proof import load_instrument_reference
from ainvest.execution.robinhood.instrument_reference_tool import (
    ReferenceToolError,
    approve_draft,
    build_draft,
    check_table,
    parse_listing_directories,
    run,
)

NASDAQ = (
    "Symbol|Security Name|Market Category|Test Issue|Financial Status|"
    "Round Lot Size|ETF|NextShares\n"
    "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n"
    "QQQ|Invesco QQQ Trust|G|N|N|100|Y|N\n"
    "ZZZT|Test Issue|Q|Y|N|100|N|N\n"
    "DLQT|Deficient Co|Q|N|D|100|N|N\n"
    "DUPE|Dual Co|Q|N|N|100|N|N\n"
    "File Creation Time: 1210202619:00|||||||\n"
)
OTHER = (
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    "IBM|International Business Machines|N|IBM|N|100|N|IBM\n"
    "SPY|SPDR S&P 500 ETF|P|SPY|Y|100|N|SPY\n"
    "IEXX|IEX Listed Co|V|IEXX|N|100|N|IEXX\n"
    "DUPE|Dual Co|N|DUPE|N|100|N|DUPE\n"
    "File Creation Time: 1210202619:00|||||||\n"
)
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


@pytest.mark.unit
def test_directory_parsing_maps_mics_and_drops_unsafe_rows() -> None:
    facts = parse_listing_directories(NASDAQ, OTHER)
    assert facts["AAPL"].exchange_mic == "XNAS"
    assert facts["QQQ"].is_etf is True
    assert facts["IBM"].exchange_mic == "XNYS"
    assert facts["SPY"].exchange_mic == "ARCX"
    for dropped in ("ZZZT", "DLQT", "IEXX", "DUPE"):
        assert dropped not in facts


@pytest.mark.unit
def test_directory_with_wrong_header_or_shape_is_rejected() -> None:
    with pytest.raises(ReferenceToolError):
        parse_listing_directories("garbage\n", OTHER)
    with pytest.raises(ReferenceToolError):
        parse_listing_directories(NASDAQ + "BAD|ROW\n", OTHER)


def _approved(rows: list[dict[str, str]]):  # type: ignore[no-untyped-def]
    return approve_draft(
        {"draft": True, "instruments": rows}, reviewer="kel", reviewed_at=NOW, version="v1"
    )


@pytest.mark.unit
def test_draft_fills_facts_and_diffs_against_current() -> None:
    listings = parse_listing_directories(NASDAQ, OTHER)
    first = build_draft(
        ["AAPL", "SPY", "IEXX", "MSFT"],
        listings=listings,
        current=None,
        instrument_ids={"AAPL": "id-aapl", "SPY": "id-spy"},
        fractional=frozenset({"AAPL"}),
    )
    assert first.added == ["AAPL", "SPY"]
    assert first.unresolved == {
        "IEXX": "not_in_supported_listing_directory",
        "MSFT": "not_in_supported_listing_directory",
    }
    by_symbol = {row["symbol"]: row for row in first.rows}
    assert by_symbol["AAPL"]["quantity_increment"] == "0.000001"
    assert by_symbol["SPY"]["quantity_increment"] == "1"
    assert by_symbol["SPY"]["asset_type"] == "ETF"
    assert by_symbol["SPY"]["exchange_mic"] == "ARCX"
    assert all(row["price_increment"] == "0.01" for row in first.rows)

    table = _approved(first.rows)
    second = build_draft(
        ["AAPL", "IBM"],
        listings=listings,
        current=table,
        instrument_ids={},
        fractional=frozenset(),
    )
    assert second.changed == {"AAPL": ["quantity_increment"]}
    assert second.removed == ["SPY"]
    assert second.unresolved == {"IBM": "robinhood_instrument_id_missing"}


@pytest.mark.unit
def test_approve_requires_valid_rows() -> None:
    with pytest.raises(ReferenceToolError):
        approve_draft({"instruments": []}, reviewer="kel", reviewed_at=NOW, version="v1")
    with pytest.raises(ReferenceToolError):
        approve_draft({"instruments": ["x"]}, reviewer="kel", reviewed_at=NOW, version="v1")
    with pytest.raises(ReferenceToolError):
        approve_draft(
            {"instruments": [{"symbol": "AAPL"}]}, reviewer="kel", reviewed_at=NOW, version="v1"
        )


@pytest.mark.unit
def test_check_reports_missing_and_stale() -> None:
    listings = parse_listing_directories(NASDAQ, OTHER)
    rows = build_draft(
        ["AAPL"],
        listings=listings,
        current=None,
        instrument_ids={"AAPL": "id-aapl"},
        fractional=frozenset(),
    ).rows
    table = _approved(rows)
    assert check_table(table, symbols=["AAPL"], now=NOW, max_age=timedelta(days=90)) == {
        "missing": [],
        "stale": [],
    }
    later = NOW + timedelta(days=91)
    assert check_table(table, symbols=["AAPL", "SPY"], now=later, max_age=timedelta(days=90)) == {
        "missing": ["SPY"],
        "stale": ["AAPL"],
    }


@pytest.mark.unit
def test_cli_draft_approve_check_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "n.txt").write_text(NASDAQ, encoding="utf-8")
    (tmp_path / "o.txt").write_text(OTHER, encoding="utf-8")
    out = io.StringIO()
    draft_args = [
        "draft",
        "--symbols",
        "AAPL,SPY,IEXX",
        "--nasdaq-listed",
        str(tmp_path / "n.txt"),
        "--other-listed",
        str(tmp_path / "o.txt"),
        "--instrument-id",
        "AAPL=id-aapl",
        "--instrument-id",
        "SPY=id-spy",
        "--fractional",
        "AAPL",
        "--out",
        str(tmp_path / "draft.yaml"),
    ]
    assert run(draft_args, out=out, now=NOW) == 0
    report = json.loads(out.getvalue())
    assert report["added"] == ["AAPL", "SPY"]
    assert report["unresolved"] == {"IEXX": "not_in_supported_listing_directory"}
    assert yaml.safe_load((tmp_path / "draft.yaml").read_text())["draft"] is True

    # The draft itself never loads as a reviewed table.
    with pytest.raises(ValueError):
        load_instrument_reference(tmp_path / "draft.yaml")

    out = io.StringIO()
    approve_args = [
        "approve",
        "--draft",
        str(tmp_path / "draft.yaml"),
        "--reviewer",
        "kel",
        "--version",
        "2026-12-12",
        "--out",
        str(tmp_path / "table.yaml"),
    ]
    assert run(approve_args, out=out, now=NOW) == 0
    assert json.loads(out.getvalue()) == {"command": "approve", "rows": 2}
    table = load_instrument_reference(tmp_path / "table.yaml")
    assert {row.reviewed_by for row in table.instruments} == {"kel"}

    # Refuses to overwrite.
    out = io.StringIO()
    assert run(approve_args, out=out, now=NOW) == 2
    assert json.loads(out.getvalue())["error"] == "output_exists"

    out = io.StringIO()
    check_args = ["check", "--table", str(tmp_path / "table.yaml"), "--symbols", "AAPL,SPY"]
    assert run(check_args, out=out, now=NOW) == 0
    out = io.StringIO()
    assert run(check_args, out=out, now=NOW + timedelta(days=100)) == 3
    assert json.loads(out.getvalue())["stale"] == ["AAPL", "SPY"]


@pytest.mark.unit
def test_cli_rejects_bad_inputs(tmp_path: Path) -> None:
    out = io.StringIO()
    assert (
        run(
            [
                "approve",
                "--draft",
                str(tmp_path / "missing.yaml"),
                "--reviewer",
                "kel",
                "--version",
                "v",
                "--out",
                str(tmp_path / "t.yaml"),
            ],
            out=out,
        )
        == 2
    )
    not_draft = tmp_path / "plain.yaml"
    not_draft.write_text("instruments: []\n", encoding="utf-8")
    out = io.StringIO()
    assert (
        run(
            [
                "approve",
                "--draft",
                str(not_draft),
                "--reviewer",
                "kel",
                "--version",
                "v",
                "--out",
                str(tmp_path / "t.yaml"),
            ],
            out=out,
        )
        == 2
    )
    assert json.loads(out.getvalue())["error"] == "not_a_draft"
    (tmp_path / "n.txt").write_text(NASDAQ, encoding="utf-8")
    out = io.StringIO()
    assert (
        run(
            [
                "draft",
                "--symbols",
                "AAPL",
                "--nasdaq-listed",
                str(tmp_path / "n.txt"),
                "--other-listed",
                str(tmp_path / "absent.txt"),
                "--out",
                str(tmp_path / "d.yaml"),
            ],
            out=out,
        )
        == 2
    )
    out = io.StringIO()
    assert (
        run(
            [
                "draft",
                "--symbols",
                "AAPL",
                "--nasdaq-listed",
                str(tmp_path / "n.txt"),
                "--other-listed",
                str(tmp_path / "n.txt"),
                "--instrument-id",
                "bad",
                "--out",
                str(tmp_path / "d.yaml"),
            ],
            out=out,
        )
        == 2
    )
    out = io.StringIO()
    assert (
        run(
            [
                "check",
                "--table",
                str(tmp_path / "x.yaml"),
                "--symbols",
                "AAPL",
                "--max-age-days",
                "0",
            ],
            out=out,
        )
        == 2
    )
