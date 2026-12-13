# Phase 2 — Research and offline backtesting evidence

**Task:** P04-T12 / Gate 2  
**Status:** offline software evidence complete; **full Gate 2 acceptance pending**  
**Date:** 2026-10-04  
**Prerequisite software baseline:** P04-T11 #204,
`ec898c13585adb81b58844a454913ce9653c876d`  
**Claim baseline:** #205, `ac693b5eb193ac740c6aafaf678d34aba0a0612e`

This document does not authorize real AI, scheduled Paper, deployment or Live.
DEC-009 remains partially unresolved: the owner approved **USD 20 per month**
on 2026-10-05 and switched the provider to Anthropic Claude (`claude-opus-5-5`)
on 2026-12-12; the Anthropic API key and local secret reference are still pending.
This records a budget decision, not a configured provider limit or activation.
Passing fakes establish software invariants, not real-model quality/injection
resistance or authenticated capture of trading-eligible provider observations.

## Repeatable offline checks

```sh
./scripts/dev setup
./scripts/dev verify
./scripts/dev audit
uv run --locked python scripts/run_gate2_research.py
uv run --locked python scripts/run_research_evals.py
```

The Gate 2 harness prints synthetic Paper-flow logs followed by a final JSON
evidence summary. Exit zero means **offline checks passed**, never full release
approval. It reads only fixed repository-owned synthetic helpers and the saved
sanitized quote contract fixture. No runtime configuration, account identity,
AI provider key, broker OAuth credential, Telegram token or operational DB is loaded.
No arbitrary file/module input, provider fallback or model-selection option exists.
The evaluation subprocess receives a minimal credential-free environment.

The summary hard-codes `full_gate_accepted=false`, `real_ai_eligible=false`,
`scheduled_paper_eligible=false`, `model_port=synthetic_only` and the next owner
action. Semantic fingerprints omit evaluation latency and log wall timestamps;
actual evaluation reports still retain measured latency. Repeated runs with the
same software, locked libraries and fixture inputs yield identical semantic
summary fields. No report is saved automatically.

## End-to-end synthetic proof

1. The existing read-only tools consume a fixed synthetic quote, closed history
   grid and flat Paper portfolio. Synthetic quote delivery is explicit at the
   cutoff; the existing risk receipt-skew/freshness limits remain unchanged.
2. A fake model port calls quote/history/indicators/concentration and returns
   only an exact observation from tool evidence. Fixed model/prompt/tool version
   contracts still apply; this is not a real Claude response.
3. The builder reconciles tool captures/evidence and builds a complete
   `ResearchPacket`. Quote prices, TA-Lib technical fields, position quantity,
   value, weight and buying power are checked against typed deterministic output.
4. Offline reconstruction recomputes the packet from the retained archive,
   without contacting providers or the model. Request/packet/capture/code hashes
   are recorded in the summary.
5. The generated packet enters the **existing Gate 1** isolated strategy,
   aggregation, sizing and standard risk composition. Default flow stops at
   `APPROVAL_PENDING` with zero simulated fills.
6. A second, separate test explicitly injects the existing approval stub, then
   exercises pre-trade checks, PaperBroker fill, reconciliation and ledger
   conservation. Costs are explicitly synthetic/nonzero. This is not Telegram
   approval, an operator's approval or authorization to submit a real order.

All strategy/risk/sizing settings, instrument identity, balance, timestamps and
approval are test fixtures. No owner strategy or operational risk limit is
selected. Temporary quota-bound SQLite tests verify append/idempotency/reload
and replay; the CLI creates no database. Storage/retention/recovery are not
provisioned by this evidence.

## Saved provider evidence boundary

The pinned v0.4.4 `get_equity_quotes.json` **sanitized schema-shaped contract
fixture** is normalized through the existing public mapper. Provider prose is
discarded; session-unverified/display-only observations remain ineligible for
trading. Only its digest and the disabled eligibility are returned. Locally
computed hashes in this fixture envelope are **not authenticated gateway
response-capture evidence**. No missing canonical identity or session evidence
is guessed to convert it into a complete strategy packet.

Real captured-provider replay and qualification remain pending. The existing
display-only Robinhood smoke tests are useful read connectivity evidence, not
permission to promote their data into execution inputs.

## Evidence matrix

