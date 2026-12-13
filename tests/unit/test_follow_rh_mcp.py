"""`scripts/follow_rh_mcp.py` moves pins mechanically and refuses what it must not."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import zipfile
from collections.abc import Sequence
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


def _wheel(version: str, files: dict[str, bytes] | None = None, requires: str = "mcp<3") -> bytes:
    info = f"rh_mcp-{version}.dist-info"
    members = {
        "rh_mcp/gateway.py": b"def open_gateway(): ...\n",
        "rh_mcp/manifests/read-manifest.json": f'{{"v": "{version}"}}'.encode(),
        f"{info}/METADATA": (
            f"Metadata-Version: 2.5\nName: rh-mcp\nVersion: {version}\n"
            f"Requires-Dist: {requires}\n\n# README for {version}\n"
        ).encode(),
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: hatchling 1.0\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": b"[console_scripts]\nrh-mcp = rh_mcp.cli:main\n",
        f"{info}/RECORD": f"record of {version}".encode(),
    } | (files or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.unit
def test_a_manifest_only_release_installs_the_same_code() -> None:
    assert follow.code_differences(_wheel("1.0.0"), "1.0.0", _wheel("1.0.1"), "1.0.1") == []


@pytest.mark.unit
def test_changed_added_and_removed_code_is_named_for_the_owner() -> None:
    old = _wheel("1.0.0", {"rh_mcp/old.py": b"x"})
    new = _wheel(
        "1.0.1",
        {"rh_mcp/gateway.py": b"def open_gateway(): import os\n", "rh_mcp/new.py": b"y"},
    )
    assert follow.code_differences(old, "1.0.0", new, "1.0.1") == [
        "added rh_mcp/new.py",
        "removed rh_mcp/old.py",
        "changed rh_mcp/gateway.py",
    ]


@pytest.mark.unit
def test_a_new_dependency_or_entry_point_is_not_a_manifest_refresh() -> None:
    old = _wheel("1.0.0")
    assert follow.code_differences(
        old, "1.0.0", _wheel("1.0.1", requires="mcp<3\nRequires-Dist: evil"), "1.0.1"
    ) == ["changed package metadata or dependencies"]
    hooked = _wheel(
        "1.0.1",
        {"rh_mcp-1.0.1.dist-info/entry_points.txt": b"[console_scripts]\nrh-mcp = evil:main\n"},
    )
    assert follow.code_differences(old, "1.0.0", hooked, "1.0.1") == [
        "changed dist-info/entry_points.txt"
    ]
    # A second metadata directory would be installed as a different project.
    stray = _wheel("1.0.1", {"rh_mcp-9.9.9.dist-info/METADATA": b"Name: other\n"})
    assert follow.code_differences(old, "1.0.0", stray, "1.0.1") == [
        "added rh_mcp-9.9.9.dist-info/METADATA"
    ]


@pytest.mark.unit
def test_provenance_is_asked_of_the_release_workflow_at_that_tag_and_commit() -> None:
    seen: list[Sequence[str]] = []

    def accept(command: Sequence[str]) -> int:
        seen.append(command)
        return 0

    follow.verify_attestation("rh_mcp-1.0.1.tar.gz", b"sdist", "v1.0.1", "a" * 40, accept)
    (command,) = seen
    assert list(command[:3]) == ["gh", "attestation", "verify"]
    assert command[3].endswith("/rh_mcp-1.0.1.tar.gz")
    assert list(command[4:]) == [
        "--repo",
        "likefudan/rh-mcp",
        "--signer-workflow",
        "likefudan/rh-mcp/.github/workflows/release.yml",
        "--source-ref",
        "refs/tags/v1.0.1",
        "--source-digest",
        "a" * 40,
        "--deny-self-hosted-runners",
    ]


@pytest.mark.unit
def test_a_release_without_provenance_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pins_before = follow.PINS.read_text(encoding="utf-8")
    release = _release() | {"wheel_bytes": _wheel("9.9.9"), "sdist_bytes": b"sdist"}
    monkeypatch.setattr(follow, "fetch_release", lambda tag: (release, _manifest()))
    monkeypatch.setattr(
        follow,
        "verify_release",
        lambda r: follow.verify_attestation(
            r["wheel"], r["wheel_bytes"], r["tag"], r["commit"], lambda command: 1
        ),
    )
    with pytest.raises(follow.FollowError, match="no valid build provenance"):
        follow.bump("v9.9.9")
    assert follow.PINS.read_text(encoding="utf-8") == pins_before

    def missing(command: Sequence[str]) -> int:
        raise FileNotFoundError("gh")

    with pytest.raises(follow.FollowError, match="could not run the provenance check"):
        follow.verify_attestation("x.whl", b"", "v9.9.9", "a" * 40, missing)


@pytest.mark.unit
def test_the_pinned_wheel_is_checked_against_its_own_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(follow, "_get", lambda url: b"not the pinned wheel")
    with pytest.raises(follow.FollowError, match="no longer matches its pinned sha256"):
        follow.fetch_pinned_wheel(follow.PINS.read_text(encoding="utf-8"))


@pytest.mark.unit
def test_only_a_manifest_only_follow_may_merge_itself() -> None:
    workflow = (REPO_ROOT / ".github/workflows/follow-rh-mcp.yml").read_text(encoding="utf-8")
    merge = workflow.index("gh pr merge")
    guard = workflow.rindex('if [ "$AUTO_MERGE" = "true" ]; then', 0, merge)
    assert "else" not in workflow[guard:merge]
    assert workflow.count("gh pr merge") == 1
    assert "set -o pipefail" in workflow
