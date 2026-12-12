"""Captured SEC metadata reaches the research filings tool without I/O."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ainvest.agents.tools import (
    ReadSources,
    ResearchTools,
    ToolScope,
    sec_filings_reader,
    sec_fundamentals_reader,
)
from ainvest.data.providers.sec import SecEdgarAdapter
from ainvest.schemas.common import AssetType, InstrumentIdentity, QualityFlag
from ainvest.schemas.research import EvidenceKind

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures/sec"
CAPTURED = datetime(2026, 5, 4, tzinfo=UTC)
INSTRUMENT = InstrumentIdentity(
    instrument_id="synthetic-test",
    symbol="TEST",
    exchange="XNAS",
    currency="USD",
    asset_type=AssetType.EQUITY,
    identity_as_of=datetime(2025, 1, 1, tzinfo=UTC),
)


def capture(captured_at: datetime = CAPTURED) -> SecEdgarAdapter:
    return SecEdgarAdapter(
        instrument=INSTRUMENT,
        cik="1234",
        submissions=json.loads((FIXTURES / "company.json").read_text()),
        companyfacts=json.loads((FIXTURES / "facts.json").read_text()),
        captured_at=captured_at,
    )


def scope(
    as_of: datetime = CAPTURED + timedelta(minutes=1),
    instrument: InstrumentIdentity = INSTRUMENT,
) -> ToolScope:
    return ToolScope(
        run_id="research_sec_001", instrument=instrument, as_of=as_of, max_age_seconds=3600
    )


def test_reader_returns_newest_first_and_bounded() -> None:
    page = sec_filings_reader(capture())(scope())
    assert [item.form_type for item in page.items] == ["4", "8-K", "10-Q", "10-K"]
    assert page.instrument == INSTRUMENT
    assert not page.has_more
    bounded = sec_filings_reader(capture(), max_items=2)(scope())
    assert [item.accession_number for item in bounded.items] == [
        "0000001234-26-000004",
        "0000001234-26-000003",
    ]
    assert bounded.has_more


@pytest.mark.parametrize("value", [0, 101, True, 1.0])
def test_reader_limit_is_validated(value: object) -> None:
    with pytest.raises(ValueError):
        sec_filings_reader(capture(), max_items=value)  # type: ignore[arg-type]


def test_research_tool_cites_each_accession() -> None:
    with ResearchTools(scope(), ReadSources(filings=sec_filings_reader(capture()))) as tools:
        result = tools.filings()
    assert result.status == "partial"
    assert QualityFlag.PARTIAL in result.quality_flags
    locators = {item.locator for item in result.evidence if item.kind is EvidenceKind.FILING}
    assert locators >= {f"filing:sec.edgar/0000001234-26-00000{n}" for n in range(1, 5)}


def test_capture_after_cutoff_is_rejected_not_backdated() -> None:
    reader = sec_filings_reader(capture(CAPTURED + timedelta(days=1)))
    with ResearchTools(scope(), ReadSources(filings=reader)) as tools:
        result = tools.filings()
    assert result.status == "error"
    assert result.error_code == "FUTURE_DATA"


def test_capture_for_other_instrument_is_rejected() -> None:
    other = INSTRUMENT.model_copy(update={"instrument_id": "synthetic-other"})
    reader = sec_filings_reader(capture())
    with ResearchTools(scope(instrument=other), ReadSources(filings=reader)) as tools:
        result = tools.filings()
    assert result.status == "error"
    assert result.error_code == "IDENTITY_MISMATCH"


def test_fundamentals_reader_returns_bound_facts_newest_first() -> None:
    page = sec_fundamentals_reader(capture())(scope())
    assert page.items
    assert page.instrument == INSTRUMENT
    ends = [item.period.end_date for item in page.items]
    assert ends == sorted(ends, reverse=True)
    keys = {fact.key for item in page.items for fact in item.snapshot.facts}
    assert "net_income" in keys
    assert all(item.filing.filed_at <= scope().as_of for item in page.items)
    one = sec_fundamentals_reader(capture(), max_items=1)(scope())
    assert len(one.items) == 1
    assert one.has_more == (len(page.items) > 1)


@pytest.mark.parametrize("value", [0, 41, True])
def test_fundamentals_limit_is_validated(value: object) -> None:
    with pytest.raises(ValueError):
        sec_fundamentals_reader(capture(), max_items=value)  # type: ignore[arg-type]


def test_fundamentals_tool_cites_accessions() -> None:
    sources = ReadSources(fundamentals=sec_fundamentals_reader(capture()))
    with ResearchTools(scope(), sources) as tools:
        result = tools.fundamentals()
    assert result.status == "partial", result.error_code
    locators = {item.locator for item in result.evidence}
    assert any(locator.startswith("filing:sec.edgar/0000001234-26-") for locator in locators)


def test_fundamentals_capture_after_cutoff_is_rejected() -> None:
    reader = sec_fundamentals_reader(capture(CAPTURED + timedelta(days=1)))
    with ResearchTools(scope(), ReadSources(fundamentals=reader)) as tools:
        result = tools.fundamentals()
    assert result.status == "error"


def test_fundamentals_for_other_instrument_is_rejected() -> None:
    other = INSTRUMENT.model_copy(update={"instrument_id": "synthetic-other"})
    reader = sec_fundamentals_reader(capture())
    with ResearchTools(scope(instrument=other), ReadSources(fundamentals=reader)) as tools:
        result = tools.fundamentals()
    assert result.error_code == "IDENTITY_MISMATCH"
