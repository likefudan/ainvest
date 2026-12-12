"""Canonical identity from an operator-reviewed reference (P06-T2 Part 2 input)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from ainvest.config import ConfigError
from ainvest.execution.robinhood.identity_proof import (
    IdentityProofFailure,
    IdentityProofResult,
    InstrumentReferenceTable,
    ReviewedInstrument,
    load_instrument_reference,
    verify_instrument_identity,
)
from ainvest.execution.robinhood.mappers import map_closed_equity_orders, map_equity_tradability
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.prose import discard_provider_prose
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.read_models import (
    EquityTradabilityRead,
    PartialInstrumentReference,
    RobinhoodReadEvidence,
)
from ainvest.schemas.common import AssetType

REPO = Path(__file__).resolve().parents[4]
FIXTURES = REPO / "tests" / "fixtures" / "rh_mcp" / "current" / "p06-t1-part2"
RECEIVED_AT = "2026-08-10T15:00:03Z"
NOW = "2026-08-10T15:00:05Z"
DIGEST_O = f"sha256:{'c' * 64}"
DIGEST_T = f"sha256:{'d' * 64}"
MAX_AGE = timedelta(days=90)


def _gateway(capability: str, digest: str, raw: dict[str, Any] | None = None) -> GatewayReadResult:
    if raw is None:
        raw = json.loads((FIXTURES / f"{capability}.json").read_text(encoding="utf-8"))
    payload = discard_provider_prose(cast(dict[str, Any], raw))
    assert isinstance(payload, dict)
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=EXPECTED_MANIFEST_DIGEST,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=digest,
        observed_at=RECEIVED_AT,
        payload=payload,
        warnings=(),
    )


def _observed() -> tuple[PartialInstrumentReference, RobinhoodReadEvidence]:
    read = map_closed_equity_orders(
        _gateway("get_equity_orders", DIGEST_O), received_at=RECEIVED_AT
    )
    return read.closed_orders[0].instrument, read.evidence


def _tradability(**overrides: Any) -> tuple[EquityTradabilityRead, RobinhoodReadEvidence]:
    raw = json.loads((FIXTURES / "get_equity_tradability.json").read_text(encoding="utf-8"))
    raw["data"]["results"][0].update(overrides)
    read = map_equity_tradability(
        _gateway("get_equity_tradability", DIGEST_T, raw),
        received_at=RECEIVED_AT,
        expected_symbols=("AAPL", "MSFT"),
    )
    return read.tradabilities[0], read.evidence


def _row(**overrides: Any) -> ReviewedInstrument:
    values: dict[str, Any] = {
        "symbol": "AAPL",
        "robinhood_instrument_id": "instrument-aapl-123",
        "exchange_mic": "XNAS",
        "currency": "USD",
        "asset_type": "EQUITY",
        "country": "US",
        "price_increment": "0.01",
        "quantity_increment": "0.000001",
        "reviewed_at": "2026-08-01T00:00:00Z",
        "reviewed_by": "owner",
    }
    values.update(overrides)
    return ReviewedInstrument.model_validate(values)


def _table(*rows: ReviewedInstrument) -> InstrumentReferenceTable:
    return InstrumentReferenceTable(reference_version="test-1", instruments=rows or (_row(),))


def _verify(
    *,
    table: InstrumentReferenceTable | None = None,
    observed: tuple[PartialInstrumentReference | None, RobinhoodReadEvidence | None] | None = None,
    tradability: tuple[EquityTradabilityRead | None, RobinhoodReadEvidence | None] | None = None,
    now: str = NOW,
    max_age: timedelta = MAX_AGE,
) -> IdentityProofResult:
    obs, obs_evidence = observed if observed is not None else _observed()
    trad, trad_evidence = tradability if tradability is not None else _tradability()
    return verify_instrument_identity(
        "AAPL",
        reference=table or _table(),
        observed=obs,
        observed_evidence=obs_evidence,
        tradability=trad,
        tradability_evidence=trad_evidence,
        now=now,
        max_reference_age=max_age,
    )


@pytest.mark.unit
def test_reviewed_reference_and_provider_observation_build_canonical_identity() -> None:
    result = _verify()
    assert result.verified is True
    proof = result.proof
    assert proof is not None
    identity = proof.identity
    assert identity.instrument_id == "instrument-aapl-123"
    assert identity.symbol == "AAPL"
    assert identity.exchange == "XNAS"
    assert identity.currency == "USD"
    assert identity.asset_type is AssetType.EQUITY
    assert identity.provider == "robinhood_mcp"
    assert proof.price_increment == Decimal("0.01")
    assert proof.quantity_increment == Decimal("0.000001")
    assert proof.reference_version == "test-1"
    assert proof.observation_result_digest == DIGEST_O
    assert proof.tradability_result_digest == DIGEST_T
    assert proof.manifest_digest == EXPECTED_MANIFEST_DIGEST


@pytest.mark.unit
def test_partial_display_reference_is_unchanged() -> None:
    observed, _ = _observed()
    assert observed.identity_verified is False


@pytest.mark.unit
def test_missing_reference_row_fails_closed() -> None:
    result = _verify(table=_table(_row(symbol="MSFT", robinhood_instrument_id="instrument-msft")))
    assert result.failures == (IdentityProofFailure.REFERENCE_MISSING,)


@pytest.mark.unit
def test_stale_or_future_review_fails_closed() -> None:
    stale = _verify(table=_table(_row(reviewed_at="2026-01-01T00:00:00Z")))
    assert stale.failures == (IdentityProofFailure.REFERENCE_STALE,)
    future = _verify(table=_table(_row(reviewed_at="2026-08-11T00:00:00Z")))
    assert future.failures == (IdentityProofFailure.REFERENCE_FROM_FUTURE,)
    bad_age = _verify(max_age=timedelta(0))
    assert IdentityProofFailure.INVALID_MAX_AGE in bad_age.failures


@pytest.mark.unit
def test_provider_id_or_symbol_mismatch_fails_closed() -> None:
    wrong_id = _verify(table=_table(_row(robinhood_instrument_id="instrument-other")))
    assert wrong_id.failures == (IdentityProofFailure.PROVIDER_ID_MISMATCH,)
    observed, evidence = _observed()
    renamed = observed.model_copy(update={"symbol": "AAPLX"})
    wrong_symbol = _verify(observed=(renamed, evidence))
    assert wrong_symbol.failures == (IdentityProofFailure.PROVIDER_SYMBOL_MISMATCH,)


@pytest.mark.unit
def test_missing_provider_observation_fails_closed() -> None:
    observed, evidence = _observed()
    without_id = PartialInstrumentReference(symbol="AAPL")
    assert _verify(observed=(without_id, evidence)).failures == (
        IdentityProofFailure.PROVIDER_ID_MISSING,
    )
    assert _verify(observed=(None, None)).failures == (IdentityProofFailure.PROVIDER_ID_MISSING,)
    assert _verify(observed=(observed, None)).failures == (
        IdentityProofFailure.PROVIDER_ID_MISSING,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"tradeable": False}, IdentityProofFailure.NOT_TRADEABLE),
        ({"state": "inactive"}, IdentityProofFailure.INSTRUMENT_INACTIVE),
        ({"country": "CA"}, IdentityProofFailure.COUNTRY_MISMATCH),
    ],
)
def test_tradability_contradictions_fail_closed(
    overrides: dict[str, Any], expected: IdentityProofFailure
) -> None:
    result = _verify(tradability=_tradability(**overrides))
    assert result.verified is False
    assert expected in result.failures


@pytest.mark.unit
def test_missing_or_foreign_tradability_fails_closed() -> None:
    assert _verify(tradability=(None, None)).failures == (IdentityProofFailure.TRADABILITY_MISSING,)
    trad, evidence = _tradability()
    other = trad.model_copy(
        update={"instrument": trad.instrument.model_copy(update={"symbol": "MSFT"})}
    )
    assert (
        IdentityProofFailure.TRADABILITY_SYMBOL_MISMATCH
        in _verify(tradability=(other, evidence)).failures
    )
    foreign = evidence.model_copy(update={"manifest_digest": f"sha256:{'e' * 64}"})
    assert _verify(tradability=(trad, foreign)).failures == (
        IdentityProofFailure.EVIDENCE_MISMATCH,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange_mic": "XLON"},
        {"currency": "EUR"},
        {"country": "GB"},
        {"price_increment": "0"},
        {"quantity_increment": "-1"},
        {"asset_type": "CRYPTO"},
        {"exchange_mic": None},
    ],
)
def test_reference_rows_reject_out_of_scope_or_missing_facts(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _row(**overrides)


@pytest.mark.unit
def test_reference_table_rejects_duplicates() -> None:
    with pytest.raises(ValueError):
        _table(_row(), _row(robinhood_instrument_id="instrument-other"))
    with pytest.raises(ValueError):
        _table(_row(), _row(symbol="AAPLX"))


@pytest.mark.unit
def test_committed_example_loads_and_is_synthetic() -> None:
    table = load_instrument_reference(REPO / "config" / "instrument-reference.example.yaml")
    assert [row.symbol for row in table.instruments] == ["EXMPL"]
    assert "not-reviewed" in table.instruments[0].robinhood_instrument_id


@pytest.mark.unit
def test_loader_rejects_unsafe_or_invalid_files(tmp_path: Path) -> None:
    good = (REPO / "config" / "instrument-reference.example.yaml").read_text(encoding="utf-8")
    link = tmp_path / "link.yaml"
    target = tmp_path / "target.yaml"
    target.write_text(good, encoding="utf-8")
    link.symlink_to(target)
    with pytest.raises(ConfigError) as symlink:
        load_instrument_reference(link)
    assert symlink.value.code == "INSTRUMENT_REFERENCE_FILE"

    with pytest.raises(ConfigError) as missing:
        load_instrument_reference(tmp_path / "absent.yaml")
    assert missing.value.code == "INSTRUMENT_REFERENCE_FILE"

    big = tmp_path / "big.yaml"
    big.write_text("#" * (256 * 1024 + 1), encoding="utf-8")
    with pytest.raises(ConfigError) as oversized:
        load_instrument_reference(big)
    assert oversized.value.code == "INSTRUMENT_REFERENCE_SIZE"

    invalid = tmp_path / "invalid.yaml"
    invalid.write_text(good.replace('"XNAS"', '"XLON"'), encoding="utf-8")
    with pytest.raises(ConfigError) as bad:
        load_instrument_reference(invalid)
    assert bad.value.code == "INSTRUMENT_REFERENCE_INVALID"


@pytest.mark.unit
def test_result_model_rejects_incoherent_states() -> None:
    with pytest.raises(ValueError):
        IdentityProofResult(symbol="AAPL", verified=True)
    with pytest.raises(ValueError):
        IdentityProofResult(symbol="AAPL", verified=False)
    good = _verify()
    with pytest.raises(ValueError):
        IdentityProofResult(symbol="MSFT", verified=True, proof=good.proof)
