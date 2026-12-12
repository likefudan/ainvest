"""Compose a captured SEC EDGAR adapter into the research ``filings`` reader.

The reader performs no network I/O: capture happens earlier and explicitly via
``ainvest.data.providers.sec.capture_company``. It only selects metadata known
by the run's cutoff, newest first, bounded to the ``FilingPage`` limit.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from ainvest.agents.tools.models import FilingPage, ToolScope
from ainvest.data.providers.sec import SecEdgarAdapter

MAX_FILINGS: Final = 100


def sec_filings_reader(
    adapter: SecEdgarAdapter, *, max_items: int = MAX_FILINGS
) -> Callable[[ToolScope], FilingPage]:
    """Return a ``ReadSources.filings`` callable backed by one immutable capture.

    A capture newer than the run cutoff yields an empty page whose provenance
    the tool runner then rejects as future data; it is never backdated.
    Identity mismatches are likewise rejected by the runner, not remapped here.
    """
    if type(max_items) is not int or not 1 <= max_items <= MAX_FILINGS:
        raise ValueError("max_items must be an int between 1 and 100")

    def read(scope: ToolScope) -> FilingPage:
        known = tuple(
            item for item in adapter.get_filings(as_of=scope.as_of) if item.filed_at <= scope.as_of
        )
        newest = known[-max_items:]
        return FilingPage(
            instrument=adapter.instrument,
            items=tuple(reversed(newest)),
            provenance=adapter.provenance,
            has_more=len(known) > len(newest),
        )

    return read
