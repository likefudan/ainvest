"""Regular-session proof for normalized Robinhood quotes (P06-T2 Part 2 input)."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from ainvest.data.calendar_port import FakeMarketCalendar, SessionStatus
from ainvest.execution.robinhood.mappers import map_equity_quotes, map_equity_tradability
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.prose import discard_provider_prose
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.read_models import (
    EquityQuoteRead,
    EquityTradabilityRead,
    QuoteIneligibility,
    RobinhoodReadEvidence,
    SessionEvidence,
)
from ainvest.execution.robinhood.session_proof import (
    SessionProofFailure,
    SessionProofResult,
    verify_regular_session,
)

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "rh_mcp" / "current"
# Monday 2026-08-10, 11:00 America/New_York (EDT, UTC-4): regular session.
TRADE_AT = "2026-08-10T15:00:00Z"
QUOTE_AT = "2026-08-10T15:00:01Z"
RECEIVED_AT = "2026-08-10T15:00:03Z"
DIGEST_Q = f"sha256:{'c' * 64}"
DIGEST_T = f"sha256:{'d' * 64}"
OTHER_MANIFEST = f"sha256:{'e' * 64}"
CALENDAR = FakeMarketCalendar(holidays=frozenset({date(2026, 9, 7)}))


def _raw(name: str) -> dict[str, Any]:
    for part in ("p06-t1-part1", "p06-t1-part2"):
        path = FIXTURES / part / f"{name}.json"
        if path.exists():
            return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    raise FileNotFoundError(name)


def _gateway(
    capability: str, raw: dict[str, Any], digest: str, observed_at: str = RECEIVED_AT
) -> GatewayReadResult:
    payload = discard_provider_prose(raw)
    assert isinstance(payload, dict)
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=EXPECTED_MANIFEST_DIGEST,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=digest,
        observed_at=observed_at,
        payload=payload,
        warnings=(),
    )


def _quote(
    *,
    trade_at: str = TRADE_AT,
    quote_at: str = QUOTE_AT,
    received_at: str = RECEIVED_AT,
) -> tuple[EquityQuoteRead, RobinhoodReadEvidence]:
    raw = _raw("get_equity_quotes")
    quote = raw["data"]["results"][0]["quote"]
    quote["venue_last_trade_time"] = trade_at
    quote["venue_bid_time"] = quote_at
    quote["venue_ask_time"] = quote_at
    read = map_equity_quotes(
        _gateway("get_equity_quotes", raw, DIGEST_Q, observed_at=received_at),
        received_at=received_at,
        max_quote_age_seconds=86_400,
    )
    return read.quotes[0], read.evidence


def _tradability(**overrides: Any) -> tuple[EquityTradabilityRead, RobinhoodReadEvidence]:
    raw = _raw("get_equity_tradability")
    raw["data"]["results"][0].update(overrides)
    read = map_equity_tradability(
        _gateway("get_equity_tradability", raw, DIGEST_T),
        received_at=RECEIVED_AT,
        expected_symbols=("AAPL", "MSFT"),
    )
    return read.tradabilities[0], read.evidence


def _verify(
    quote: tuple[EquityQuoteRead, RobinhoodReadEvidence] | None = None,
    tradability: tuple[EquityTradabilityRead, RobinhoodReadEvidence] | None = None,
    *,
    received_at: str = RECEIVED_AT,
    calendar: Any = CALENDAR,
    **kwargs: Any,
) -> SessionProofResult:
    read, evidence = quote or _quote(received_at=received_at)
    trad, trad_evidence = tradability or _tradability()
    return verify_regular_session(
        read,
        quote_evidence=evidence,
        tradability=trad,
        tradability_evidence=trad_evidence,
        received_at=received_at,
        calendar=calendar,
        **kwargs,
    )


@pytest.mark.unit
def test_regular_session_quote_yields_digest_bound_proof() -> None:
    quote, _ = _quote()
    # The display mapping itself is unchanged: still session-unverified.
    assert quote.ineligibility == (QuoteIneligibility.SESSION_UNVERIFIED,)

    result = _verify()

    assert result.verified is True
    assert result.failures == ()
    proof = result.proof
    assert proof is not None
    assert proof.symbol == "AAPL"
    assert proof.trading_day == date(2026, 8, 10)
    assert proof.venues == ("XNYS", "XNAS")
    assert proof.quote_result_digest == DIGEST_Q
    assert proof.tradability_result_digest == DIGEST_T
    assert proof.manifest_digest == EXPECTED_MANIFEST_DIGEST
    assert proof.earliest_quote_at <= proof.latest_quote_at <= proof.received_at


@pytest.mark.unit
def test_display_models_still_declare_session_unverified() -> None:
    raw = _raw("get_equity_tradability")
    read = map_equity_tradability(
        _gateway("get_equity_tradability", raw, DIGEST_T),
        received_at=RECEIVED_AT,
        expected_symbols=("AAPL", "MSFT"),
    )
    assert read.session_evidence is SessionEvidence.UNVERIFIED


@pytest.mark.unit
@pytest.mark.parametrize(
    ("trade_at", "quote_at", "received_at", "expected"),
    [
        # Saturday (the shared fixture's original date).
        (
            "2026-08-08T15:00:00Z",
            "2026-08-08T15:00:01Z",
            "2026-08-08T15:00:03Z",
            SessionProofFailure.OUTSIDE_REGULAR_SESSION,
        ),
        # Pre-market 08:00 ET.
        (
            "2026-08-10T12:00:00Z",
            "2026-08-10T12:00:01Z",
            "2026-08-10T12:00:03Z",
            SessionProofFailure.OUTSIDE_REGULAR_SESSION,
        ),
        # After-hours 16:00:00 ET is already closed.
        (
            "2026-08-10T20:00:00Z",
            "2026-08-10T20:00:00Z",
            "2026-08-10T20:00:00Z",
            SessionProofFailure.OUTSIDE_REGULAR_SESSION,
        ),
        # Labor Day holiday.
        (
            "2026-09-07T15:00:00Z",
            "2026-09-07T15:00:01Z",
            "2026-09-07T15:00:03Z",
            SessionProofFailure.OUTSIDE_REGULAR_SESSION,
        ),
        # Trade print from the previous session, receipt in today's session.
        (
            "2026-08-07T19:59:00Z",
            "2026-08-10T15:00:01Z",
            "2026-08-10T15:00:03Z",
            SessionProofFailure.CROSSES_TRADING_DAY,
        ),
        # Last trade print before today's open.
        (
            "2026-08-10T13:00:00Z",
            "2026-08-10T15:00:01Z",
            "2026-08-10T15:00:03Z",
            SessionProofFailure.OUTSIDE_REGULAR_SESSION,
        ),
    ],
)
def test_quotes_outside_one_regular_session_fail_closed(
    trade_at: str, quote_at: str, received_at: str, expected: SessionProofFailure
) -> None:
    quote = _quote(trade_at=trade_at, quote_at=quote_at, received_at=received_at)
    result = _verify(quote, received_at=received_at)
    assert result.verified is False
    assert result.proof is None
    assert expected in result.failures


@pytest.mark.unit
def test_unknown_or_failing_calendar_fails_closed() -> None:
    narrow = FakeMarketCalendar(supported_exchanges=frozenset({"XNYS"}))
    result = _verify(calendar=narrow)
    assert result.verified is False
    assert SessionProofFailure.CALENDAR_UNKNOWN in result.failures

    class Broken:
        def session_status(self, moment: datetime, *, exchange: str = "XNYS") -> SessionStatus:
            raise RuntimeError("calendar backend unavailable")

        def is_regular_session_open(self, moment: datetime, *, exchange: str = "XNYS") -> bool:
            raise RuntimeError("calendar backend unavailable")

    broken = _verify(calendar=Broken())
    assert broken.verified is False
    assert SessionProofFailure.CALENDAR_UNKNOWN in broken.failures


@pytest.mark.unit
@pytest.mark.parametrize("venues", [(), ("XNYS", "XNYS"), ("xnys",)])
def test_invalid_required_venues_fail_closed(venues: tuple[str, ...]) -> None:
    result = _verify(required_venues=venues)
    assert result.verified is False
    assert SessionProofFailure.INVALID_REQUIRED_VENUES in result.failures


@pytest.mark.unit
def test_otherwise_ineligible_quote_is_not_cleared() -> None:
    raw = _raw("get_equity_quotes")
    quote = raw["data"]["results"][0]["quote"]
    quote.update(venue_last_trade_time=TRADE_AT, venue_bid_time=QUOTE_AT, venue_ask_time="")
    quote["bid_price"] = "0"
    read = map_equity_quotes(
        _gateway("get_equity_quotes", raw, DIGEST_Q),
        received_at=RECEIVED_AT,
        max_quote_age_seconds=15,
    )
    result = _verify((read.quotes[0], read.evidence))
    assert result.verified is False
    assert SessionProofFailure.QUOTE_NOT_ELIGIBLE in result.failures
    assert SessionProofFailure.MISSING_TIMESTAMP in result.failures


@pytest.mark.unit
def test_stale_quote_is_not_cleared_even_inside_session() -> None:
    received_at = "2026-08-10T15:30:00Z"
    raw = _raw("get_equity_quotes")
    quote = raw["data"]["results"][0]["quote"]
    quote.update(venue_last_trade_time=TRADE_AT, venue_bid_time=QUOTE_AT, venue_ask_time=QUOTE_AT)
    read = map_equity_quotes(
        _gateway("get_equity_quotes", raw, DIGEST_Q, observed_at=received_at),
        received_at=received_at,
        max_quote_age_seconds=15,
    )
    result = _verify((read.quotes[0], read.evidence), received_at=received_at)
    assert result.verified is False
    assert result.failures == (SessionProofFailure.QUOTE_NOT_ELIGIBLE,)


@pytest.mark.unit
def test_receipt_before_quote_time_fails_closed() -> None:
    quote = _quote(received_at=RECEIVED_AT)
    result = _verify(quote, received_at="2026-08-10T14:59:59Z")
    assert result.verified is False
    assert SessionProofFailure.RECEIPT_BEFORE_QUOTE in result.failures


@pytest.mark.unit
def test_missing_tradability_or_its_evidence_fails_closed() -> None:
    quote, evidence = _quote()
    trad, _ = _tradability()
    no_trad = verify_regular_session(
        quote,
        quote_evidence=evidence,
        tradability=None,
        tradability_evidence=None,
        received_at=RECEIVED_AT,
        calendar=CALENDAR,
    )
    assert no_trad.failures == (SessionProofFailure.TRADABILITY_MISSING,)
    no_evidence = verify_regular_session(
        quote,
        quote_evidence=evidence,
        tradability=trad,
        tradability_evidence=None,
        received_at=RECEIVED_AT,
        calendar=CALENDAR,
    )
    assert no_evidence.failures == (SessionProofFailure.TRADABILITY_MISSING,)


@pytest.mark.unit
def test_tradability_from_another_manifest_fails_closed() -> None:
    trad, evidence = _tradability()
    foreign = evidence.model_copy(update={"manifest_digest": OTHER_MANIFEST})
    result = _verify(tradability=(trad, foreign))
    assert result.failures == (SessionProofFailure.EVIDENCE_MISMATCH,)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"tradeable": False}, SessionProofFailure.NOT_TRADEABLE),
        ({"state": "inactive"}, SessionProofFailure.INSTRUMENT_INACTIVE),
        (
            {
                "internal_halt_sessions": ["regular_hours"],
                "internal_halt_start_time": "2026-08-10T14:00:00Z",
                "internal_halt_end_time": "2026-08-10T16:00:00Z",
            },
            SessionProofFailure.INTERNAL_HALT,
        ),
        ({"internal_halt_sessions": ["all_day_hours"]}, SessionProofFailure.INTERNAL_HALT),
        (
            {
                "internal_halt_sessions": [],
                "internal_halt_start_time": "2026-08-10T15:00:00Z",
                "internal_halt_end_time": "2026-08-10T15:10:00Z",
            },
            SessionProofFailure.INTERNAL_HALT,
        ),
    ],
)
def test_untradeable_or_halted_instrument_fails_closed(
    overrides: dict[str, Any], expected: SessionProofFailure
) -> None:
    result = _verify(tradability=_tradability(**overrides))
    assert result.verified is False
    assert expected in result.failures


@pytest.mark.unit
def test_extended_hours_only_or_past_halt_does_not_block() -> None:
    extended = _verify(tradability=_tradability(internal_halt_sessions=["extended_hours"]))
    assert extended.verified is True
    past = _verify(
        tradability=_tradability(
            internal_halt_sessions=["regular_hours"],
            internal_halt_start_time="2026-08-07T14:00:00Z",
            internal_halt_end_time="2026-08-07T15:00:00Z",
        )
    )
    assert past.verified is True


@pytest.mark.unit
def test_tradability_symbol_mismatch_fails_closed() -> None:
    trad, evidence = _tradability()
    other = trad.model_copy(
        update={"instrument": trad.instrument.model_copy(update={"symbol": "MSFT"})}
    )
    result = _verify(tradability=(other, evidence))
    assert SessionProofFailure.TRADABILITY_SYMBOL_MISMATCH in result.failures


@pytest.mark.unit
def test_result_model_rejects_incoherent_states() -> None:
    with pytest.raises(ValueError):
        SessionProofResult(symbol="AAPL", verified=True)
    with pytest.raises(ValueError):
        SessionProofResult(symbol="AAPL", verified=False)
    good = _verify()
    assert good.proof is not None
    with pytest.raises(ValueError):
        SessionProofResult(
            symbol="MSFT",
            verified=True,
            proof=good.proof,
        )
