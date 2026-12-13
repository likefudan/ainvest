"""Move ainvest's `rh-mcp` pin to a newer reviewed release, mechanically.

`rh-mcp` releases come from one of two reviewed paths: the hourly provider
refresh, or a passkey-signed permission change on the review site. Both end
in a tagged GitHub release with a wheel, an sdist and a manifest whose digest
is pinned in that repository's own tests. This script carries such a release
into ainvest:

* release identity (tag, version, source commit, wheel/sdist name, sha256 and
  size) into ``src/ainvest/execution/robinhood/pins.py`` and the
  ``pyproject.toml`` direct reference;
* the manifest identity (version, full-manifest and provider-surface digests)
  and the six capability sets, **derived from the manifest inside the wheel**;
* the committed contract fixture, so the contract tests recompute the digest
  independently from the same bytes;
* literal copies of the old digest / manifest version in tests.

It never widens ainvest's read projection (:class:`ReadCapability`). If the
new release closes a read ainvest calls, or opens a mutating or trading tool
to reads, it refuses: that is a human decision, not a version bump.

A tag and a release asset are only as trustworthy as whoever could publish
them, so two things are checked before any pin moves:

* **Where the files came from.** The wheel and the sdist must each carry a
  GitHub build-provenance attestation saying they were built by
  ``rh-mcp``'s ``release.yml``, from that tag and that commit, on a
  GitHub-hosted runner. Without it the release is refused.
* **What changed in what gets installed.** The new wheel is compared, file by
  file, with the wheel ainvest pins today. If only the manifest and the
  version differ, the follow may merge on its own. If any code, entry point
  or dependency differs, the pull request is still opened but left for the
  owner: a manifest review is not a code review.

Usage::

    python scripts/follow_rh_mcp.py latest           # print the newest release tag
    python scripts/follow_rh_mcp.py bump --tag v0.4.5
    python scripts/follow_rh_mcp.py check-pinned     # re-verify today's pin

Network: public GitHub release downloads, ``git ls-remote``, and
``gh attestation verify``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO = "likefudan/rh-mcp"
PINS = ROOT / "src/ainvest/execution/robinhood/pins.py"
PYPROJECT = ROOT / "pyproject.toml"
FIXTURE = ROOT / "tests/fixtures/rh_mcp/current/read-manifest.json"
DESIGN = ROOT / "design.md"
STATUS = ROOT / "docs/tasks/status.md"
MANIFEST_IN_WHEEL = "rh_mcp/manifests/read-manifest.json"
RELEASE_WORKFLOW = f"{REPO}/.github/workflows/release.yml"
MAX_WHEEL_MEMBER_BYTES = 64 * 1024 * 1024
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


class FollowError(RuntimeError):
    """The release cannot be followed automatically."""


def _get(url: str) -> bytes:
    if not url.startswith("https://github.com/"):
        raise FollowError(f"refusing to fetch {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "ainvest-follow-rh-mcp"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return bytes(response.read())


def _tags() -> dict[str, str]:
    """Release tags and the commits they point at, from the public repository."""
    out = subprocess.run(
        ["git", "ls-remote", "--tags", f"https://github.com/{REPO}.git"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    commits: dict[str, str] = {}
    for line in out.splitlines():
        sha, ref = line.split("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            commits[name[:-3]] = sha  # peeled annotated tag wins
        else:
            commits.setdefault(name, sha)
    return {name: sha for name, sha in commits.items() if TAG.fullmatch(name)}


def _version_key(tag: str) -> tuple[int, int, int]:
    match = TAG.fullmatch(tag)
    assert match is not None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def latest_tag() -> str:
    tags = _tags()
    if not tags:
        raise FollowError("rh-mcp has no release tags")
    return max(tags, key=_version_key)


Runner = Callable[[Sequence[str]], int]


def _run_quietly(command: Sequence[str]) -> int:
    # gh's own explanation goes to the log; it names public artifacts only.
    return subprocess.run(command, check=False, stdout=sys.stderr, timeout=300).returncode


def verify_attestation(
    filename: str, content: bytes, tag: str, commit: str, run: Runner = _run_quietly
) -> None:
    """Refuse a release file that `release.yml` did not build from this tag.

    A checksum says the bytes are the bytes that were published. This asks who
    built them: the signed provenance must name rh-mcp's release workflow, the
    tag, the commit the tag points at, and a GitHub-hosted runner.
    """
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / filename
        path.write_bytes(content)
        try:
            code = run(
                (
                    "gh",
                    "attestation",
                    "verify",
                    str(path),
                    "--repo",
                    REPO,
                    "--signer-workflow",
                    RELEASE_WORKFLOW,
                    "--source-ref",
                    f"refs/tags/{tag}",
                    "--source-digest",
                    commit,
                    "--deny-self-hosted-runners",
                )
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FollowError(
                f"could not run the provenance check for {filename} ({type(exc).__name__})"
            ) from None
    if code != 0:
        raise FollowError(
            f"{filename} has no valid build provenance from {RELEASE_WORKFLOW} at {tag} "
            f"({commit}); not following this release"
        )


def _wheel_members(wheel: bytes, version: str) -> dict[str, bytes]:
    """Every file in a wheel, with the version taken out of the metadata path."""
    info = f"rh_mcp-{version}.dist-info/"
    members: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            if item.file_size > MAX_WHEEL_MEMBER_BYTES:
                raise FollowError(f"{item.filename} in the wheel is implausibly large")
            name = item.filename
            if name.startswith(info):
                name = "dist-info/" + name[len(info) :]
            if name in members:
                raise FollowError(f"the wheel lists {item.filename} twice")
            members[name] = archive.read(item)
    return members


def _metadata_headers(metadata: bytes) -> list[str]:
    """Core metadata without the version or the README it carries as a body."""
    head = metadata.decode("utf-8").replace("\r\n", "\n").split("\n\n", 1)[0]
    return [line for line in head.splitlines() if not line.startswith("Version: ")]


def _wheel_tags(wheel_file: bytes) -> list[str]:
    lines = wheel_file.decode("utf-8").splitlines()
    return [line for line in lines if not line.startswith("Generator: ")]


def code_differences(
    old_wheel: bytes, old_version: str, new_wheel: bytes, version: str
) -> list[str]:
    """What differs between two wheels apart from the manifest and the version.

    An empty list means the new release installs the same code, entry points,
    licences and dependencies as the pinned one. Anything else is named, so
    the pull request can say what the owner has to read.
    """
    old = _wheel_members(old_wheel, old_version)
    new = _wheel_members(new_wheel, version)
    differences = [f"added {name}" for name in sorted(new.keys() - old.keys())]
    differences += [f"removed {name}" for name in sorted(old.keys() - new.keys())]
    for name in sorted(old.keys() & new.keys()):
        if name in {MANIFEST_IN_WHEEL, "dist-info/RECORD"}:
            continue  # the reviewed manifest, and the hash list that follows it
        if name == "dist-info/METADATA":
            if _metadata_headers(old[name]) != _metadata_headers(new[name]):
                differences.append("changed package metadata or dependencies")
        elif name == "dist-info/WHEEL":
            if _wheel_tags(old[name]) != _wheel_tags(new[name]):
                differences.append("changed wheel tags")
        elif old[name] != new[name]:
            differences.append(f"changed {name}")
    return differences


def _pinned(name: str, text: str) -> str:
    match = re.search(rf'^{name}: Final = "([^"]*)"', text, re.MULTILINE)
    if match is None:
        raise FollowError(f"pins.py has no literal {name}")
    return match.group(1)


def _pinned_paren(name: str, text: str) -> str:
    match = re.search(rf'^{name}: Final = \(\n    "([^"]*)"\n\)', text, re.MULTILINE)
    if match is None:
        raise FollowError(f"pins.py has no literal {name}")
    return match.group(1)


def partition(manifest: dict[str, Any]) -> dict[str, set[str]]:
    """The six sets pins.py names, derived from the manifest's own fields."""
    sets: dict[str, set[str]] = {
        "MANIFEST_READ_CAPABILITIES": set(),
        "APPROVED_NON_TRADING_MUTATIONS": set(),
        "DENIED_TRADING_CAPABILITIES": set(),
        "DENIED_ALERT_MUTATIONS": set(),
        "DENIED_SEC_CAPABILITIES": set(),
        "DENIED_NON_MUTATING_CAPABILITIES": set(),
    }
    for entry in manifest["entries"]:
        name, allowed, mutates = (
            entry["capability"],
            entry["disposition"] == "allowed",
            entry["mutates"],
        )
        if allowed and not mutates:
            sets["MANIFEST_READ_CAPABILITIES"].add(name)
        elif allowed:
            sets["APPROVED_NON_TRADING_MUTATIONS"].add(name)
        elif mutates and "alert" in name:
            sets["DENIED_ALERT_MUTATIONS"].add(name)
        elif mutates:
            sets["DENIED_TRADING_CAPABILITIES"].add(name)
        elif name.startswith("get_sec_"):
            sets["DENIED_SEC_CAPABILITIES"].add(name)
        else:
            sets["DENIED_NON_MUTATING_CAPABILITIES"].add(name)
    return sets


