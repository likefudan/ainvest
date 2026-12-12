"""Low-effort maintenance for the operator-reviewed instrument reference.

Workflow (see ``docs/robinhood-promotion-evidence.md``)::

    ainvest-instrument-reference draft   --symbols AAPL,SPY ... --out draft.yaml
    ainvest-instrument-reference approve --draft draft.yaml --reviewer kel --out table.yaml
    ainvest-instrument-reference check   --table table.yaml --max-age-days 90

``draft`` fills the listing MIC from the public Nasdaq Trader symbol directory
files (``nasdaqlisted.txt`` / ``otherlisted.txt``, downloaded by the operator),
uses the SEC Rule 612 penny tick, whole-share quantity increments unless the
operator lists a symbol as fractional, and carries Robinhood instrument IDs
forward from the current table or from explicit ``SYMBOL=ID`` arguments. It
prints a diff against the current table. Rows it cannot complete are reported
as unresolved and are left out; nothing is guessed. ``approve`` stamps review
time and reviewer on a draft, and ``check`` lists missing/stale rows.

The tool reads only local files: it opens no network connection and no broker
gateway. Draft files never pass verification because they carry no review.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, TextIO

import yaml
from pydantic import ValidationError

from ainvest.config import ConfigError, load_yaml_mapping
from ainvest.execution.robinhood.identity_proof import (
    MAX_REFERENCE_BYTES,
    InstrumentReferenceTable,
    load_instrument_reference,
)
from ainvest.schemas.common import ensure_utc

PENNY_TICK: Final = Decimal("0.01")
WHOLE_SHARE: Final = Decimal("1")
FRACTIONAL_SHARE: Final = Decimal("0.000001")
#: Nasdaq Trader ``otherlisted.txt`` exchange codes → MIC (IEX intentionally absent).
OTHER_LISTED_EXCHANGES: Final[Mapping[str, str]] = {
    "N": "XNYS",
    "A": "XASE",
    "P": "ARCX",
    "Z": "BATS",
}
_MAX_DIRECTORY_BYTES: Final = 32 * 1024 * 1024


class ReferenceToolError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ListingFact:
    symbol: str
    exchange_mic: str
    is_etf: bool


def _rows(text: str, header_first: str) -> list[dict[str, str]]:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith(header_first):
        raise ReferenceToolError("directory_header_invalid")
    header = lines[0].split("|")
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        cells = line.split("|")
        if len(cells) != len(header):
            raise ReferenceToolError("directory_row_invalid")
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def parse_listing_directories(nasdaq_listed: str, other_listed: str) -> dict[str, ListingFact]:
    """Parse Nasdaq Trader directory files; ambiguous symbols are dropped."""

    facts: dict[str, ListingFact] = {}
    ambiguous: set[str] = set()

    def add(fact: ListingFact) -> None:
        if fact.symbol in facts and facts[fact.symbol] != fact:
            ambiguous.add(fact.symbol)
        facts[fact.symbol] = fact

    for row in _rows(nasdaq_listed, "Symbol|"):
        if row.get("Test Issue") == "Y" or row.get("Financial Status", "N") not in {"N", ""}:
            continue
        add(ListingFact(row["Symbol"], "XNAS", row.get("ETF") == "Y"))
    for row in _rows(other_listed, "ACT Symbol|"):
        if row.get("Test Issue") == "Y":
            continue
        mic = OTHER_LISTED_EXCHANGES.get(row.get("Exchange", ""))
        if mic is None:
            continue
        add(ListingFact(row["ACT Symbol"], mic, row.get("ETF") == "Y"))
    for symbol in ambiguous:
        facts.pop(symbol, None)
    return facts


@dataclass
class DraftResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    unresolved: dict[str, str] = field(default_factory=dict)
    added: list[str] = field(default_factory=list)
    changed: dict[str, list[str]] = field(default_factory=dict)
    removed: list[str] = field(default_factory=list)


_COMPARED: Final = (
    "sector",
    "robinhood_instrument_id",
    "exchange_mic",
    "asset_type",
    "price_increment",
    "quantity_increment",
)


def build_draft(
    symbols: Sequence[str],
    *,
    listings: Mapping[str, ListingFact],
    current: InstrumentReferenceTable | None,
    instrument_ids: Mapping[str, str],
    fractional: frozenset[str],
    sectors: Mapping[str, str] | None = None,
) -> DraftResult:
    """Draft rows for ``symbols`` and diff them against ``current``."""

    result = DraftResult()
    existing = {row.symbol: row for row in current.instruments} if current else {}
    for symbol in dict.fromkeys(symbols):
        listing = listings.get(symbol)
        if listing is None:
            result.unresolved[symbol] = "not_in_supported_listing_directory"
            continue
        instrument_id = instrument_ids.get(symbol) or (
            existing[symbol].robinhood_instrument_id if symbol in existing else None
        )
        if instrument_id is None:
            result.unresolved[symbol] = "robinhood_instrument_id_missing"
            continue
        row = {
            "symbol": symbol,
            "robinhood_instrument_id": instrument_id,
            "exchange_mic": listing.exchange_mic,
            "currency": "USD",
            "asset_type": "ETF" if listing.is_etf else "EQUITY",
            "country": "US",
            "price_increment": str(PENNY_TICK),
            "quantity_increment": str(FRACTIONAL_SHARE if symbol in fractional else WHOLE_SHARE),
        }
        sector = (sectors or {}).get(symbol) or (
            existing[symbol].sector if symbol in existing else None
        )
        if sector is not None:
            row["sector"] = sector
        result.rows.append(row)
        old = existing.get(symbol)
        if old is None:
            result.added.append(symbol)
            continue
        old_values = old.model_dump(mode="json")
        diffs = [key for key in _COMPARED if str(old_values.get(key)) != str(row.get(key))]
        if diffs:
            result.changed[symbol] = diffs
    wanted = set(symbols)
    result.removed = sorted(symbol for symbol in existing if symbol not in wanted)
    return result


def approve_draft(
    draft: Mapping[str, Any], *, reviewer: str, reviewed_at: datetime, version: str
) -> InstrumentReferenceTable:
    rows = draft.get("instruments")
    if not isinstance(rows, list) or not rows:
        raise ReferenceToolError("draft_empty")
    stamped = [
        {**row, "reviewed_at": ensure_utc(reviewed_at).isoformat(), "reviewed_by": reviewer}
        for row in rows
        if isinstance(row, dict)
    ]
    if len(stamped) != len(rows):
        raise ReferenceToolError("draft_row_invalid")
    try:
        return InstrumentReferenceTable.model_validate(
            {"reference_version": version, "instruments": stamped}
        )
    except ValidationError as exc:
        raise ReferenceToolError("draft_invalid") from exc


def check_table(
    table: InstrumentReferenceTable,
    *,
    symbols: Sequence[str],
    now: datetime,
    max_age: timedelta,
) -> dict[str, list[str]]:
    current = ensure_utc(now)
    missing = [symbol for symbol in symbols if table.row_for(symbol) is None]
    stale = sorted(
        row.symbol
        for row in table.instruments
        if row.reviewed_at > current or current - row.reviewed_at > max_age
    )
    return {"missing": missing, "stale": stale}


def _read_bounded(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_DIRECTORY_BYTES:
        raise ReferenceToolError("input_file_invalid")
    return path.read_text(encoding="utf-8")


def _write_new(path: Path, document: Mapping[str, Any]) -> None:
    text = yaml.safe_dump(dict(document), sort_keys=False, allow_unicode=False)
    if len(text.encode()) > MAX_REFERENCE_BYTES:
        raise ReferenceToolError("output_too_large")
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError as exc:
        raise ReferenceToolError("output_exists") from exc


def _symbols(raw: str) -> list[str]:
    symbols = [item.strip().upper() for item in raw.split(",") if item.strip()]
    if not symbols:
        raise ReferenceToolError("symbols_empty")
    return symbols


def _pairs(raw: Sequence[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for item in raw:
        symbol, sep, value = item.partition("=")
        if not sep or not symbol.strip() or not value.strip():
            raise ReferenceToolError("instrument_id_argument_invalid")
        pairs[symbol.strip().upper()] = value.strip()
    return pairs


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ainvest-instrument-reference")
    sub = parser.add_subparsers(dest="command", required=True)
    draft = sub.add_parser("draft")
    draft.add_argument("--symbols", required=True)
    draft.add_argument("--nasdaq-listed", type=Path, required=True)
    draft.add_argument("--other-listed", type=Path, required=True)
    draft.add_argument("--current", type=Path)
    draft.add_argument("--instrument-id", action="append", default=[])
    draft.add_argument("--fractional", default="")
    draft.add_argument("--sector", action="append", default=[])
    draft.add_argument("--out", type=Path, required=True)
    approve = sub.add_parser("approve")
    approve.add_argument("--draft", type=Path, required=True)
    approve.add_argument("--reviewer", required=True)
    approve.add_argument("--version", required=True)
    approve.add_argument("--out", type=Path, required=True)
    check = sub.add_parser("check")
    check.add_argument("--table", type=Path, required=True)
    check.add_argument("--symbols", required=True)
    check.add_argument("--max-age-days", type=int, default=90)
    return parser


def run(argv: Sequence[str], *, out: TextIO, now: datetime | None = None) -> int:
    args = _parser().parse_args(argv)
    moment = now or datetime.now(UTC)
    try:
        if args.command == "draft":
            listings = parse_listing_directories(
                _read_bounded(args.nasdaq_listed), _read_bounded(args.other_listed)
            )
            current = load_instrument_reference(args.current) if args.current else None
            result = build_draft(
                _symbols(args.symbols),
                listings=listings,
                current=current,
                instrument_ids=_pairs(args.instrument_id),
                fractional=frozenset(_symbols(args.fractional)) if args.fractional else frozenset(),
                sectors={k: v.upper() for k, v in _pairs(args.sector).items()},
            )
            if result.rows:
                _write_new(args.out, {"draft": True, "instruments": result.rows})
            report = {
                "command": "draft",
                "written": bool(result.rows),
                "added": result.added,
                "changed": result.changed,
                "removed": result.removed,
                "unresolved": result.unresolved,
            }
        elif args.command == "approve":
            draft = load_yaml_mapping(args.draft)
            if draft.get("draft") is not True:
                raise ReferenceToolError("not_a_draft")
            table = approve_draft(
                draft, reviewer=args.reviewer, reviewed_at=moment, version=args.version
            )
            _write_new(args.out, table.model_dump(mode="json"))
            report = {"command": "approve", "rows": len(table.instruments)}
        else:
            if args.max_age_days <= 0:
                raise ReferenceToolError("max_age_invalid")
            findings = check_table(
                load_instrument_reference(args.table),
                symbols=_symbols(args.symbols),
                now=moment,
                max_age=timedelta(days=args.max_age_days),
            )
            report = {"command": "check", **findings}
            out.write(json.dumps(report, sort_keys=True) + "\n")
            return 0 if not findings["missing"] and not findings["stale"] else 3
    except (ReferenceToolError, ConfigError, OSError) as exc:
        code = getattr(exc, "code", "io_error")
        out.write(json.dumps({"command": args.command, "error": code}) + "\n")
        return 2
    out.write(json.dumps(report, sort_keys=True) + "\n")
    return 0


def main() -> None:  # pragma: no cover - thin process wrapper
    sys.exit(run(sys.argv[1:], out=sys.stdout))


__all__ = [
    "ListingFact",
    "ReferenceToolError",
    "approve_draft",
    "build_draft",
    "check_table",
    "parse_listing_directories",
    "run",
]
