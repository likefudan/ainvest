"""Compose a captured SEC EDGAR adapter into the research ``filings`` reader.

The reader performs no network I/O: capture happens earlier and explicitly via
``ainvest.data.providers.sec.capture_company``. It only selects metadata known
by the run's cutoff, newest first, bounded to the ``FilingPage`` limit.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from ainvest.agents.tools.models import FilingPage, FundamentalsPage, ToolScope
from ainvest.data.models import FundamentalRequest, SecFundamentalObservation
from ainvest.data.providers.sec import SecEdgarAdapter

MAX_FILINGS: Final = 100
MAX_FUNDAMENTALS: Final = 40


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


def sec_fundamentals_reader(
    adapter: SecEdgarAdapter, *, max_items: int = MAX_FUNDAMENTALS
) -> Callable[[ToolScope], FundamentalsPage]:
    """Return a ``ReadSources.fundamentals`` callable backed by one capture.

    Selects normalized facts (revenue, net income, operating income, assets,
    liabilities) whose filing was accepted by the run cutoff, newest period
    first. A capture taken after the cutoff is rejected by the adapter.
    """
    if type(max_items) is not int or not 1 <= max_items <= MAX_FUNDAMENTALS:
        raise ValueError("max_items must be an int between 1 and 40")

    def read(scope: ToolScope) -> FundamentalsPage:
        request = FundamentalRequest(
            symbols=(adapter.instrument.symbol,), as_of=scope.as_of, page_size=100
        )
        items: list[SecFundamentalObservation] = []
        while True:
            page = adapter.get_fundamentals(request)
            items.extend(item for item in page.items if isinstance(item, SecFundamentalObservation))
            if page.next_cursor is None:
                break
            request = request.model_copy(update={"cursor": page.next_cursor})
        known = sorted(
            (item for item in items if item.filing.filed_at <= scope.as_of),
            key=lambda item: (
                item.period.end_date,
                item.filing.filed_at,
                item.filing.accession_number,
                item.reporting_context,
                item.period.start_date,
            ),
            reverse=True,
        )
        return FundamentalsPage(
            instrument=adapter.instrument,
            items=tuple(known[:max_items]),
            provenance=adapter.provenance,
            has_more=len(known) > max_items,
        )

    return read