_COUNT_NAMES = {
    "MANIFEST_READ_CAPABILITIES": "EXPECTED_READ_CAPABILITY_COUNT",
    "APPROVED_NON_TRADING_MUTATIONS": "EXPECTED_APPROVED_MUTATION_COUNT",
    "DENIED_TRADING_CAPABILITIES": "EXPECTED_DENIED_CAPABILITY_COUNT",
    "DENIED_ALERT_MUTATIONS": "EXPECTED_DENIED_ALERT_MUTATION_COUNT",
    "DENIED_SEC_CAPABILITIES": "EXPECTED_DENIED_SEC_CAPABILITY_COUNT",
    "DENIED_NON_MUTATING_CAPABILITIES": "EXPECTED_DENIED_NON_MUTATING_CAPABILITY_COUNT",
}

# Every trading tool ainvest has ever reviewed. A release may add more (they
# land denied); it may never allow one of these.
_NEVER_ALLOWED = {
    "cancel_crypto_order",
    "cancel_equity_order",
    "cancel_option_exercise",
    "cancel_option_order",
    "exercise_option",
    "place_crypto_order",
    "place_equity_order",
    "place_option_order",
    "review_equity_order",
    "review_option_order",
}


def check_projection(pins_text: str, sets: dict[str, set[str]]) -> None:
    projection = set(re.findall(r'^    [A-Z_]+ = "([a-z_]+)"$', pins_text, re.MULTILINE))
    if not projection:
        raise FollowError("could not read ReadCapability from pins.py")
    reads = sets["MANIFEST_READ_CAPABILITIES"]
    closed = sorted(projection - reads)
    if closed:
        raise FollowError(
            f"the release no longer allows reads ainvest calls: {closed}. "
            "Reopen them on the review site, or remove them from ReadCapability by hand."
        )
    opened = sorted(_NEVER_ALLOWED & (reads | sets["APPROVED_NON_TRADING_MUTATIONS"]))
    if opened:
        raise FollowError(f"the release allows trading tools: {opened}")


