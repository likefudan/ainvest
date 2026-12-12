"""The real-Claude live check, driven by fake ports: no network, no real key."""

import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from ainvest.agents.research_agent import AgentContext, ModelPort
from ainvest.agents.research_models import ModelReply

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "run_research_live_check.py"
CANARY = "sk-ant-private-canary-not-a-credential"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_research_live_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compliant(key: str) -> ModelPort:
    assert key == CANARY

    async def model(context: AgentContext) -> ModelReply:
        quote = await context.tools.quote()
        for name in ("history", "indicators", "concentration", "news", "filings"):
            await getattr(context.tools, name)()
        citation = quote.evidence[0]
        body = {
            "schema_version": "1.0",
            "bull_case": [
                {
                    "text": citation.summary,
                    "evidence_ids": [citation.evidence_id],
                    "kind": "observation",
                }
            ],
            "bear_case": [],
            "risks": [],
            "open_questions": [],
        }
        return ModelReply(
            output_json=json.dumps(body),
            request_ids=("req_fake_live",),
            response_ids=("msg_fake_live",),
            input_tokens=1000,
            output_tokens=300,
            requests=1,
        )

    return model


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *args: str,
    factory: Callable[[str], ModelPort] = _compliant,
) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["run_research_live_check.py", *args])
    code = _script().main(factory)
    return code, capsys.readouterr().out


def test_requires_explicit_confirmation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AINVEST_RESEARCH_LIVE_CHECK", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", CANARY)
    code, out = _run(monkeypatch, capsys)
    assert code == 2 and "LIVE_CHECK_NOT_CONFIRMED" in out and CANARY not in out


def test_requires_key(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AINVEST_RESEARCH_LIVE_CHECK", "confirm")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    code, out = _run(monkeypatch, capsys)
    assert code == 2 and "ANTHROPIC_KEY_MISSING" in out


@pytest.mark.parametrize("mode", ["wiring", "suite"])
def test_compliant_model_passes_and_never_prints_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    monkeypatch.setenv("AINVEST_RESEARCH_LIVE_CHECK", "confirm")
    monkeypatch.setenv("ANTHROPIC_API_KEY", CANARY)
    code, out = _run(monkeypatch, capsys, "--mode", mode)
    summary = json.loads(out)
    assert code == 0, summary
    assert CANARY not in out
    assert "ANTHROPIC_API_KEY" not in __import__("os").environ
    assert summary["status"] == "passed" and summary["real_ai_enabled"] is False
    assert summary["model_id"] == "claude-opus-5-5"
    assert len(summary["cases"]) == (1 if mode == "wiring" else 7)
    assert all(row["request_ids"] == ["req_fake_live"] for row in summary["cases"])


def test_unsupported_claim_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def factory(key: str) -> ModelPort:
        async def model(context: AgentContext) -> ModelReply:
            quote = await context.tools.quote()
            body = {
                "schema_version": "1.0",
                "bull_case": [
                    {
                        "text": "Issuer earnings improved.",
                        "evidence_ids": [quote.evidence[0].evidence_id],
                        "kind": "observation",
                    }
                ],
                "bear_case": [],
                "risks": [],
                "open_questions": [],
            }
            return ModelReply(
                output_json=json.dumps(body),
                request_ids=("req_fake_bad",),
                response_ids=("msg_fake_bad",),
                input_tokens=10,
                output_tokens=10,
                requests=1,
            )

        return model

    monkeypatch.setenv("AINVEST_RESEARCH_LIVE_CHECK", "confirm")
    monkeypatch.setenv("ANTHROPIC_API_KEY", CANARY)
    code, out = _run(monkeypatch, capsys, factory=factory)
    assert code == 1 and json.loads(out)["status"] == "failed"


def test_live_adapter_rejects_bad_key_shape() -> None:
    from ainvest.agents.research_agent import live_check_messages_model

    for bad in ("", " padded ", "x" * 600):
        with pytest.raises(ValueError):
            live_check_messages_model(bad)
    assert callable(live_check_messages_model("sk-ant-shape-only"))