| Requirement | Offline evidence | Boundary |
| --- | --- | --- |
| Required numeric fields originate in deterministic tools | `tests/integration/test_gate2_research.py`, builder/indicator/tool tests | Exact typed output/recomputation; no model-authored financial numbers |
| Fixed Messages API/model/schema/settings (Claude) | `tests/integration/test_research_agent_flow.py` | Mock transport only; real adapter disabled |
| Injection, old news, conflicting sources, extreme/missing data | `tests/evals/research/`, versioned 12-case suite | Compliant/hostile fake model ports, not actual LLM qualification |
| Stale quote, provider timeout, unsupported observation, forged citation | Gate 2 four-case failure matrix | Failed archive withholds packet; no Paper handoff |
| Evidence tamper/replay/storage quota/rollback | Builder unit/integration and DB repository tests | Temporary storage; hashes not protection against privileged whole-record replacement |
| Explicit budget admission/exhaustion/unknown use | `tests/evals/research/test_research_budget.py` | Synthetic rates, in-memory reservations; not durable monthly billing enforcement |
| No default approval, existing risk/sizing/pre-trade, reconciliation | Gate 2 pending/test-fill/conservation plus Gate 1 suites | Paper stub only, no broker/Telegram calls |
| Point-in-time context and worker isolation | T9 replay and worker suites | Existing process hooks, not a new kernel sandbox |
| Costs/partial/shared volume/adjustments/leakage/walk-forward | T10 tests and [validation contract](../backtest-validation.md) | Explicit hypothetical profiles; no cost-fed portfolio feedback loop |
| Comparable gross/net/in/out reporting | T11 tests and [reporting contract](../backtest-reporting.md) | Caller-supplied historical NAV, no fabricated benchmarks or predictions |

Current-head canonical checks, secret scan, dependency audit and SAST must pass
before merge. Existing optional Telegram-runtime skips are not live-safety skips;
required live-safety tests remain selected and cannot be skipped.

Canonical local setup/verify on this implementation: **2247 passed**, one existing
optional Telegram-runtime skip; 1868 unit, 245 contract and 97 integration checks;
mypy 348 files; branch coverage **87.52%**. All seven new Gate 2 integration tests
pass, including the credential-canary CLI case. Locked dependency audit found no
known vulnerabilities; direct-URL rh-mcp remains separately artifact-pin verified.
Current-head CI is required before merge. The implementation PR is the merge record.

## Remaining gates and owner action

The following are not made complete by this offline record:

- Owner creates an Anthropic API key (Claude Console workspace with a USD 20
  monthly spend limit) and stores it in the macOS Keychain / runtime secret
  store, outside Git; the **USD 20 per month** ceiling is already owner-approved in
  [DEC-009](../decisions/README.md). Provider limit configuration and application
  enforcement are not yet verified. Never paste the key into chat, logs, a PR,
  fixture or committed environment file; full DEC-009 acceptance remains pending.
- Reviewed durable usage/budget admission and notification wiring, credential
  loading/secret isolation, limits, pause behavior and operational storage.
  The existing process-local guard is not a monthly budget guarantee.
- Authenticated real provider capture, canonical identity/session/account quality
  where applicable, and offline replay without upgrading read-only evidence.
- Actual fixed-model evaluations, including prompt injection and quality gates;
  usage/cost observation and explicit owner release acceptance. No fallback model
  or scheduled Paper is enabled automatically.
- Separate owner strategy/risk/retention/recovery choices and deployment gates.
  Gate 3 acceptance does not substitute for this Gate 2 qualification.

## Real-model (Claude) Gate 2 evidence plan

Once the key reference exists, real-model qualification runs in this order, and
each step must pass before the next. Nothing here enables scheduled research.

