"""Request-bound Agentic-account binding for Paper promotion (P06-T2 Part 2).

The pinned ``get_portfolio``, ``get_equity_positions`` and ``get_equity_orders``
results do not echo the account they describe, so binding cannot be read from
the results themselves. The owner accepted (2026-12-12) *request-bound*
evidence instead:

1. a fresh ``get_accounts`` shows exactly one Agentic account, it is active and
   not deactivated, and its number equals the provisioned binding (compared in
   constant time);
2. each account-scoped read is issued with exactly that number;
3. a second ``get_accounts`` after those reads still shows the same single
   active Agentic account, so the binding held across the whole snapshot;
4. every read in the snapshot carries the same pinned manifest digest.

The account number never appears in a proof, a log, ``repr`` or an error: the
proof records only result digests. Any doubt fails closed with a stable code.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Literal, Protocol

from pydantic import Field, SecretStr

from ainvest.execution.robinhood.read_client import GatewayReadResult
from ainvest.execution.robinhood.read_models import Digest
from ainvest.schemas.common import SCHEMA_VERSION_V1, DomainModel, SchemaVersion

_MAX_ACCOUNTS: Final = 64
BOUND_CAPABILITIES: Final = ("get_portfolio", "get_equity_positions", "get_equity_orders")


class AccountBindingFailure(StrEnum):
    """Stable, value-free reasons a snapshot could not be bound."""

    ACCOUNTS_INVALID = "accounts_invalid"
    NO_AGENTIC_ACCOUNT = "no_agentic_account"
    AMBIGUOUS_AGENTIC_ACCOUNT = "ambiguous_agentic_account"
    ACCOUNT_INACTIVE = "account_inactive"
    ACCOUNT_MISMATCH = "account_mismatch"
    BINDING_CHANGED = "binding_changed"
    READ_INVALID = "read_invalid"
    EVIDENCE_MISMATCH = "evidence_mismatch"


class AccountBindingError(Exception):
    def __init__(self, code: AccountBindingFailure) -> None:
        self.code = code
        super().__init__(code.value)

    def __repr__(self) -> str:
        return f"AccountBindingError(code={self.code.value!r})"


class BoundRead(DomainModel):
    capability: Literal["get_portfolio", "get_equity_positions", "get_equity_orders"]
    result_digest: Digest


class AccountBindingProof(DomainModel):
    """Digest-only evidence that account-scoped reads came from the bound account."""

    schema_version: SchemaVersion = SCHEMA_VERSION_V1
    proof_version: Literal["robinhood-request-bound-account.v1"] = (
        "robinhood-request-bound-account.v1"
    )
    binding: Literal["request_bound"] = "request_bound"
    manifest_digest: Digest
    accounts_before_digest: Digest
    accounts_after_digest: Digest
    bound_reads: tuple[BoundRead, ...] = Field(min_length=len(BOUND_CAPABILITIES))


@dataclass(frozen=True, repr=False)
class BoundAccountSnapshot:
    """Raw account-scoped results plus their binding proof (no account value)."""

    portfolio: GatewayReadResult
    positions: GatewayReadResult
    orders: GatewayReadResult
    proof: AccountBindingProof

    def __repr__(self) -> str:
        return "BoundAccountSnapshot(<redacted>)"


class AccountReadPort(Protocol):
    async def read_accounts(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_portfolio(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_positions(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...

    async def read_equity_orders(
        self, arguments: Mapping[str, Any] | None = None
    ) -> GatewayReadResult: ...


def check_agentic_account(result: GatewayReadResult, account: SecretStr) -> None:
    """Raise unless ``result`` shows ``account`` as the single active Agentic account."""

    if result.capability != "get_accounts":
        raise AccountBindingError(AccountBindingFailure.ACCOUNTS_INVALID)
    data = result.payload.get("data") if isinstance(result.payload, Mapping) else None
    rows = data.get("accounts") if isinstance(data, Mapping) else None
    if not isinstance(rows, list) or len(rows) > _MAX_ACCOUNTS:
        raise AccountBindingError(AccountBindingFailure.ACCOUNTS_INVALID)
    agentic: list[Mapping[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("agentic_allowed"), bool):
            raise AccountBindingError(AccountBindingFailure.ACCOUNTS_INVALID)
        if row["agentic_allowed"]:
            agentic.append(row)
    if not agentic:
        raise AccountBindingError(AccountBindingFailure.NO_AGENTIC_ACCOUNT)
    if len(agentic) > 1:
        raise AccountBindingError(AccountBindingFailure.AMBIGUOUS_AGENTIC_ACCOUNT)
    (row,) = agentic
    value = row.get("account_number")
    if not isinstance(value, str) or not value:
        raise AccountBindingError(AccountBindingFailure.ACCOUNTS_INVALID)
    if not hmac.compare_digest(value.encode("utf-8"), account.get_secret_value().encode("utf-8")):
        raise AccountBindingError(AccountBindingFailure.ACCOUNT_MISMATCH)
    if (
        row.get("state") != "active"
        or row.get("deactivated") is not False
        or row.get("permanently_deactivated") is not False
    ):
        raise AccountBindingError(AccountBindingFailure.ACCOUNT_INACTIVE)


def _expect(result: GatewayReadResult, capability: str) -> GatewayReadResult:
    if result.capability != capability:
        raise AccountBindingError(AccountBindingFailure.READ_INVALID)
    return result


async def read_request_bound_snapshot(
    client: AccountReadPort, *, account: SecretStr
) -> BoundAccountSnapshot:
    """Read portfolio, positions and orders bracketed by two account checks."""

    before = await client.read_accounts()
    check_agentic_account(before, account)

    arguments = {"account_number": account.get_secret_value()}
    portfolio = _expect(await client.read_portfolio(arguments), "get_portfolio")
    positions = _expect(await client.read_equity_positions(arguments), "get_equity_positions")
    orders = _expect(await client.read_equity_orders(arguments), "get_equity_orders")

    after = await client.read_accounts()
    try:
        check_agentic_account(after, account)
    except AccountBindingError:
        raise AccountBindingError(AccountBindingFailure.BINDING_CHANGED) from None

    reads = (portfolio, positions, orders)
    manifests = {before.manifest_digest, after.manifest_digest} | {
        read.manifest_digest for read in reads
    }
    if len(manifests) != 1:
        raise AccountBindingError(AccountBindingFailure.EVIDENCE_MISMATCH)

    proof = AccountBindingProof(
        manifest_digest=before.manifest_digest,
        accounts_before_digest=before.result_digest,
        accounts_after_digest=after.result_digest,
        bound_reads=tuple(
            BoundRead.model_validate(
                {"capability": read.capability, "result_digest": read.result_digest}
            )
            for read in reads
        ),
    )
    return BoundAccountSnapshot(
        portfolio=portfolio, positions=positions, orders=orders, proof=proof
    )


__all__ = [
    "BOUND_CAPABILITIES",
    "AccountBindingError",
    "AccountBindingFailure",
    "AccountBindingProof",
    "AccountReadPort",
    "BoundAccountSnapshot",
    "BoundRead",
    "check_agentic_account",
    "read_request_bound_snapshot",
]
