"""Request-bound Agentic-account binding (P06-T2 Part 2 input)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import pytest
from pydantic import SecretStr

from ainvest.execution.robinhood.account_binding import (
    AccountBindingError,
    AccountBindingFailure,
    check_agentic_account,
    read_request_bound_snapshot,
)
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.read_client import GatewayReadResult

ACCOUNT = SecretStr("SENSITIVE-1234")
ROW: dict[str, Any] = {
    "account_number": "SENSITIVE-1234",
    "type": "cash",
    "brokerage_account_type": "individual",
    "is_default": True,
    "agentic_allowed": True,
    "state": "active",
    "deactivated": False,
    "permanently_deactivated": False,
}
OTHER_ROW: dict[str, Any] = {**ROW, "account_number": "OTHER-9", "agentic_allowed": False}


def _result(
    capability: str,
    payload: Mapping[str, Any],
    *,
    digest: str = "a",
    manifest: str = EXPECTED_MANIFEST_DIGEST,
) -> GatewayReadResult:
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=manifest,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=f"sha256:{digest * 64}",
        observed_at="2026-08-10T15:00:00Z",
        payload=payload,
        warnings=(),
    )


def _accounts(*rows: Mapping[str, Any], digest: str = "a") -> GatewayReadResult:
    return _result("get_accounts", {"data": {"accounts": [dict(r) for r in rows]}}, digest=digest)


class _Client:
    def __init__(
        self,
        *,
        before: GatewayReadResult | None = None,
        after: GatewayReadResult | None = None,
        manifest: str = EXPECTED_MANIFEST_DIGEST,
        wrong_capability: bool = False,
    ) -> None:
        self.accounts = [before or _accounts(ROW, OTHER_ROW), after or _accounts(ROW, digest="e")]
        self.manifest = manifest
        self.wrong_capability = wrong_capability
        self.calls: list[tuple[str, Mapping[str, Any] | None]] = []

    async def read_accounts(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.calls.append(("get_accounts", arguments))
        return self.accounts.pop(0)

    async def read_portfolio(self, arguments: Mapping[str, Any] | None = None) -> GatewayReadResult:
        self.calls.append(("get_portfolio", arguments))
        name = "get_equity_orders" if self.wrong_capability else "get_portfolio"
        return _result(name, {"data": {}}, digest="c", manifest=self.manifest)

    async def read_equity_positions(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append(("get_equity_positions", arguments))
        return _result("get_equity_positions", {"data": {}}, digest="d")

    async def read_equity_orders(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult:
        self.calls.append(("get_equity_orders", arguments))
        return _result("get_equity_orders", {"data": {}}, digest="f")


@pytest.mark.unit
def test_bound_snapshot_issues_reads_with_bound_account_and_records_digests() -> None:
    client = _Client()
    snapshot = asyncio.run(read_request_bound_snapshot(client, account=ACCOUNT))

    assert [name for name, _ in client.calls] == [
        "get_accounts",
        "get_portfolio",
        "get_equity_positions",
        "get_equity_orders",
        "get_accounts",
    ]
    for name, arguments in client.calls:
        if name != "get_accounts":
            assert arguments == {"account_number": "SENSITIVE-1234"}
    proof = snapshot.proof
    assert proof.binding == "request_bound"
    assert proof.manifest_digest == EXPECTED_MANIFEST_DIGEST
    assert proof.accounts_before_digest == f"sha256:{'a' * 64}"
    assert proof.accounts_after_digest == f"sha256:{'e' * 64}"
    assert [read.capability for read in proof.bound_reads] == [
        "get_portfolio",
        "get_equity_positions",
        "get_equity_orders",
    ]
    # The account value never appears in the proof or in reprs.
    assert "SENSITIVE" not in proof.model_dump_json()
    assert "SENSITIVE" not in repr(snapshot)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ((OTHER_ROW,), AccountBindingFailure.NO_AGENTIC_ACCOUNT),
        (
            (ROW, {**ROW, "account_number": "SECOND-1"}),
            AccountBindingFailure.AMBIGUOUS_AGENTIC_ACCOUNT,
        ),
        (({**ROW, "account_number": "SOMEONE-ELSE"},), AccountBindingFailure.ACCOUNT_MISMATCH),
        (({**ROW, "state": "deactivated"},), AccountBindingFailure.ACCOUNT_INACTIVE),
        (({**ROW, "deactivated": True},), AccountBindingFailure.ACCOUNT_INACTIVE),
        (({**ROW, "permanently_deactivated": True},), AccountBindingFailure.ACCOUNT_INACTIVE),
        (({**ROW, "agentic_allowed": "yes"},), AccountBindingFailure.ACCOUNTS_INVALID),
        (({**ROW, "account_number": ""},), AccountBindingFailure.ACCOUNTS_INVALID),
        (("not-a-row",), AccountBindingFailure.ACCOUNTS_INVALID),
    ],
)
def test_account_check_fails_closed(rows: tuple[Any, ...], expected: AccountBindingFailure) -> None:
    result = _result("get_accounts", {"data": {"accounts": list(deepcopy(rows))}})
    with pytest.raises(AccountBindingError) as error:
        check_agentic_account(result, ACCOUNT)
    assert error.value.code is expected
    assert "SENSITIVE" not in repr(error.value) and "SENSITIVE" not in str(error.value)


@pytest.mark.unit
def test_account_check_rejects_malformed_results() -> None:
    for result in (
        _result("get_portfolio", {"data": {"accounts": [ROW]}}),
        _result("get_accounts", {"data": {"accounts": "x"}}),
        _result("get_accounts", {"data": {"accounts": [ROW] * 65}}),
        _result("get_accounts", {}),
    ):
        with pytest.raises(AccountBindingError) as error:
            check_agentic_account(result, ACCOUNT)
        assert error.value.code is AccountBindingFailure.ACCOUNTS_INVALID


@pytest.mark.unit
def test_mismatch_before_reads_issues_no_account_scoped_read() -> None:
    client = _Client(before=_accounts({**ROW, "account_number": "SOMEONE-ELSE"}))
    with pytest.raises(AccountBindingError) as error:
        asyncio.run(read_request_bound_snapshot(client, account=ACCOUNT))
    assert error.value.code is AccountBindingFailure.ACCOUNT_MISMATCH
    assert [name for name, _ in client.calls] == ["get_accounts"]


@pytest.mark.unit
def test_binding_change_during_snapshot_fails_closed() -> None:
    client = _Client(after=_accounts({**ROW, "state": "deactivated"}))
    with pytest.raises(AccountBindingError) as error:
        asyncio.run(read_request_bound_snapshot(client, account=ACCOUNT))
    assert error.value.code is AccountBindingFailure.BINDING_CHANGED


@pytest.mark.unit
def test_manifest_drift_or_wrong_capability_fails_closed() -> None:
    drift = _Client(manifest=f"sha256:{'9' * 64}")
    with pytest.raises(AccountBindingError) as error:
        asyncio.run(read_request_bound_snapshot(drift, account=ACCOUNT))
    assert error.value.code is AccountBindingFailure.EVIDENCE_MISMATCH

    wrong = _Client(wrong_capability=True)
    with pytest.raises(AccountBindingError) as error:
        asyncio.run(read_request_bound_snapshot(wrong, account=ACCOUNT))
    assert error.value.code is AccountBindingFailure.READ_INVALID
