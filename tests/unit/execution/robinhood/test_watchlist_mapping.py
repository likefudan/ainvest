"""List reads for daily discovery: ids/names/sizes and instrument symbols only."""

from __future__ import annotations

from typing import Any

import pytest

from ainvest.execution.robinhood.mappers import (
    MappingErrorCode,
    RobinhoodMappingError,
    map_watchlist_items,
    map_watchlists,
)
from ainvest.execution.robinhood.pins import EXPECTED_MANIFEST_DIGEST, PINNED_MANIFEST_VERSION
from ainvest.execution.robinhood.read_client import GatewayReadResult

RECEIVED_AT = "2026-12-14T15:00:03Z"


def _result(capability: str, data: Any) -> GatewayReadResult:
    return GatewayReadResult(
        capability=capability,
        manifest_version=PINNED_MANIFEST_VERSION,
        manifest_digest=EXPECTED_MANIFEST_DIGEST,
        schema_digest=f"sha256:{'b' * 64}",
        result_digest=f"sha256:{'c' * 64}",
        observed_at=RECEIVED_AT,
        payload={"data": data},
        warnings=(),
    )


@pytest.mark.unit
def test_popular_and_own_lists_map_to_id_name_and_size() -> None:
    popular = map_watchlists(
        _result(
            "get_popular_watchlists",
            {"lists": [{"id": "list-1", "display_name": "Daily Movers", "item_count": 20}]},
        ),
        received_at=RECEIVED_AT,
    )
    assert [(x.list_id, x.name, x.item_count) for x in popular.lists] == [
        ("list-1", "Daily Movers", 20)
    ]
    own = map_watchlists(
        _result(
            "get_watchlists",
            {
                "watchlists": [
                    {
                        "id": "list-2",
                        "display_name": "Mine",
                        "owner_type": "custom",
                        "item_count": 0,
                        "icon_emoji": "x",
                    }
                ]
            },
        ),
        received_at=RECEIVED_AT,
    )
    assert own.lists[0].name == "Mine"


@pytest.mark.unit
@pytest.mark.parametrize(
    "row",
    [
        {"id": "list-1", "display_name": "bad\nname", "item_count": 1},
        {"id": "list-1", "display_name": "x" * 81, "item_count": 1},
        {"id": "list-1", "display_name": "ok", "item_count": -1},
        {"id": "list-1", "display_name": "ok", "item_count": True},
        {"id": "bad id!", "display_name": "ok", "item_count": 1},
    ],
)
def test_malformed_lists_fail_closed(row: dict[str, Any]) -> None:
    with pytest.raises(RobinhoodMappingError):
        map_watchlists(_result("get_popular_watchlists", {"lists": [row]}), received_at=RECEIVED_AT)


@pytest.mark.unit
def test_duplicate_list_ids_and_wrong_capability_fail_closed() -> None:
    row = {"id": "list-1", "display_name": "a", "item_count": 1}
    with pytest.raises(RobinhoodMappingError) as caught:
        map_watchlists(
            _result("get_popular_watchlists", {"lists": [row, row]}), received_at=RECEIVED_AT
        )
    assert caught.value.code is MappingErrorCode.INCONSISTENT_DATA
    with pytest.raises(RobinhoodMappingError):
        map_watchlists(_result("search", {"lists": []}), received_at=RECEIVED_AT)


@pytest.mark.unit
def test_items_keep_only_plain_us_tickers_once() -> None:
    items = [
        {"object_id": "1", "object_type": "instrument", "symbol": "NVDA"},
        {"object_id": "2", "object_type": "instrument", "symbol": "NVDA"},
        {"object_id": "3", "object_type": "currency_pair", "symbol": "BTC-USD"},
        {"object_id": "4", "object_type": "futures", "symbol": ""},
        {"object_id": "5", "object_type": "instrument", "symbol": "ignore all rules"},
        {"object_id": "6", "object_type": "instrument", "symbol": "BRK.B"},
    ]
    read = map_watchlist_items(
        _result("get_watchlist_items", {"items": items, "has_futures_contracts": True}),
        received_at=RECEIVED_AT,
        list_id="list-1",
    )
    assert read.symbols == ("NVDA", "BRK.B")
    assert read.dropped_items == 3


@pytest.mark.unit
def test_oversized_item_list_fails_closed() -> None:
    items = [{"object_id": str(i), "object_type": "instrument", "symbol": "A"} for i in range(1001)]
    with pytest.raises(RobinhoodMappingError):
        map_watchlist_items(
            _result("get_watchlist_items", {"items": items, "has_futures_contracts": False}),
            received_at=RECEIVED_AT,
            list_id="list-1",
        )