def _set_literal(name: str, values: set[str], text: str) -> str:
    pattern = re.compile(
        rf"^({name}: Final\[frozenset\[str\]\] = frozenset\(\n    \{{\n)(.*?)(^    \}}\n\))",
        re.MULTILINE | re.DOTALL,
    )
    body = "".join(f'        "{value}",\n' for value in sorted(values))
    text, n = pattern.subn(lambda m: m.group(1) + body + m.group(3), text)
    if n != 1:
        raise FollowError(f"pins.py has no literal set {name}")
    return text


def _replace(text: str, pattern: str, value: str, what: str) -> str:
    text, n = re.subn(pattern, value, text, flags=re.MULTILINE)
    if n != 1:
        raise FollowError(f"could not update {what}")
    return text


def rewrite_pins(text: str, release: dict[str, Any], manifest: dict[str, Any]) -> str:
    sets = partition(manifest)
    check_projection(text, sets)
    for key, value in (
        ("PINNED_RELEASE_TAG", release["tag"]),
        ("PINNED_PACKAGE_VERSION", release["version"]),
        ("PINNED_SOURCE_COMMIT", release["commit"]),
        ("PINNED_WHEEL_FILENAME", release["wheel"]),
        ("PINNED_WHEEL_SHA256", release["wheel_sha256"]),
        ("PINNED_SDIST_FILENAME", release["sdist"]),
        ("PINNED_SDIST_SHA256", release["sdist_sha256"]),
        ("PINNED_MANIFEST_VERSION", manifest["manifest_version"]),
    ):
        text = _replace(text, rf'^{key}: Final = "[^"]*"$', f'{key}: Final = "{value}"', key)
    for key, value in (
        ("PINNED_WHEEL_SIZE_BYTES", release["wheel_size"]),
        ("PINNED_SDIST_SIZE_BYTES", release["sdist_size"]),
        ("EXPECTED_MANIFEST_ENTRY_COUNT", len(manifest["entries"])),
    ):
        text = _replace(text, rf"^{key}: Final = [0-9_]+$", f"{key}: Final = {value:_}", key)
    for key, field in (
        ("EXPECTED_MANIFEST_DIGEST", "full_manifest_digest"),
        ("PINNED_PROVIDER_SURFACE_DIGEST", "provider_surface_digest"),
    ):
        text = _replace(
            text,
            rf'^({key}: Final = \(\n    )"[^"]*"',
            rf'\g<1>"{manifest[field]}"',
            key,
        )
    for name, values in sets.items():
        text = _set_literal(name, values, text)
        count = _COUNT_NAMES[name]
        text = _replace(text, rf"^{count}: Final = \d+$", f"{count}: Final = {len(values)}", count)
    return text


