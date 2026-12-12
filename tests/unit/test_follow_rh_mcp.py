"""`scripts/follow_rh_mcp.py` moves pins mechanically and refuses what it must not."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests/fixtures/rh_mcp/current/read-manifest.json"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "follow_rh_mcp", REPO_ROOT / "scripts" / "follow_rh_mcp.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


follow = _load()


def _release(version: str = "9.9.9") -> dict[str, Any]:
    return {
        "tag": f"v{version}",
        "version": version,
        "commit": "a" * 40,
        "url": "https://example.invalid",
        "wheel": f"rh_mcp-{version}-py3-none-any.whl",
        "wheel_sha256": "b" * 64,
        "wheel_size": 1_234_567,
        "sdist": f"rh_mcp-{version}.tar.gz",
        "sdist_sha256": "c" * 64,
        "sdist_size": 7_654_321,
    }


def _manifest(**dispositions: str) -> dict[str, Any]:
    manifest: dict[str, Any] = copy.deepcopy(json.loads(FIXTURE.read_text(encoding="utf-8")))
    for entry in manifest["entries"]:
        if entry["capability"] in dispositions:
            entry["disposition"] = dispositions[entry["capability"]]
    manifest["manifest_version"] = "2099.01.01"
    manifest["full_manifest_digest"] = "sha256:" + hashlib.sha256(b"x").hexdigest()
    return manifest


@pytest.mark.unit
def test_the_current_release_rewrites_to_the_committed_pins() -> None:
    """Fed the fixture's own manifest, the derivation reproduces pins.py's sets."""
    pins_text = follow.PINS.read_text(encoding="utf-8")
    sets = follow.partition(json.loads(FIXTURE.read_text(encoding="utf-8")))
    for name, values in sets.items():
        assert follow._set_literal(name, values, pins_text) == pins_text


@pytest.mark.unit
def test_a_web_opened_tool_moves_between_sets() -> None:
    pins_text = follow.PINS.read_text(encoding="utf-8")
    new = follow.rewrite_pins(pins_text, _release(), _manifest(get_alerts="allowed"))
    namespace: dict[str, Any] = {}
    exec(compile(new, "<rewritten pins>", "exec"), namespace)
    assert "get_alerts" in namespace["MANIFEST_READ_CAPABILITIES"]
    assert "get_alerts" not in namespace["DENIED_NON_MUTATING_CAPABILITIES"]
    assert namespace["EXPECTED_READ_CAPABILITY_COUNT"] == 36
    assert namespace["PINNED_RELEASE_TAG"] == "v9.9.9"
    assert namespace["PINNED_WHEEL_SIZE_BYTES"] == 1_234_567
    assert namespace["PINNED_MANIFEST_VERSION"] == "2099.01.01"
    assert namespace["EXPECTED_MANIFEST_DIGEST"].startswith("sha256:2d711642")
    assert {c.value for c in namespace["ReadCapability"]} <= namespace["MANIFEST_READ_CAPABILITIES"]


@pytest.mark.unit
def test_closing_a_projected_read_is_refused() -> None:
    pins_text = follow.PINS.read_text(encoding="utf-8")
    with pytest.raises(follow.FollowError, match="get_equity_quotes"):
        follow.rewrite_pins(pins_text, _release(), _manifest(get_equity_quotes="denied"))


@pytest.mark.unit
def test_allowing_a_trading_tool_is_refused() -> None:
    pins_text = follow.PINS.read_text(encoding="utf-8")
    with pytest.raises(follow.FollowError, match="trading"):
        follow.rewrite_pins(pins_text, _release(), _manifest(place_equity_order="allowed"))
