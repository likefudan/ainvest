"""Regular-session evidence for one normalized Robinhood quote (P06-T2 Part 2 input).

The pinned ``get_equity_quotes`` surface says its last price is a regular-hours
print, but it supplies no exchange-calendar proof. P06-T1 therefore maps every
quote ``session_unverified``. This module produces the separate, reviewable
proof that Part 2 needs, without changing the display mapping:

* every venue timestamp on the quote (last, bid, ask) and the local receipt
  time fall inside one regular session of the same America/New_York trading
  day, according to an injected :class:`MarketCalendar`;
* that holds on *every* required venue calendar. The pinned surface does not
  name a listing MIC, so the default requires XNYS **and** XNAS to agree;
* the quote is otherwise live-eligible (fresh, two-sided, traded, active, not
  crossed); ``session_unverified`` is the only reason this module may clear;
* a same-symbol tradability read from the same snapshot shows the instrument
  active and tradeable with no internal halt that covers the receipt time.

Any doubt, including an ``UNKNOWN`` calendar answer, yields a rejection with
stable reason codes. A proof is *only* session evidence. It does not create a
canonical InstrumentIdentity, does not bind an account and does not promote
anything into Strategy/Sizer/Risk by itself.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from enum import StrEnum
from typing import Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, model_validator

from ainvest.data.calendar_port import MarketCalendar, SessionStatus
from ainvest.execution.robinhood.read_models import (
    Digest,
    EquityQuoteRead,
    EquityTradabilityRead,
    HaltSession,
    QuoteIneligibility,
    RobinhoodReadEvidence,
    TradabilityState,
)
from ainvest.schemas.common import (
    SCHEMA_VERSION_V1,
    DomainModel,
    SchemaVersion,
    Symbol,
    UtcDateTime,
    ensure_utc,
)

_ET = ZoneInfo("America/New_York")

#: Venues whose regular-session calendars must all agree. The pinned provider
#: surface carries no listing MIC, so we cannot pick one venue's calendar.
DEFAULT_REQUIRED_VENUES: tuple[str, ...] = ("XNYS", "XNAS")

SESSION_PROOF_VERSION: Final = "robinhood-regular-session-proof.v1"


class SessionProofFailure(StrEnum):
    """Stable, value-free reasons a quote could not be proven regular-session."""

    QUOTE_NOT_ELIGIBLE = "quote_not_eligible"
    MISSING_TIMESTAMP = "missing_timestamp"
    CALENDAR_UNKNOWN = "calendar_unknown"
    OUTSIDE_REGULAR_SESSION = "outside_regular_session"
    CROSSES_TRADING_DAY = "crosses_trading_day"
    RECEIPT_BEFORE_QUOTE = "receipt_before_quote"
    TRADABILITY_MISSING = "tradability_missing"
    TRADABILITY_SYMBOL_MISMATCH = "tradability_symbol_mismatch"
    NOT_TRADEABLE = "not_tradeable"
    INSTRUMENT_INACTIVE = "instrument_inactive"
    INTERNAL_HALT = "internal_halt"
    INVALID_REQUIRED_VENUES = "invalid_required_venues"
    EVIDENCE_MISMATCH = "evidence_mismatch"


class RegularSessionProof(DomainModel):
    """Verified, digest-bound evidence that one quote is a regular-session quote."""

    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    proof_version: Literal["robinhood-regular-session-proof.v1"] = SESSION_PROOF_VERSION
    symbol: Symbol
    trading_day: date
    venues: tuple[str, ...] = Field(min_length=1)
    earliest_quote_at: UtcDateTime
    latest_quote_at: UtcDateTime
    received_at: UtcDateTime
    quote_result_digest: Digest
    tradability_result_digest: Digest
    manifest_digest: Digest

    @model_validator(mode="after")
    def _times_are_ordered(self) -> Self:
        if not self.earliest_quote_at <= self.latest_quote_at <= self.received_at:
            raise ValueError("proof timestamps must be ordered quote <= receipt")
        if len(set(self.venues)) != len(self.venues):
            raise ValueError("proof venues must be unique")
        return self


class SessionProofResult(DomainModel):
    """Either a proof or a non-empty tuple of reasons; never both."""

    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    symbol: Symbol
    verified: StrictBool
    proof: RegularSessionProof | None = None
    failures: tuple[SessionProofFailure, ...] = ()

    @model_validator(mode="after")
    def _is_coherent(self) -> Self:
        if self.verified != (self.proof is not None) or self.verified == bool(self.failures):
            raise ValueError("verified result needs a proof and no failures, and vice versa")
        if self.proof is not None and self.proof.symbol != self.symbol:
            raise ValueError("proof symbol must match result symbol")
        return self


def _venues(required_venues: Iterable[str]) -> tuple[str, ...] | None:
    venues = tuple(required_venues)
    if not venues or len(set(venues)) != len(venues):
        return None
    if any(not isinstance(v, str) or not v.isascii() or not v.isupper() for v in venues):
        return None
    return venues


def _session_failures(
    moments: tuple[datetime, ...],
    *,
    calendar: MarketCalendar,
    venues: tuple[str, ...],
) -> list[SessionProofFailure]:
    failures: list[SessionProofFailure] = []
    for moment in moments:
        for venue in venues:
            try:
                status = calendar.session_status(moment, exchange=venue)
            except Exception:  # any calendar fault fails closed
                status = SessionStatus.UNKNOWN
            if status is SessionStatus.UNKNOWN:
                failures.append(SessionProofFailure.CALENDAR_UNKNOWN)
            elif status is not SessionStatus.OPEN:
                failures.append(SessionProofFailure.OUTSIDE_REGULAR_SESSION)
    if len({moment.astimezone(_ET).date() for moment in moments}) != 1:
        failures.append(SessionProofFailure.CROSSES_TRADING_DAY)
    return failures


def _halt_covers(tradability: EquityTradabilityRead, received_at: datetime) -> bool:
    """Use only structured halt fields; halt reason/details are untrusted text.

    The provider reports "no halt" as free text (for example ``none``), which
    must not be parsed. A halt session tag without a bounded window is treated
    as open-ended, because the receipt time cannot be proven outside it.
    """

    sessions = set(tradability.internal_halt_sessions)
    relevant = not sessions or bool(sessions & {HaltSession.REGULAR, HaltSession.ALL_DAY})
    start, end = tradability.internal_halt_start_time, tradability.internal_halt_end_time
    if start is None or end is None:
        return bool(sessions) and relevant
    return relevant and start <= received_at <= end


def _tradability_failures(
    quote: EquityQuoteRead,
    tradability: EquityTradabilityRead | None,
    received_at: datetime,
) -> list[SessionProofFailure]:
    if tradability is None:
        return [SessionProofFailure.TRADABILITY_MISSING]
    failures: list[SessionProofFailure] = []
    if tradability.instrument.symbol != quote.symbol:
        failures.append(SessionProofFailure.TRADABILITY_SYMBOL_MISMATCH)
    if not tradability.tradeable:
        failures.append(SessionProofFailure.NOT_TRADEABLE)
    if tradability.state is not TradabilityState.ACTIVE:
        failures.append(SessionProofFailure.INSTRUMENT_INACTIVE)
    if _halt_covers(tradability, received_at):
        failures.append(SessionProofFailure.INTERNAL_HALT)
    return failures


def verify_regular_session(
    quote: EquityQuoteRead,
    *,
    quote_evidence: RobinhoodReadEvidence,
    tradability: EquityTradabilityRead | None,
    tradability_evidence: RobinhoodReadEvidence | None,
    received_at: datetime | str,
    calendar: MarketCalendar,
    required_venues: Iterable[str] = DEFAULT_REQUIRED_VENUES,
) -> SessionProofResult:
    """Return a regular-session proof for ``quote`` or every reason it failed.

    ``received_at`` must be the same local receipt time that was passed to
    ``map_equity_quotes`` so freshness and session are judged at one instant.
    """

    failures: list[SessionProofFailure] = []
    venues = _venues(required_venues)
    if venues is None:
        failures.append(SessionProofFailure.INVALID_REQUIRED_VENUES)
    received = ensure_utc(received_at)

    if set(quote.ineligibility) - {QuoteIneligibility.SESSION_UNVERIFIED}:
        failures.append(SessionProofFailure.QUOTE_NOT_ELIGIBLE)
    quote_times = (quote.last_at, quote.bid_at, quote.ask_at)
    present = tuple(moment for moment in quote_times if moment is not None)
    if len(present) != len(quote_times):
        failures.append(SessionProofFailure.MISSING_TIMESTAMP)
    if any(moment > received for moment in present):
        failures.append(SessionProofFailure.RECEIPT_BEFORE_QUOTE)
    if venues is not None:
        failures.extend(_session_failures((*present, received), calendar=calendar, venues=venues))
    failures.extend(_tradability_failures(quote, tradability, received))
    if tradability is not None and tradability_evidence is None:
        failures.append(SessionProofFailure.TRADABILITY_MISSING)
    if (
        tradability_evidence is not None
        and tradability_evidence.manifest_digest != quote_evidence.manifest_digest
    ):
        failures.append(SessionProofFailure.EVIDENCE_MISMATCH)

    ordered = tuple(dict.fromkeys(failures))
    if ordered or venues is None or tradability_evidence is None:
        return SessionProofResult(symbol=quote.symbol, verified=False, failures=ordered)
    proof = RegularSessionProof(
        symbol=quote.symbol,
        trading_day=received.astimezone(_ET).date(),
        venues=venues,
        earliest_quote_at=min(present),
        latest_quote_at=max(present),
        received_at=received,
        quote_result_digest=quote_evidence.result_digest,
        tradability_result_digest=tradability_evidence.result_digest,
        manifest_digest=quote_evidence.manifest_digest,
    )
    return SessionProofResult(symbol=quote.symbol, verified=True, proof=proof)


__all__ = [
    "DEFAULT_REQUIRED_VENUES",
    "SESSION_PROOF_VERSION",
    "RegularSessionProof",
    "SessionProofFailure",
    "SessionProofResult",
    "verify_regular_session",
]
