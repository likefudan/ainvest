"""Canonical instrument identity from an operator-reviewed reference (P06-T2 Part 2).

The pinned Robinhood read surface supplies an instrument ID and symbol but no
listing MIC, trading currency, price tick or quantity increment. The owner
chose (2026-12-12) to supply those facts from an operator-reviewed static
reference table, joined to Robinhood's own observations at read time.

:func:`verify_instrument_identity` builds a canonical
:class:`~ainvest.schemas.common.InstrumentIdentity` plus the order increments
only when **all** of these hold, and otherwise returns stable failure codes:

* the reference table has exactly one reviewed row for the symbol, and its
  review is not older than the caller's maximum age;
* a provider read in this snapshot observed the same ``(instrument_id,
  symbol)`` pair as the reviewed row (ID and symbol must both match);
* a same-symbol tradability read shows the instrument tradeable and active,
  and its country code (when present) matches the reviewed listing country.

The table never grants trading permission and is not the risk allowlist: it
only lets identity-bearing models be built. Values in it are operator facts,
not provider data; provider text never fills a missing reference field.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StringConstraints, ValidationError, model_validator

from ainvest.config import ConfigError, load_yaml_mapping
from ainvest.execution.robinhood.read_models import (
    Digest,
    EquityTradabilityRead,
    InstrumentId,
    PartialInstrumentReference,
    RobinhoodReadEvidence,
    TradabilityState,
)
from ainvest.schemas.common import (
    SCHEMA_VERSION_V1,
    AssetType,
    CurrencyCode,
    DomainModel,
    ExchangeMic,
    InstrumentIdentity,
    PositiveDecimal,
    SchemaVersion,
    Symbol,
    UtcDateTime,
    ensure_utc,
)

#: Listing venues accepted for the first release (regular US session only).
SUPPORTED_MICS: frozenset[str] = frozenset({"XNYS", "XNAS", "ARCX", "BATS", "XASE"})
IDENTITY_PROVIDER = "robinhood_mcp"
MAX_REFERENCE_ROWS = 500
MAX_REFERENCE_BYTES = 256 * 1024

ReviewerId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9_.@-]{1,64}$", min_length=1, max_length=64),
]
CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
SectorLabel = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]


class ReviewedInstrument(DomainModel):
    """One operator-reviewed row. Every field is required; nothing is inferred."""

    symbol: Symbol
    robinhood_instrument_id: InstrumentId
    exchange_mic: ExchangeMic
    currency: CurrencyCode
    asset_type: AssetType
    country: CountryCode
    price_increment: PositiveDecimal
    quantity_increment: PositiveDecimal
    reviewed_at: UtcDateTime
    reviewed_by: ReviewerId
    #: Operator sector label for risk sector limits. Optional here; a missing
    #: sector makes the risk sector rule reject the candidate (fail closed).
    sector: SectorLabel | None = None

    @model_validator(mode="after")
    def _first_release_bounds(self) -> Self:
        if self.exchange_mic not in SUPPORTED_MICS:
            raise ValueError("exchange_mic is not a supported first-release US venue")
        if self.currency != "USD" or self.country != "US":
            raise ValueError("first release supports US-listed USD instruments only")
        return self


class InstrumentReferenceTable(DomainModel):
    """Versioned operator-reviewed reference; unique by symbol and by ID."""

    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    reference_version: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
    instruments: tuple[ReviewedInstrument, ...] = Field(max_length=MAX_REFERENCE_ROWS)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        symbols = [row.symbol for row in self.instruments]
        ids = [row.robinhood_instrument_id for row in self.instruments]
        if len(set(symbols)) != len(symbols) or len(set(ids)) != len(ids):
            raise ValueError("reference symbols and instrument IDs must be unique")
        return self

    def row_for(self, symbol: str) -> ReviewedInstrument | None:
        return next((row for row in self.instruments if row.symbol == symbol), None)


def load_instrument_reference(path: Path | str) -> InstrumentReferenceTable:
    """Load a reviewed reference YAML with safe loading and size bounds."""

    file_path = Path(path)
    try:
        if file_path.is_symlink() or not file_path.is_file():
            raise ConfigError(
                "Instrument reference must be a regular file",
                code="INSTRUMENT_REFERENCE_FILE",
            )
        if file_path.stat().st_size > MAX_REFERENCE_BYTES:
            raise ConfigError(
                "Instrument reference exceeds the size bound",
                code="INSTRUMENT_REFERENCE_SIZE",
            )
    except OSError as exc:
        raise ConfigError(
            "Instrument reference is unreadable", code="INSTRUMENT_REFERENCE_FILE"
        ) from exc
    raw = load_yaml_mapping(file_path)
    try:
        return InstrumentReferenceTable.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(
            "Instrument reference failed validation", code="INSTRUMENT_REFERENCE_INVALID"
        ) from exc


class IdentityProofFailure(StrEnum):
    """Stable, value-free reasons a canonical identity could not be built."""

    REFERENCE_MISSING = "reference_missing"
    REFERENCE_STALE = "reference_stale"
    REFERENCE_FROM_FUTURE = "reference_from_future"
    PROVIDER_ID_MISSING = "provider_id_missing"
    PROVIDER_ID_MISMATCH = "provider_id_mismatch"
    PROVIDER_SYMBOL_MISMATCH = "provider_symbol_mismatch"
    TRADABILITY_MISSING = "tradability_missing"
    TRADABILITY_SYMBOL_MISMATCH = "tradability_symbol_mismatch"
    NOT_TRADEABLE = "not_tradeable"
    INSTRUMENT_INACTIVE = "instrument_inactive"
    COUNTRY_MISMATCH = "country_mismatch"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    INVALID_MAX_AGE = "invalid_max_age"


class CanonicalInstrumentProof(DomainModel):
    """Canonical identity plus order increments, bound to its evidence."""

    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    proof_version: Literal["robinhood-instrument-identity-proof.v1"] = (
        "robinhood-instrument-identity-proof.v1"
    )
    identity: InstrumentIdentity
    price_increment: PositiveDecimal
    quantity_increment: PositiveDecimal
    reference_version: str
    reference_reviewed_at: UtcDateTime
    reference_reviewed_by: ReviewerId
    observation_result_digest: Digest
    tradability_result_digest: Digest
    manifest_digest: Digest


class IdentityProofResult(DomainModel):
    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    symbol: Symbol
    verified: StrictBool
    proof: CanonicalInstrumentProof | None = None
    failures: tuple[IdentityProofFailure, ...] = ()

    @model_validator(mode="after")
    def _is_coherent(self) -> Self:
        if self.verified != (self.proof is not None) or self.verified == bool(self.failures):
            raise ValueError("verified result needs a proof and no failures, and vice versa")
        if self.proof is not None and self.proof.identity.symbol != self.symbol:
            raise ValueError("proof symbol must match result symbol")
        return self


def verify_instrument_identity(
    symbol: str,
    *,
    reference: InstrumentReferenceTable,
    observed: PartialInstrumentReference | None,
    observed_evidence: RobinhoodReadEvidence | None,
    tradability: EquityTradabilityRead | None,
    tradability_evidence: RobinhoodReadEvidence | None,
    now: datetime | str,
    max_reference_age: timedelta,
) -> IdentityProofResult:
    """Return a canonical identity for ``symbol`` or every reason it failed."""

    failures: list[IdentityProofFailure] = []
    current = ensure_utc(now)
    if max_reference_age <= timedelta(0):
        failures.append(IdentityProofFailure.INVALID_MAX_AGE)

    row = reference.row_for(symbol)
    if row is None:
        failures.append(IdentityProofFailure.REFERENCE_MISSING)
    elif row.reviewed_at > current:
        failures.append(IdentityProofFailure.REFERENCE_FROM_FUTURE)
    elif current - row.reviewed_at > max_reference_age:
        failures.append(IdentityProofFailure.REFERENCE_STALE)

    if observed is None or observed.instrument_id is None or observed_evidence is None:
        failures.append(IdentityProofFailure.PROVIDER_ID_MISSING)
    elif row is not None:
        if observed.instrument_id != row.robinhood_instrument_id:
            failures.append(IdentityProofFailure.PROVIDER_ID_MISMATCH)
        if observed.symbol != symbol:
            failures.append(IdentityProofFailure.PROVIDER_SYMBOL_MISMATCH)

    if tradability is None or tradability_evidence is None:
        failures.append(IdentityProofFailure.TRADABILITY_MISSING)
    else:
        if tradability.instrument.symbol != symbol:
            failures.append(IdentityProofFailure.TRADABILITY_SYMBOL_MISMATCH)
        if not tradability.tradeable:
            failures.append(IdentityProofFailure.NOT_TRADEABLE)
        if tradability.state is not TradabilityState.ACTIVE:
            failures.append(IdentityProofFailure.INSTRUMENT_INACTIVE)
        if (
            row is not None
            and tradability.country is not None
            and tradability.country != row.country
        ):
            failures.append(IdentityProofFailure.COUNTRY_MISMATCH)

    if (
        observed_evidence is not None
        and tradability_evidence is not None
        and observed_evidence.manifest_digest != tradability_evidence.manifest_digest
    ):
        failures.append(IdentityProofFailure.EVIDENCE_MISMATCH)

    ordered = tuple(dict.fromkeys(failures))
    if ordered or row is None or observed_evidence is None or tradability_evidence is None:
        return IdentityProofResult(symbol=symbol, verified=False, failures=ordered)

    identity = InstrumentIdentity(
        instrument_id=row.robinhood_instrument_id,
        symbol=row.symbol,
        exchange=row.exchange_mic,
        currency=row.currency,
        asset_type=row.asset_type,
        identity_as_of=row.reviewed_at,
        provider=IDENTITY_PROVIDER,
    )
    proof = CanonicalInstrumentProof(
        identity=identity,
        price_increment=row.price_increment,
        quantity_increment=row.quantity_increment,
        reference_version=reference.reference_version,
        reference_reviewed_at=row.reviewed_at,
        reference_reviewed_by=row.reviewed_by,
        observation_result_digest=observed_evidence.result_digest,
        tradability_result_digest=tradability_evidence.result_digest,
        manifest_digest=observed_evidence.manifest_digest,
    )
    return IdentityProofResult(symbol=symbol, verified=True, proof=proof)


__all__ = [
    "IDENTITY_PROVIDER",
    "SUPPORTED_MICS",
    "CanonicalInstrumentProof",
    "IdentityProofFailure",
    "IdentityProofResult",
    "InstrumentReferenceTable",
    "ReviewedInstrument",
    "load_instrument_reference",
    "verify_instrument_identity",
]
