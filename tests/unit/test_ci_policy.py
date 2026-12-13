"""Regression tests for security-critical CI workflow policy."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DEPENDABOT_CONFIG = REPO_ROOT / ".github" / "dependabot.yml"
ACTION_REF = re.compile(r"^\s*uses:\s+\S+@([0-9a-f]{40})(?:\s+#.*)?$", re.MULTILINE)


@pytest.mark.unit
def test_ci_actions_are_pinned_to_commit_shas() -> None:
    """Mutable action tags cannot silently change merge-gate behavior."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    uses_lines = [line for line in workflow.splitlines() if line.lstrip().startswith("uses:")]

    assert uses_lines
    assert len(ACTION_REF.findall(workflow)) == len(uses_lines)


@pytest.mark.unit
def test_ci_secret_scan_has_pull_request_read_permission() -> None:
    """Gitleaks can read PR metadata without write privileges."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")

    assert "contents: read" in workflow
    assert "pull-requests: read" in workflow


@pytest.mark.unit
def test_ci_uses_least_privilege_permissions() -> None:
    """Only CodeQL receives the one write permission needed to upload findings."""
    config = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))

    assert config["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in config["jobs"]["verify"]
    assert "permissions" not in config["jobs"]["secret-scan"]
    assert "permissions" not in config["jobs"]["dependency-audit"]
    assert config["jobs"]["sast"]["permissions"] == {
        "contents": "read",
        "security-events": "write",
    }


@pytest.mark.unit
def test_ci_runs_one_pinned_python_codeql_analysis() -> None:
    """The SAST gate is present, immutable, and scoped to the Python codebase."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    config = yaml.safe_load(workflow)
    steps = config["jobs"]["sast"]["steps"]
    init_steps = [
        step for step in steps if str(step.get("uses", "")).startswith("github/codeql-action/init@")
    ]
    analyze_steps = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("github/codeql-action/analyze@")
    ]

    assert len(init_steps) == 1
    assert len(analyze_steps) == 1
    assert init_steps[0]["with"] == {"languages": "python"}
    assert re.fullmatch(r"github/codeql-action/init@[0-9a-f]{40}", init_steps[0]["uses"])
    assert re.fullmatch(r"github/codeql-action/analyze@[0-9a-f]{40}", analyze_steps[0]["uses"])
    assert (
        init_steps[0]["uses"].split("@", maxsplit=1)[1]
        == analyze_steps[0]["uses"].split("@", maxsplit=1)[1]
    )


@pytest.mark.unit
def test_ci_security_scanners_are_not_duplicated() -> None:
    """One gate owns each scanner so duplicate findings do not obscure failures."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")

    assert workflow.count("gitleaks/gitleaks-action@") == 1
    assert workflow.count("github/codeql-action/init@") == 1
    assert workflow.count("github/codeql-action/analyze@") == 1


@pytest.mark.unit
def test_ci_audits_all_dependency_profiles_through_wrapper() -> None:
    """CI uses the canonical all-profile dependency audit."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    dev_script = (REPO_ROOT / "scripts" / "dev").read_text(encoding="utf-8")

    assert "./scripts/dev audit" in workflow
    assert "--all-extras" in dev_script
    assert "--all-groups" in dev_script
    assert "python-version-file" not in workflow


@pytest.mark.unit
def test_setup_uv_preserves_cache_pruning() -> None:
    """setup-uv major upgrades must not silently disable cache pruning."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    setup_uv_steps = workflow.count("uses: astral-sh/setup-uv@")

    assert setup_uv_steps > 0
    assert workflow.count("prune-cache: true") == setup_uv_steps


@pytest.mark.unit
def test_dependabot_groups_github_action_updates() -> None:
    """A weekly Actions refresh should produce one reviewable PR."""
    config = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    actions_update = next(
        update for update in config["updates"] if update["package-ecosystem"] == "github-actions"
    )

    assert actions_update["groups"]["github-actions"]["patterns"] == ["*"]


@pytest.mark.unit
def test_dependabot_requires_deliberate_uv_major_upgrades() -> None:
    """Routine uv updates include minor/patch releases but exclude majors."""
    config = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    uv_update = next(update for update in config["updates"] if update["package-ecosystem"] == "uv")

    assert uv_update["allow"] == [
        {
            "dependency-name": "*",
            "update-types": [
                "version-update:semver-minor",
                "version-update:semver-patch",
            ],
        }
    ]


@pytest.mark.unit
def test_dependabot_never_rewrites_declared_uv_constraints() -> None:
    """`update-types` alone let PR #93 rewrite `<2,>=1` into `>=2.22.0,<3`.

    Only `versioning-strategy: lockfile-only` keeps Dependabot out of
    `pyproject.toml`; the exact string is the wire contract with GitHub.
    """
    config = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    uv_update = next(update for update in config["updates"] if update["package-ecosystem"] == "uv")

    assert uv_update["versioning-strategy"] == "lockfile-only"


@pytest.mark.unit
def test_dependabot_omits_versioning_strategy_where_unsupported() -> None:
    """GitHub does not support `versioning-strategy` for `github-actions`."""
    config = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    supported = {"bundler", "cargo", "composer", "helm", "mix", "npm", "pip", "pub", "uv"}

    for update in config["updates"]:
        if update["package-ecosystem"] not in supported:
            assert "versioning-strategy" not in update


LIVE_CHECK_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "research-live-check.yml"


@pytest.mark.unit
def test_live_check_is_manual_main_only_and_environment_gated() -> None:
    """The only workflow holding a real AI key runs on demand, on main, after approval."""
    text = LIVE_CHECK_WORKFLOW.read_text(encoding="utf-8")
    config = yaml.safe_load(text)
    # PyYAML parses the bare `on` key as boolean True.
    assert set(config[True]) == {"workflow_dispatch"}
    assert config["permissions"] == {"contents": "read"}
    assert config[True]["workflow_dispatch"]["inputs"]["request_id"]["required"] is True
    job = config["jobs"]["live-check"]
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    names = [step.get("name") for step in job["steps"]]
    # The passkey approval is verified before the key-bearing step can run.
    assert names.index("Verify the owner's passkey approval") < names.index(
        "Run budget-capped Claude research check"
    )
    assert job["environment"] == "research-ai"
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["timeout-minutes"] <= 20
    uses_lines = [line for line in text.splitlines() if line.lstrip().startswith("uses:")]
    assert uses_lines and len(ACTION_REF.findall(text)) == len(uses_lines)
    secret_steps = [step for step in job["steps"] if "secrets." in str(step)]
    assert len(secret_steps) == 1
    assert secret_steps[0]["env"]["ANTHROPIC_API_KEY"] == "${{ secrets.ANTHROPIC_API_KEY }}"
    assert "scripts/run_research_live_check.py" in secret_steps[0]["run"]
    assert "${{" not in secret_steps[0]["run"]
    # Model text is posted to the owner's site only: the repository is public,
    # so the report file never reaches the step summary, a log or an artifact.
    assert '--report-file "$RUNNER_TEMP/report.json"' in secret_steps[0]["run"]
    code_lines = [line.strip() for line in text.splitlines() if not line.strip().startswith("#")]
    assert [line for line in code_lines if "report.json" in line] == [
        '--report-file "$RUNNER_TEMP/report.json" \\',
        'report="$RUNNER_TEMP/report.json"',
    ]
    assert "upload-artifact" not in text


@pytest.mark.unit
def test_ci_never_receives_ai_provider_key() -> None:
    assert "ANTHROPIC_API_KEY" not in CI_WORKFLOW.read_text(encoding="utf-8")
