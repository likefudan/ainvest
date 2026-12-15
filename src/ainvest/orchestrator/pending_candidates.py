"""Pending-approval queue for names found outside the reviewed universe.

Owner decision 2026-12-14: Robinhood lists (curated lists such as "Daily
Movers" and the owner's own watchlists) may *suggest* symbols, but a symbol
outside the reviewed universe is never researched or traded on that basis.
It is screened like any other symbol and, when it shows an SMA setup the
strategy could act on soon (a fresh cross up or a near cross), it is queued
here. The owner then accepts it into the universe (``ainvest-universe
accept``) and runs the usual batch review, so it becomes tradeable from the
next run at the earliest; or rejects it, which keeps it out of the queue for
:data:`REJECT_DAYS`.

The queue is a small JSON file in the daily-paper state directory, written
0600. It holds screen metrics only: no provider text, no prices from a model.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Final

from pydantic import Field, ValidationError

from ainvest.execution.robinhood.read_models import ListName
from ainvest.orchestrator.discovery import ScreenRow, Setup
from ainvest.orchestrator.paper_account import write_private
from ainvest.schemas.common import DomainModel, Symbol

PENDING_FILE: Final = "pending-candidates.json"
#: Entries not seen again for this long are dropped.
STALE_DAYS: Final = 14
#: A rejected symbol is not queued again for this long.
REJECT_DAYS: Final = 30
MAX_PENDING: Final = 50
QUEUED_SETUPS: Final = frozenset({Setup.CROSS_UP, Setup.NEAR_CROSS_UP})


class PendingEntry(DomainModel):
    symbol: Symbol
    first_seen: date
    last_seen: date
    times_seen: Annotated[int, Field(ge=1)]
    lists: tuple[ListName, ...]
    setup: str
    gap_pct: str | None = None
    momentum_pct: str | None = None
    avg_dollar_volume_musd: str | None = None


class PendingQueue(DomainModel):
    schema_version: str = "1.0"
    entries: tuple[PendingEntry, ...] = ()
    #: Symbol -> date the owner rejected it.
    rejected: dict[Symbol, date] = Field(default_factory=dict)

    def symbols(self) -> list[str]:
        return [entry.symbol for entry in self.entries]


class PendingQueueError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def load_queue(path: Path) -> PendingQueue:
    if not path.exists():
        return PendingQueue()
    if path.is_symlink() or not path.is_file():
        raise PendingQueueError("pending_file_invalid")
    try:
        return PendingQueue.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, ValidationError):
        raise PendingQueueError("pending_file_invalid") from None


def save_queue(path: Path, queue: PendingQueue) -> None:
    write_private(path, queue.model_dump_json(indent=2) + "\n")


def update_queue(
    queue: PendingQueue,
    *,
    today: date,
    rows: Mapping[str, ScreenRow],
    sources: Mapping[str, Sequence[str]],
    outside: Iterable[str],
    universe: Iterable[str],
) -> tuple[PendingQueue, list[str]]:
    """Queue today's qualifying outside names; return the queue and new symbols."""

    pool = set(universe)
    rejected = {
        symbol: day
        for symbol, day in queue.rejected.items()
        if today - day <= timedelta(days=REJECT_DAYS)
    }
    entries = {
        e.symbol: e
        for e in queue.entries
        if e.symbol not in pool and today - e.last_seen <= timedelta(days=STALE_DAYS)
    }
    added: list[str] = []
    for symbol in outside:
        row = rows.get(symbol)
        if (
            symbol in pool
            or symbol in rejected
            or row is None
            or row.excluded is not None
            or row.setup not in QUEUED_SETUPS
        ):
            continue
        metrics = row.to_json()
        old = entries.get(symbol)
        if old is not None and old.last_seen == today:
            continue
        entries[symbol] = PendingEntry(
            symbol=symbol,
            first_seen=old.first_seen if old else today,
            last_seen=today,
            times_seen=(old.times_seen + 1) if old else 1,
            lists=tuple(sorted(set(sources.get(symbol, ())) | set(old.lists if old else ()))),
            setup=metrics["setup"],
            gap_pct=metrics.get("gap_pct"),
            momentum_pct=metrics.get("momentum_pct"),
            avg_dollar_volume_musd=metrics.get("avg_dollar_volume_musd"),
        )
        if old is None:
            added.append(symbol)
    kept = sorted(entries.values(), key=lambda e: (e.last_seen, e.times_seen), reverse=True)
    return PendingQueue(entries=tuple(kept[:MAX_PENDING]), rejected=rejected), added


def remove(
    queue: PendingQueue, symbols: Iterable[str], *, rejected_on: date | None
) -> PendingQueue:
    drop = set(symbols)
    missing = drop - set(queue.symbols())
    if missing:
        raise PendingQueueError("symbol_not_pending")
    rejected = dict(queue.rejected)
    if rejected_on is not None:
        rejected.update(dict.fromkeys(drop, rejected_on))
    return PendingQueue(
        entries=tuple(e for e in queue.entries if e.symbol not in drop), rejected=rejected
    )


__all__ = [
    "PENDING_FILE",
    "PendingEntry",
    "PendingQueue",
    "PendingQueueError",
    "load_queue",
    "remove",
    "save_queue",
    "update_queue",
]