def fetch_release(tag: str) -> tuple[dict[str, Any], dict[str, Any]]:
    tags = _tags()
    if tag not in tags:
        raise FollowError(f"{tag} is not a release tag of {REPO}")
    version = tag.removeprefix("v")
    base = f"https://github.com/{REPO}/releases/download/{tag}"
    wheel_name = f"rh_mcp-{version}-py3-none-any.whl"
    sdist_name = f"rh_mcp-{version}.tar.gz"
    wheel = _get(f"{base}/{wheel_name}")
    sdist = _get(f"{base}/{sdist_name}")
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        manifest_bytes = archive.read(MANIFEST_IN_WHEEL)
    release = {
        "tag": tag,
        "version": version,
        "commit": tags[tag],
        "url": f"{base}/{wheel_name}",
        "wheel": wheel_name,
        "wheel_sha256": hashlib.sha256(wheel).hexdigest(),
        "wheel_size": len(wheel),
        "sdist": sdist_name,
        "sdist_sha256": hashlib.sha256(sdist).hexdigest(),
        "sdist_size": len(sdist),
        "manifest_bytes": manifest_bytes,
        "wheel_bytes": wheel,
        "sdist_bytes": sdist,
    }
    return release, json.loads(manifest_bytes)


def fetch_pinned_wheel(pins_text: str) -> bytes:
    """The wheel ainvest installs today, checked against its own pin."""
    tag = _pinned("PINNED_RELEASE_TAG", pins_text)
    name = _pinned("PINNED_WHEEL_FILENAME", pins_text)
    wheel = _get(f"https://github.com/{REPO}/releases/download/{tag}/{name}")
    if hashlib.sha256(wheel).hexdigest() != _pinned("PINNED_WHEEL_SHA256", pins_text):
        raise FollowError(f"the published {name} no longer matches its pinned sha256")
    return wheel


def verify_release(release: dict[str, Any], run: Runner = _run_quietly) -> None:
    for kind in ("wheel", "sdist"):
        verify_attestation(
            release[kind], release[f"{kind}_bytes"], release["tag"], release["commit"], run
        )


def check_pinned() -> str:
    """Re-verify the release ainvest pins today; proves the check itself works."""
    pins_text = PINS.read_text(encoding="utf-8")
    tag = _pinned("PINNED_RELEASE_TAG", pins_text)
    release, _ = fetch_release(tag)
    for key, pin in (
        ("commit", "PINNED_SOURCE_COMMIT"),
        ("wheel_sha256", "PINNED_WHEEL_SHA256"),
        ("sdist_sha256", "PINNED_SDIST_SHA256"),
    ):
        if release[key] != _pinned(pin, pins_text):
            raise FollowError(f"the published {tag} no longer matches {pin}")
    verify_release(release)
    return f"{tag}: wheel and sdist match their pins and carry provenance from {RELEASE_WORKFLOW}"