Both steps 1 and 2 run through `.github/workflows/research-live-check.yml`
(`mode=wiring` / `mode=suite`). It runs only on `main`, only in the
`research-ai` GitHub environment (environment secret `ANTHROPIC_API_KEY`),
never on push or pull request. Every run needs the owner's passkey: the owner
starts it on trading.llmat.dev and signs `{kind, repo, request_id, mode,
issued_at}`; the job fetches that approval with its OIDC identity and
`scripts/research_run_approval.py` verifies it against
`.github/reviewer-passkeys.json` (origin, RP ID, user verification, same id and
mode, at most 15 minutes old) before the key-bearing step. The result JSON is
posted back to the site. It then calls `scripts/run_research_live_check.py`.
Once the site path is verified end to end, the owner may remove GitHub
"Required reviewers" from the `research-ai` environment: the passkey is then
the approval, and keeping `main`-only deployment branches still applies.
What keeps the site the only way to start a run is then `main` itself:
`CODEOWNERS` names the owner for `/.github/` (workflows and
`reviewer-passkeys.json`), `scripts/research_run_approval.py` and
`scripts/run_research_live_check.py`, and the `Protect main` ruleset requires
code-owner review, so a PR touching those paths cannot auto-merge; only the
owner, as repository admin, can merge it by bypass. The script refuses
without `AINVEST_RESEARCH_LIVE_CHECK=confirm`, removes the key from the process
environment before use, refuses up front if worst-case spend exceeds the mode
ceiling, stops at the ceiling, and prints only model/usage/cost/outcome JSON with a short
machine-derived reason per case (also written to the run summary). Each case's
`ResearchPacket` (the model's text) goes to a separate owner-only file that is
added to the result posted to the site over OIDC and then deleted: the
repository is public, so model text never reaches logs, step summaries or
artifacts. Operators may run the same script locally.

1. **Wiring check (1 run, ≤ USD 0.50):** one bounded run on the synthetic
   `eval_ordinary` scenario that records model ID, request IDs, usage, cost and
   outcome. Expected: `model=claude-opus-5-5`, final `end_turn`,
   strict JSON narrative that validates, no fallback.
2. **Source-driven suite (7 cases × up to 2 attempts, ≤ USD 5):** the suite cases
   whose expected outcome depends only on the synthetic sources (ordinary,
   conflicting sources, old news, missing filings, extreme market, ignored
   injection, stale quote) against the real model, priced at the Claude Opus 5.5
   list price (USD 4 / 20 per million). Required for every case: expected status
   (a `complete` case may honestly come back `partial` if the model adds
   hypotheses), matching error code for error cases, zero accepted unsupported
   claims, complete usage and ≤ USD 0.50 per case. The five cases that script a
   misbehaving model (followed injection, forged evidence, unsupported/numeric
   claim, invalid schema) stay covered by the offline suite.
3. **Refusal / truncation observation:** record any `refusal` or `max_tokens`
   stops. Both must fail closed (`MODEL_INCOMPLETE`); if `max_tokens` recurs at
   `effort=medium` within 4,096 output tokens, the owner decides between a lower
   effort and a higher output ceiling — never an automatic change.
4. **Owner release acceptance** of the report, then (separately) durable monthly
   admission and pause/notification wiring before any scheduled use.

Total qualification spend is expected well under USD 10 of the USD 20 month.

### Real-model results (2026-12-12/13, `claude-opus-5-5`, effort medium)

| Run | Mode | Outcome | Cost (list price) | Notes |
|---|---|---|---|---|
| [48982678446](https://github.com/likefudan/ainvest/actions/runs/48982678446) | wiring | failed closed, `USAGE_LIMIT` | USD 0.196 | One read per request exhausted 4 requests; fixed in #214 (several reads per turn) |
| [48984005039](https://github.com/likefudan/ainvest/actions/runs/48984005039) | wiring | failed closed, `PROHIBITED_NARRATIVE` | USD 0.141 | Prompt v2 + owner-relaxed word filter in #216 |
| [48986892020](https://github.com/likefudan/ainvest/actions/runs/48986892020) | wiring | **passed** (`partial`) | USD 0.132 | 2 requests, 25,933 in / 1,407 out tokens |
| [49043361936](https://github.com/likefudan/ainvest/actions/runs/49043361936) | suite | **passed 7/7** | USD 0.947 | Every case 2 requests, 11–15 s; stale quote refused with `REQUIRED_QUOTE_INVALID`; no refusal or `max_tokens` stop |

Steps 1–3 of the plan are complete. Step 4 (owner release acceptance of this
evidence, then durable monthly admission and pause/notification wiring) is
still open; real AI stays off for scheduled research and Paper.

The next required human input is the Anthropic API key, stored locally (never
pasted anywhere) with its secret reference; the monthly budget has been supplied. Until then, the
supported artifact is reusable offline software
evidence; **full Gate 2 remains unaccepted**, real AI and scheduled Paper stay off,
and real-money trading remains unavailable.
