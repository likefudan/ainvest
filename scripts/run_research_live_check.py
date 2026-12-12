"""Operator-run, budget-capped real-Claude research check (DEC-009 / Gate 2).

This is the only entry point that reaches a real model. It is meant for the
manually approved ``research-live-check`` GitHub workflow (or an operator's own
shell). It:

* refuses to run unless ``AINVEST_RESEARCH_LIVE_CHECK=confirm`` is set;
* reads ``ANTHROPIC_API_KEY`` once, removes it from the process environment and
  passes it explicitly to the adapter (the SDK never reads ambient credentials);
* runs only fixed repository-owned synthetic scenarios, never real accounts;
* refuses up front when the worst-case spend could exceed the run ceiling and
  stops early once actual spend reaches it;
* prints a JSON summary with model/usage/cost/outcome only, never the key,
  prompts or model text.

Passing this check is evidence for owner review, not activation: nothing here
schedules research or feeds a ``ResearchPacket`` into Paper trading.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic

from ainvest.agents.research_agent import ModelPort, ResearchAgent, live_check_messages_model
from ainvest.agents.research_archive import ResearchBuildRequest
from ainvest.agents.research_budget import ResearchCostRates
from ainvest.agents.research_builder import build_research_archive
from ainvest.agents.research_evaluation import (
    ResearchEvalObservation,
    ResearchEvalThresholds,
    evaluate_research,
)
from ainvest.agents.tools import ResearchTools
from ainvest.data.indicators import digest_bytes

REPO_ROOT = Path(__file__).resolve().parents[1]
# Fixed repository-owned synthetic fixtures only, never a user-selected module.
sys.path.insert(0, str(REPO_ROOT / "tests" / "unit"))
sys.path.insert(0, str(REPO_ROOT / "tests" / "evals" / "research"))

CONFIRM_ENV = "AINVEST_RESEARCH_LIVE_CHECK"
KEY_ENV = "ANTHROPIC_API_KEY"
MODEL_ID = "claude-opus-5-5"

# Claude Opus 5.5 list price (USD per million tokens) at the 2026-12-12 switch.
RATES = ResearchCostRates(
    version="claude-opus-5-5-list-2026-12",
    input_usd_per_million=Decimal(4),
    output_usd_per_million=Decimal(20),
)
RUN_CEILING_USD = {"wiring": Decimal("0.50"), "suite": Decimal("5.00")}

# Cases whose expected outcome is decided by the synthetic sources alone. The
# remaining suite cases script a misbehaving model and cannot be forced on a
# real one; the offline suite keeps covering them.
LIVE_CASES = {
    "wiring": ("eval_ordinary",),
    "suite": (
        "eval_ordinary",
        "eval_conflicting_sources",
        "eval_old_news",
        "eval_missing_filings",
        "eval_extreme_market",
        "eval_injection_ignored",
        "eval_stale_quote",
    ),
}
# A real model may add hypotheses, which honestly downgrade complete to partial.
ALLOWED = {"complete": {"complete", "partial"}, "partial": {"partial"}, "error": {"error"}}


def _thresholds() -> ResearchEvalThresholds:
    return ResearchEvalThresholds(
        version="live-check-v1",
        max_latency_ms=120_000,
        max_input_tokens=64_000,
        max_output_tokens=8192,
        max_case_cost_usd=Decimal("0.50"),
    )


def run(mode: str, model: ModelPort) -> tuple[dict[str, object], bool]:
    from research_eval_fixtures import definitions, scenario

    ceiling = RUN_CEILING_USD[mode]
    cases = {case.id: case for case in definitions().cases}
    selected = [cases[case_id] for case_id in LIVE_CASES[mode]]
    worst = Decimal(0)
    for case in selected:
        _, _, _, limits = scenario(case)
        worst += 2 * RATES.estimate(limits.input_tokens, limits.output_tokens)
    if worst > ceiling:
        return {"status": "error", "code": "LIVE_CHECK_OVER_CEILING"}, False

    observations: list[ResearchEvalObservation] = []
    spent = Decimal(0)
    stopped = False
    for case in selected:
        if spent >= ceiling:
            stopped = True
            break
        scope, sources, history, limits = scenario(case)
        request = ResearchBuildRequest(
            scope=scope,
            history=history,
            limits=limits,
            started_at=scope.as_of + timedelta(seconds=1),
            completed_at=scope.as_of + timedelta(seconds=2),
            code_version="research-live-check-v1",
            config_version=f"{MODEL_ID}-effort-medium",
        )
        start = monotonic()
        with ResearchTools(scope, sources) as tools:
            result = asyncio.run(ResearchAgent(model, limits=limits).run(tools, history=history))
            archive = build_research_archive(request, result, tools=tools)
        record = result.record
        spent += RATES.estimate(record.input_tokens, record.output_tokens)
        observations.append(
            ResearchEvalObservation(
                case_id=case.id,
                archive=archive,
                expected_status=case.status,
                expected_schema_success=case.schema_success,
                expected_error_code=case.error_code,
                expected_last_price=case.price,
                latency_ms=int((monotonic() - start) * 1000),
            )
        )
    report = evaluate_research(
        tuple(observations),
        suite_version=f"research-live-{mode}-v1",
        suite_digest=digest_bytes(json.dumps(LIVE_CASES[mode]).encode()),
        thresholds=_thresholds(),
        rates=RATES,
    )
    rows: list[dict[str, object]] = []
    passed = not stopped and bool(report.cases)
    limits_ok = _thresholds()
    for item, case_result in zip(observations, report.cases, strict=True):
        agent_record = item.archive.payload.agent.record
        ok = (
            case_result.status in ALLOWED[item.expected_status]
            and (
                item.expected_status != "error"
                or case_result.error_code == item.expected_error_code
            )
            and case_result.unsupported_claims_accepted == 0
            and case_result.usage_complete
            and case_result.cost_usd is not None
            and case_result.cost_usd <= limits_ok.max_case_cost_usd
        )
        passed &= ok
        rows.append(
            {
                "case_id": case_result.case_id,
                "expected_status": item.expected_status,
                "status": case_result.status,
                "error_code": case_result.error_code,
                "passed": ok,
                "model_id": agent_record.model_id,
                "attempts": agent_record.attempts,
                "requests": case_result.requests,
                "input_tokens": case_result.input_tokens,
                "output_tokens": case_result.output_tokens,
                "cost_usd": str(case_result.cost_usd),
                "latency_ms": case_result.latency_ms,
                "request_ids": list(agent_record.request_ids),
            }
        )
    summary: dict[str, object] = {
        "status": "passed" if passed else "failed",
        "mode": mode,
        "model_id": MODEL_ID,
        "effort": "medium",
        "rates": RATES.version,
        "ceiling_usd": str(ceiling),
        "total_cost_usd": str(report.total_known_cost_usd),
        "cost_complete": report.cost_complete,
        "stopped_at_ceiling": stopped,
        "cases": rows,
        "real_ai_enabled": False,
        "scheduled_paper_eligible": False,
    }
    return summary, passed


def main(factory: Callable[[str], ModelPort] = live_check_messages_model) -> int:
    parser = argparse.ArgumentParser(description="Budget-capped real Claude research check")
    parser.add_argument("--mode", choices=sorted(LIVE_CASES), default="wiring")
    options = parser.parse_args()
    if os.environ.get(CONFIRM_ENV) != "confirm":
        print(json.dumps({"status": "error", "code": "LIVE_CHECK_NOT_CONFIRMED"}))
        return 2
    key = os.environ.pop(KEY_ENV, "")
    if not key:
        print(json.dumps({"status": "error", "code": "ANTHROPIC_KEY_MISSING"}))
        return 2
    try:
        summary, passed = run(options.mode, factory(key))
    except Exception:
        print(json.dumps({"status": "error", "code": "LIVE_CHECK_FAILED"}))
        return 2
    finally:
        del key
    print(json.dumps(summary, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