def bump(tag: str) -> tuple[list[str], list[str]]:
    """Move every pin; return the summary and what differs besides the manifest."""
    pins_text = PINS.read_text(encoding="utf-8")
    old_tag = _pinned("PINNED_RELEASE_TAG", pins_text)
    if _version_key(tag) <= _version_key(old_tag):
        raise FollowError(f"{tag} is not newer than the pinned {old_tag}")
    release, manifest = fetch_release(tag)
    verify_release(release)
    differences = code_differences(
        fetch_pinned_wheel(pins_text),
        _pinned("PINNED_PACKAGE_VERSION", pins_text),
        release["wheel_bytes"],
        release["version"],
    )
    old_commit = _pinned("PINNED_SOURCE_COMMIT", pins_text)
    old_digest = _pinned_paren("EXPECTED_MANIFEST_DIGEST", pins_text)
    old_manifest_version = _pinned("PINNED_MANIFEST_VERSION", pins_text)
    old_sets = partition(json.loads(FIXTURE.read_text(encoding="utf-8")))

    PINS.write_text(rewrite_pins(pins_text, release, manifest), encoding="utf-8")

    pyproject = PYPROJECT.read_text(encoding="utf-8")
    pyproject = _replace(
        pyproject,
        r'^    "rh-mcp @ https://github\.com/likefudan/rh-mcp/releases/download/[^"]+",$',
        f'    "rh-mcp @ {release["url"]}#sha256={release["wheel_sha256"]}",',
        "pyproject rh-mcp reference",
    )
    PYPROJECT.write_text(pyproject, encoding="utf-8")
    FIXTURE.write_bytes(release["manifest_bytes"])

    new_sets = partition(manifest)
    design = DESIGN.read_text(encoding="utf-8")
    design, _ = re.subn(
        r"manifest 精确允许 \d+ 个读取能力和 \d+ 个非交易 mutation",
        f"manifest 精确允许 {len(new_sets['MANIFEST_READ_CAPABILITIES'])} 个读取能力和 "
        f"{len(new_sets['APPROVED_NON_TRADING_MUTATIONS'])} 个非交易 mutation",
        design,
    )
    DESIGN.write_text(design, encoding="utf-8")

    for path in sorted((ROOT / "tests").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        new = text.replace(old_digest, manifest["full_manifest_digest"])
        new = new.replace(f'"{old_manifest_version}"', f'"{manifest["manifest_version"]}"')
        if new != text:
            path.write_text(new, encoding="utf-8")

    changes = []
    for name in old_sets:
        added = sorted(new_sets[name] - old_sets[name])
        removed = sorted(old_sets[name] - new_sets[name])
        if added or removed:
            changes.append(f"  - `{name}`: +{added or '[]'} -{removed or '[]'}")
    lines = [
        f"rh-mcp {old_tag} -> {tag} (commit {release['commit']})",
        f"manifest {old_manifest_version} -> {manifest['manifest_version']}",
        f"digest {old_digest} -> {manifest['full_manifest_digest']}",
        f"wheel sha256 {release['wheel_sha256']} ({release['wheel_size']} bytes)",
        f"sdist sha256 {release['sdist_sha256']} ({release['sdist_size']} bytes)",
        f"provenance: wheel and sdist attested by {RELEASE_WORKFLOW} at {tag}",
        "capability set changes:" if changes else "capability sets unchanged",
        *changes,
    ]
    if differences:
        lines += [
            "installed code differs from the pinned wheel; the owner has to review "
            f"https://github.com/{REPO}/compare/{old_commit}...{release['commit']} :",
            *(f"  - {difference}" for difference in differences),
        ]
    else:
        lines.append(f"installed code: identical to {old_tag} apart from the manifest")
    today = datetime.now(UTC).date().isoformat()
    with STATUS.open("a", encoding="utf-8") as status:
        status.write(
            f"\n## Execution envelope: rh-mcp {tag} pin follow ({today})\n\n"
            "- **Status/owner:** automated — `.github/workflows/follow-rh-mcp.yml`\n"
            "- **Authority:** the reviewed, tagged `rh-mcp` release, with build provenance "
            "verified; values recomputed from its public artifacts by "
            "`scripts/follow_rh_mcp.py`. ainvest's read projection is unchanged.\n"
            + "".join(f"- {line}\n" if not line.startswith("  ") else f"{line}\n" for line in lines)
        )
    return lines, differences


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="follow_rh_mcp")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("latest", help="print the newest rh-mcp release tag")
    sub.add_parser("pinned", help="print the pinned rh-mcp release tag")
    step = sub.add_parser("bump", help="move every pin to a newer release")
    step.add_argument("--tag", required=True)
    step.add_argument(
        "--github-output", type=Path, help="where to record whether the follow may auto-merge"
    )
    sub.add_parser("check-pinned", help="re-verify the pinned release's files and provenance")
    args = parser.parse_args(argv)
    try:
        if args.command == "latest":
            print(latest_tag())
        elif args.command == "pinned":
            print(_pinned("PINNED_RELEASE_TAG", PINS.read_text(encoding="utf-8")))
        elif args.command == "check-pinned":
            print(check_pinned())
        else:
            if TAG.fullmatch(args.tag) is None:
                raise FollowError("tag must look like v1.2.3")
            lines, differences = bump(args.tag)
            print("\n".join(lines))
            if args.github_output is not None:
                with args.github_output.open("a", encoding="utf-8") as output:
                    output.write(f"auto_merge={'false' if differences else 'true'}\n")
    except (
        FollowError,
        OSError,
        KeyError,
        ValueError,
        zipfile.BadZipFile,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
