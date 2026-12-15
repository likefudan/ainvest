"""Batch review of the daily-discovery universe (``ainvest-universe``).

The owner chose (2026-12-14) a fixed, reviewed universe that is approved in
one batch instead of symbol by symbol. The approval gates do not change: a
symbol can only be traded when it is a reviewed row of the instrument
reference **and** on the risk allowlist. This tool only makes keeping the
two in step cheap::

    ainvest-universe resolve --universe universe.yaml --sec-tickers company_tickers.json \
        --out ids.yaml                      # Robinhood `search` (read projection)
    ainvest-universe draft   --universe universe.yaml --ids ids.yaml \
        --nasdaq-listed nasdaqlisted.txt --other-listed otherlisted.txt \
        --current instrument-reference.yaml --out reference.draft.yaml
    ainvest-instrument-reference approve --draft reference.draft.yaml ...   # the review
    ainvest-universe apply   --table instrument-reference.new.yaml --ids ids.yaml \
        --daily-config daily-paper.yaml --risk-config risk-rules.yaml --out-dir new/

Names the daily run found on Robinhood lists outside the universe wait in a
pending queue (``orchestrator/pending_candidates.py``)::

    ainvest-universe pending --state-dir STATE           # what is waiting
    ainvest-universe accept  --state-dir STATE --universe universe.yaml \
        --symbol NVDA=TECH                               # then the steps above
    ainvest-universe reject  --state-dir STATE --symbol XYZ   # quiet for 30 days

``resolve`` is the only step that reads anything remote: exact-symbol
``search`` reads through the pinned read projection. CIKs come from the SEC
``company_tickers.json`` file the operator downloads. ``apply`` derives the
daily-paper ``universe`` and the risk ``allowlist`` from the **approved**
table only (ETFs and other non-equity rows are left out), and writes new
files next to nothing it overwrites; the operator moves them into place.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal, TextIO

import yaml
from pydantic import Field, ValidationError

from ainvest.config import ConfigError, load_yaml_mapping
from ainvest.execution.robinhood.errors import GatewayReadError
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    SectorLabel,
    load_instrument_reference,
)
from ainvest.execution.robinhood.instrument_reference_tool import (
    FRACTIONAL_SHARE,
    ReferenceToolError,
    build_draft,
    parse_listing_directories,
)
from ainvest.execution.robinhood.mappers import RobinhoodMappingError, map_instrument_search
from ainvest.orchestrator.daily_paper import MAX_UNIVERSE, DailyPaperConfig
from ainvest.orchestrator.pending_candidates import (
    PENDING_FILE,
    PendingQueueError,
    load_queue,
    remove,
    save_queue,
)
from ainvest.risk.config_file import load_risk_rule_config
from ainvest.schemas.common import AssetType, DomainModel, Symbol

_MAX_INPUT_BYTES: Final = 32 * 1024 * 1024


class UniverseEntry(DomainModel):
    symbol: Symbol
    sector: SectorLabel


class UniverseFile(DomainModel):
    schema_version: Literal["1.0"] = "1.0"
    universe: Annotated[tuple[UniverseEntry, ...], Field(min_length=1, max_length=MAX_UNIVERSE)]


class UniverseToolError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _read_text(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_INPUT_BYTES:
        raise UniverseToolError("input_file_invalid")
    return path.read_text(encoding="utf-8")


def load_universe(path: Path) -> UniverseFile:
    try:
        document = UniverseFile.model_validate(load_yaml_mapping(path))
    except (ConfigError, ValidationError):
        raise UniverseToolError("universe_invalid") from None
    symbols = [item.symbol for item in document.universe]
    if len(symbols) != len(set(symbols)):
        raise UniverseToolError("universe_duplicate_symbol")
    return document


def parse_sec_tickers(text: str) -> dict[str, str]:
    """``company_tickers.json`` → ticker to 10-digit-free CIK; ambiguous dropped."""

    try:
        raw = json.loads(text)
    except ValueError:
        raise UniverseToolError("sec_tickers_invalid") from None
    if not isinstance(raw, dict):
        raise UniverseToolError("sec_tickers_invalid")
    found: dict[str, set[str]] = {}
    for row in raw.values():
        if not isinstance(row, dict):
            raise UniverseToolError("sec_tickers_invalid")
        ticker, cik = row.get("ticker"), row.get("cik_str")
        if not isinstance(ticker, str) or not isinstance(cik, int) or cik <= 0:
            continue
        found.setdefault(ticker.upper(), set()).add(str(cik))
    return {ticker: next(iter(ciks)) for ticker, ciks in found.items() if len(ciks) == 1}


async def resolve_ids(
    client: Any, symbols: Sequence[str], *, clock: Callable[[], datetime]
) -> tuple[dict[str, str], dict[str, str]]:
    ids: dict[str, str] = {}
    unresolved: dict[str, str] = {}
    for symbol in symbols:
        result = await client.read_search({"query": symbol, "limit": 10})
        try:
            found = map_instrument_search(result, received_at=clock(), symbol=symbol)
        except RobinhoodMappingError as exc:
            unresolved[symbol] = f"search_{exc.code.value}"
            continue
        if found.instrument is None or found.instrument.instrument_id is None:
            unresolved[symbol] = "search_no_exact_match"
            continue
        ids[symbol] = found.instrument.instrument_id
    return ids, unresolved


def _write_new(path: Path, text: str) -> None:
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        raise UniverseToolError("output_exists") from None
    path.chmod(0o600)


def _dump(document: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(document), sort_keys=False, allow_unicode=False)


def _load_ids(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    try:
        raw = load_yaml_mapping(path)
    except ConfigError:
        raise UniverseToolError("ids_invalid") from None
    ids, ciks = raw.get("instrument_ids") or {}, raw.get("ciks") or {}
    if not isinstance(ids, dict) or not isinstance(ciks, dict):
        raise UniverseToolError("ids_invalid")
    return {str(k): str(v) for k, v in ids.items()}, {str(k): str(v) for k, v in ciks.items()}


def apply_table(
    table: InstrumentReferenceTable,
    *,
    ciks: Mapping[str, str],
    daily: Mapping[str, Any],
    risk: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """New daily-paper and risk documents whose universe/allowlist = the table."""

    equities = [row for row in table.instruments if row.asset_type is AssetType.EQUITY]
    skipped = sorted(row.symbol for row in table.instruments if row not in equities)
    universe = [
        {"symbol": row.symbol, **({"cik": ciks[row.symbol]} if row.symbol in ciks else {})}
        for row in equities
    ]
    new_daily = {**daily, "universe": universe}
    allowlist = [
        {
            "instrument_id": row.robinhood_instrument_id,
            "symbol": row.symbol,
            "exchange": row.exchange_mic,
            "currency": row.currency,
            "asset_type": row.asset_type.value,
        }
        for row in equities
    ]
    eligibility = dict(risk.get("eligibility") or {})
    eligibility["allowlist"] = allowlist
    new_risk = {**risk, "eligibility": eligibility}
    return new_daily, new_risk, skipped


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ainvest-universe")
    sub = parser.add_subparsers(dest="command", required=True)
    resolve = sub.add_parser("resolve")
    resolve.add_argument("--universe", type=Path, required=True)
    resolve.add_argument("--sec-tickers", type=Path)
    resolve.add_argument("--out", type=Path, required=True)
    draft = sub.add_parser("draft")
    draft.add_argument("--universe", type=Path, required=True)
    draft.add_argument("--ids", type=Path, required=True)
    draft.add_argument("--nasdaq-listed", type=Path, required=True)
    draft.add_argument("--other-listed", type=Path, required=True)
    draft.add_argument("--current", type=Path)
    draft.add_argument("--whole-shares", action="store_true")
    draft.add_argument("--out", type=Path, required=True)
    apply = sub.add_parser("apply")
    apply.add_argument("--table", type=Path, required=True)
    apply.add_argument("--ids", type=Path, required=True)
    apply.add_argument("--daily-config", type=Path, required=True)
    apply.add_argument("--risk-config", type=Path, required=True)
    apply.add_argument("--out-dir", type=Path, required=True)
    pending = sub.add_parser("pending")
    pending.add_argument("--state-dir", type=Path, required=True)
    accept = sub.add_parser("accept")
    accept.add_argument("--state-dir", type=Path, required=True)
    accept.add_argument("--universe", type=Path, required=True)
    accept.add_argument("--symbol", action="append", required=True, help="SYMBOL=SECTOR")
    reject = sub.add_parser("reject")
    reject.add_argument("--state-dir", type=Path, required=True)
    reject.add_argument("--symbol", action="append", required=True)
    return parser


GatewayFactory = Callable[[], AbstractAsyncContextManager[Any]]


def run(
    argv: Sequence[str],
    *,
    out: TextIO,
    gateway_factory: GatewayFactory | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = _parser().parse_args(list(argv))
    try:
        if args.command == "resolve":
            report = _resolve(args, gateway_factory, clock)
        elif args.command == "draft":
            report = _draft(args)
        elif args.command == "apply":
            report = _apply(args)
        else:
            report = _queue_command(args, clock().date())
    except (UniverseToolError, ReferenceToolError) as exc:
        out.write(json.dumps({"command": args.command, "error": exc.code}) + "\n")
        return 2
    except ConfigError as exc:
        out.write(json.dumps({"command": args.command, "error": exc.code.lower()}) + "\n")
        return 2
    except GatewayReadError as exc:
        out.write(
            json.dumps({"command": args.command, "error": f"gateway_{exc.code.value}"}) + "\n"
        )
        return 2
    except PendingQueueError as exc:
        out.write(json.dumps({"command": args.command, "error": exc.code}) + "\n")
        return 2
    except OSError:
        out.write(json.dumps({"command": args.command, "error": "io_error"}) + "\n")
        return 2
    out.write(json.dumps(report, sort_keys=True) + "\n")
    return 0


def _resolve(
    args: argparse.Namespace, gateway_factory: GatewayFactory | None, clock: Callable[[], datetime]
) -> dict[str, Any]:
    universe = load_universe(args.universe)
    symbols = [item.symbol for item in universe.universe]
    tickers = parse_sec_tickers(_read_text(args.sec_tickers)) if args.sec_tickers else {}
    if gateway_factory is None:  # pragma: no cover - real gateway only on the operator Mac
        from ainvest.execution.robinhood.composition import open_read_gateway

        gateway_factory = open_read_gateway

    async def go() -> tuple[dict[str, str], dict[str, str]]:
        async with gateway_factory() as gateway:
            return await resolve_ids(gateway.client, symbols, clock=clock)

    ids, unresolved = asyncio.run(go())
    ciks = {symbol: tickers[symbol] for symbol in symbols if symbol in tickers}
    _write_new(
        args.out,
        _dump(
            {
                "resolved_at": clock().isoformat(),
                "instrument_ids": ids,
                "ciks": ciks,
                "unresolved": unresolved,
            }
        ),
    )
    return {
        "command": "resolve",
        "resolved": len(ids),
        "unresolved": unresolved,
        "without_cik": [s for s in symbols if s not in ciks],
    }


def _draft(args: argparse.Namespace) -> dict[str, Any]:
    universe = load_universe(args.universe)
    ids, _ = _load_ids(args.ids)
    symbols = [item.symbol for item in universe.universe]
    listings = parse_listing_directories(
        _read_text(args.nasdaq_listed), _read_text(args.other_listed)
    )
    current = load_instrument_reference(args.current) if args.current else None
    result = build_draft(
        symbols,
        listings=listings,
        current=current,
        instrument_ids=ids,
        fractional=frozenset() if args.whole_shares else frozenset(symbols),
        sectors={item.symbol: item.sector for item in universe.universe},
    )
    etfs = sorted(row["symbol"] for row in result.rows if row["asset_type"] != "EQUITY")
    rows = [row for row in result.rows if row["asset_type"] == "EQUITY"]
    if rows:
        _write_new(args.out, _dump({"draft": True, "instruments": rows}))
    return {
        "command": "draft",
        "written": len(rows),
        "added": [s for s in result.added if s not in etfs],
        "changed": result.changed,
        "removed": result.removed,
        "unresolved": {**result.unresolved, **dict.fromkeys(etfs, "etf_not_allowed")},
        "quantity_increment": "1" if args.whole_shares else str(FRACTIONAL_SHARE),
    }


def _apply(args: argparse.Namespace) -> dict[str, Any]:
    table = load_instrument_reference(args.table)
    _, ciks = _load_ids(args.ids)
    daily_raw = load_yaml_mapping(args.daily_config)
    risk_raw = load_yaml_mapping(args.risk_config)
    new_daily, new_risk, skipped = apply_table(table, ciks=ciks, daily=daily_raw, risk=risk_raw)
    # Watchlist symbols must stay tradeable; they are not dropped silently.
    try:
        DailyPaperConfig.model_validate(new_daily)
    except ValidationError:
        raise UniverseToolError("daily_config_invalid") from None
    watch = {str(item.get("symbol")) for item in new_daily.get("watchlist") or []}
    missing = sorted(watch - {row["symbol"] for row in new_risk["eligibility"]["allowlist"]})
    if missing:
        raise UniverseToolError("watchlist_not_in_table")
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    daily_path, risk_path = out_dir / "daily-paper.yaml", out_dir / "risk-rules.yaml"
    _write_new(daily_path, _dump(new_daily))
    _write_new(risk_path, _dump(new_risk))
    try:
        load_risk_rule_config(risk_path)
    except ConfigError:
        risk_path.unlink()
        daily_path.unlink()
        raise
    return {
        "command": "apply",
        "universe": len(new_daily["universe"]),
        "allowlist": len(new_risk["eligibility"]["allowlist"]),
        "skipped_non_equity": skipped,
        "daily_config": str(daily_path),
        "risk_config": str(risk_path),
    }


def _queue_command(args: argparse.Namespace, today: date) -> dict[str, Any]:
    path = args.state_dir.expanduser() / PENDING_FILE
    queue = load_queue(path)
    if args.command == "pending":
        return {
            "command": "pending",
            "entries": [entry.model_dump(mode="json") for entry in queue.entries],
            "rejected": sorted(queue.rejected),
        }
    if args.command == "reject":
        symbols = [item.strip().upper() for item in args.symbol]
        save_queue(path, remove(queue, symbols, rejected_on=today))
        return {"command": "reject", "rejected": symbols}
    pairs: dict[str, str] = {}
    for item in args.symbol:
        symbol, sep, sector = item.partition("=")
        if not sep:
            raise UniverseToolError("sector_required")
        pairs[symbol.strip().upper()] = sector.strip().upper()
    current = load_universe(args.universe)
    if set(pairs) & {entry.symbol for entry in current.universe}:
        raise UniverseToolError("already_in_universe")
    remaining = remove(queue, pairs, rejected_on=None)
    # Append, keeping the operator's comments; the file must still validate.
    original = _read_text(args.universe)
    lines = "".join(f"  - {{symbol: {s}, sector: {sector}}}\n" for s, sector in pairs.items())
    text = original if original.endswith("\n") else original + "\n"
    args.universe.write_text(text + lines, encoding="utf-8")
    try:
        load_universe(args.universe)
    except UniverseToolError:
        args.universe.write_text(original, encoding="utf-8")
        raise
    save_queue(path, remaining)
    return {
        "command": "accept",
        "added": sorted(pairs),
        "next": "run resolve, draft, ainvest-instrument-reference approve, apply",
    }


def main() -> None:  # pragma: no cover - thin process wrapper
    sys.exit(run(sys.argv[1:], out=sys.stdout))


__all__ = [
    "UniverseFile",
    "apply_table",
    "load_universe",
    "parse_sec_tickers",
    "resolve_ids",
    "run",
]
