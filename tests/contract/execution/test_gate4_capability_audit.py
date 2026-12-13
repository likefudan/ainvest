"""P06-T3 Gate 4 capability audit: no trading or mutation path is reachable.

Every capability the pinned manifest lists outside ainvest's read projection,
including all 23 denied mutating capabilities, every other denied capability
and all 11 approved non-trading mutations, must be unreachable from the
Gate 4 deployment: no named adapter method, refused by the private read path,
and never invoked by the Gate 4 rehearsal or the Paper promotion path.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest
from execution.robinhood.gateway_fakes import FakeGateway

from ainvest.execution.robinhood import pins
from ainvest.execution.robinhood.errors import GatewayReadError, GatewayReadErrorCode
from ainvest.execution.robinhood.read_client import RobinhoodReadClient
from ainvest.orchestrator import (
    daily_paper,
    daily_sources,
    gate4_rehearsal,
    paper_account,
    robinhood_promotion,
)

PROJECTION = frozenset(member.value for member in pins.ReadCapability)
DENIED_OTHER = (
    pins.DENIED_ALERT_MUTATIONS
    | pins.DENIED_SEC_CAPABILITIES
    | pins.DENIED_NON_MUTATING_CAPABILITIES
)
UNREACHABLE = pins.DENIED_TRADING_CAPABILITIES | DENIED_OTHER | pins.APPROVED_NON_TRADING_MUTATIONS


@pytest.mark.contract
def test_audit_classes_have_the_reviewed_sizes() -> None:
    # "Trading" here is every denied tool that mutates: since manifest
    # 2026.12.13 it also holds nine Legend chart writes beside the 14 order,
    # exercise and trade-approval tools. All of them stay unreachable.
    assert len(pins.DENIED_TRADING_CAPABILITIES) == 23
    assert len(pins.APPROVED_NON_TRADING_MUTATIONS) == 11
    assert len(DENIED_OTHER) == 35
    assert len(PROJECTION) == 11
    assert PROJECTION <= pins.MANIFEST_READ_CAPABILITIES
    assert PROJECTION.isdisjoint(UNREACHABLE)


@pytest.mark.contract
@pytest.mark.parametrize("capability", sorted(UNREACHABLE))
def test_no_adapter_method_names_an_unreachable_capability(capability: str) -> None:
    public = {
        name for name, _ in inspect.getmembers(RobinhoodReadClient) if not name.startswith("_")
    }
    assert not any(capability in name for name in public)
    assert not hasattr(RobinhoodReadClient, "invoke")
    assert not hasattr(RobinhoodReadClient, "call_tool")


@pytest.mark.contract
@pytest.mark.parametrize("capability", sorted(UNREACHABLE))
def test_private_read_path_refuses_unreachable_capability_names(capability: str) -> None:
    gateway = FakeGateway()
    client = RobinhoodReadClient(gateway)
    asyncio.run(client.verify_startup())
    with pytest.raises(GatewayReadError) as error:
        asyncio.run(client._read(capability, {}))  # type: ignore[arg-type]
    assert error.value.code is GatewayReadErrorCode.CAPABILITY_DENIED
    assert gateway.invocations == []


@pytest.mark.contract
@pytest.mark.parametrize(
    "module", [gate4_rehearsal, robinhood_promotion, daily_paper, daily_sources, paper_account]
)
def test_gate4_modules_reference_no_unreachable_capability(module: object) -> None:
    source = inspect.getsource(module)  # type: ignore[arg-type]
    for capability in UNREACHABLE:
        assert f'"{capability}"' not in source
        assert f"read_{capability}" not in source
    assert "write_port=None" in inspect.getsource(robinhood_promotion)


@pytest.mark.contract
@pytest.mark.parametrize("module", [daily_paper, daily_sources, paper_account])
def test_daily_paper_modules_have_no_write_path(module: object) -> None:
    """The scheduled run composes reads and PaperBroker only."""
    source = inspect.getsource(module)  # type: ignore[arg-type]
    for token in ("write_port=", "BrokerWritePort", "submit_order", "allow_mutations"):
        assert token not in source
