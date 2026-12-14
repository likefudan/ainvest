"""Gate 4 rehearsal over a fake read gateway (no network, no submission)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from ainvest.data.calendar_port import FakeMarketCalendar
from ainvest.execution.robinhood.identity_proof import (
    InstrumentReferenceTable,
    ReviewedInstrument,
)
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.prose import discard_provider_prose
from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.orchestrator.fixtures import make_risk_config, make_strategy_context
from ainvest.orchestrator.gate4_rehearsal import main, run_gate4_rehearsal
from ainvest.risk import AllowlistEntry, RiskRuleConfig
from ainvest.schemas.common import AssetType, ensure_utc

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "rh_mcp" / "current"
NOW = ensure_utc("2026-08-10T15:00:05Z")
ACCOUNT = SecretStr("SENSITIVE-1234")
INSTRUMENT_ID = "instrument-aapl-123"


def _raw(name: str) -> dict[str, Any]:
    for part in ("p06-t1-part1", "p06-t1-part2"):
        path = FIXTURES / part / f"{name}.json"
        if path.exists():
            return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    raise FileNotFoundError(name)


def _result(capability: str, raw: Mapping[str, Any], digest: str) -> GatewayReadResult:
    payload = discard_provider_prose(dict(raw))
    assert isinstance(payload, dict)
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=EXPECTED_MANIFEST_DIGEST,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=f"sha256:{digest * 64}",
        observed_at="2026-08-10T15:00:02Z",
        payload=payload,
        warnings=(),
    )


class _Client:
    def __init__(self, *, search_id: str = INSTRUMENT_ID, holdings: bool = False) -> None:
        self.search_id = search_id
        self.holdings = holdings
        self.calls: list[str] = []

    async def read_accounts(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.calls.append("get_accounts")
        return _result("get_accounts", _raw("get_accounts"), "1")

    async def read_portfolio(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.calls.append("get_portfolio")
        raw = _raw("get_portfolio")
        raw["data"].update(
            options_value="200.00" if self.holdings else "0",
            crypto_value="0",
            equity_value="0",
            cash="9000.00",
            total_value="9200.00" if self.holdings else "9000.00",
        )
        raw["data"]["buying_power"]["buying_power"] = "9000.00"
        return _result("get_portfolio", raw, "2")

    async def read_equity_positions(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append("get_equity_positions")
        raw = _raw("get_equity_positions")
        raw["data"]["positions"] = []
        return _result("get_equity_positions", raw, "3")

    async def read_equity_orders(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append("get_equity_orders")
        raw = _raw("get_equity_orders")
        raw["data"]["orders"] = []
        return _result("get_equity_orders", raw, "4")

    async def read_equity_quotes(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append("get_equity_quotes")
        raw = _raw("get_equity_quotes")
        quote = raw["data"]["results"][0]["quote"]
        quote.update(
            venue_last_trade_time="2026-08-10T15:00:00Z",
            venue_bid_time="2026-08-10T15:00:01Z",
            venue_ask_time="2026-08-10T15:00:01Z",
        )
        return _result("get_equity_quotes", raw, "5")

    async def read_equity_tradability(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append("get_equity_tradability")
        raw = _raw("get_equity_tradability")
        raw["data"]["not_found"] = []
        return _result("get_equity_tradability", raw, "6")

    async def read_search(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.calls.append("search")
        raw = {
            "data": {
                "results": [
                    {
                        "instrument_id": self.search_id,
                        "symbol": "AAPL",
                        "name": "Apple",
                        "simple_name": "Apple",
                    }
                ],
                "currency_pairs": [],
                "market_indexes": [],
            }
        }
        return _result("search", raw, "7")


def _reference() -> InstrumentReferenceTable:
    return InstrumentReferenceTable(
        reference_version="test-1",
        instruments=(
            ReviewedInstrument.model_validate(
                {
                    "symbol": "AAPL",
                    "robinhood_instrument_id": INSTRUMENT_ID,
                    "exchange_mic": "XNAS",
                    "currency": "USD",
                    "asset_type": "EQUITY",
                    "country": "US",
                    "price_increment": "0.01",
                    "quantity_increment": "1",
                    "reviewed_at": "2026-08-01T00:00:00Z",
                    "reviewed_by": "owner",
                    "sector": "TECH",
                }
            ),
        ),
    )


def _risk() -> RiskRuleConfig:
    return make_risk_config(
        allowlist=(
            AllowlistEntry(
                instrument_id=INSTRUMENT_ID,
                symbol="AAPL",
                exchange="XNAS",
                currency="USD",
                asset_type=AssetType.EQUITY,
            ),
        )
    )


def _run(client: _Client, *, with_state: bool = False) -> dict[str, Any]:
    context = make_strategy_context()
    report = asyncio.run(
        run_gate4_rehearsal(
            client=client,
            account=ACCOUNT,
            symbol="AAPL",
            research=context.research,
            reference=_reference(),
            risk_config=_risk(),
            calendar=FakeMarketCalendar(),
            clock=lambda: NOW,
            strategy_state=context.strategy_state if with_state else None,
        )
    )
    text = report.to_json()
    assert "SENSITIVE" not in text
    return cast(dict[str, Any], json.loads(text))


@pytest.mark.integration
def test_rehearsal_proves_promotes_and_stops_before_submission() -> None:
    client = _Client()
    report = _run(client, with_state=True)
    assert report["status"] == "ok", report
    assert report["proofs"]["AAPL"] == {"session": "verified", "identity": "verified"}
    assert report["proofs"]["account_binding"]["binding"] == "request_bound"
    assert report["terminal"] == "APPROVAL_PENDING", report

    without_state = _run(_Client())
    assert without_state["terminal"] == "NO_TRADE"
    assert report["execution"] == "paper_not_submitted"
    assert report["read_only"] is True
    assert "search" in client.calls


@pytest.mark.integration
def test_identity_mismatch_blocks_promotion() -> None:
    report = _run(_Client(search_id="instrument-other-999"))
    assert report["status"] == "error"
    assert report["code"] == "target_not_promoted"
    assert report["proofs"]["AAPL"]["identity"] == ["provider_id_mismatch"]
    assert report["terminal"] is None


@pytest.mark.integration
def test_non_equity_holdings_block_promotion() -> None:
    report = _run(_Client(holdings=True))
    assert report["status"] == "error"
    assert report["code"] == "non_equity_holdings"


@pytest.mark.integration
def test_research_symbol_mismatch_is_refused() -> None:
    research = make_strategy_context().research.model_copy(update={"symbol": "MSFT"})
    report = asyncio.run(
        run_gate4_rehearsal(
            client=_Client(),
            account=ACCOUNT,
            symbol="AAPL",
            research=research,
            reference=_reference(),
            risk_config=_risk(),
            calendar=FakeMarketCalendar(),
            clock=lambda: NOW,
        )
    )
    assert report.code == "research_symbol_mismatch"


@pytest.mark.integration
def test_cli_fails_closed_on_missing_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    opened: list[bool] = []

    def never() -> AbstractAsyncContextManager[Any]:
        opened.append(True)
        raise AssertionError("gateway must not open before inputs validate")

    args = [
        "--env-file", str(tmp_path / "env"),
        "--secrets-dir", str(tmp_path),
        "--risk-config", str(tmp_path / "missing-risk.yaml"),
        "--instrument-reference", str(tmp_path / "ref.yaml"),
        "--research-packet", str(tmp_path / "r.json"),
        "--symbol", "AAPL",
    ]  # fmt: skip
    assert main(args, gateway_factory=never) == 2
    assert not opened
    out = json.loads(capsys.readouterr().out)
    assert out == {"command": "gate4_rehearsal", "status": "error", "code": "risk_config_file"}
