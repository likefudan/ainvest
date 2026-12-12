# Decision Register

This register is the canonical index of product and implementation decisions for
ainvest. Accepted entries are authoritative under the source-precedence rules in
`IMPLEMENTATION_TODO.md`. An execution agent must cite the relevant decision IDs
in its task envelope and must not invent an unresolved owner value.

Last reviewed: 2026-12-12 (DEC-004/DEC-009 provider switch to Anthropic Claude)

## Decision lifecycle

Every decision keeps its stable `DEC-NNN` identifier for the lifetime of the
project. IDs are never reused or renumbered.

- `proposed`: the owner decision is unresolved. The recorded safe default is
  binding until the decision is accepted.
- `accepted`: the decision is active and must be implemented as written.
- `deferred_until_live`: the owner decision is intentionally not required for
  the Paper release. Live capabilities affected by it remain disabled.
- `superseded`: the entry is historical. It must name the accepted decision or
  ADR that replaced it; do not delete the old entry.

Only the product/account owner may accept choices involving credentials,
accounts, budgets, production identity, or numeric trading limits. An agent may
draft options and an ADR, but it may not change those choices to `accepted`.
Changing an accepted safety decision requires an accepted ADR that records the
reason, migration, rollback, and replacement decision ID.

Deadlines below are gate or task deadlines, not permission to weaken the safe
default. If a deadline arrives without an accepted value, the affected
capability stays disabled.

## Accepted decisions

| ID | Decision | State | Owner | Deadline | Safe default / required behavior | Affected phases and tasks |
|---|---|---|---|---|---|---|
| `DEC-001` | New orders may be created or executed only during the US regular trading session, including the exchange calendar's holidays and early closes. | `accepted` | Product owner | Accepted 2026-07-26 | Treat every time outside a confirmed regular session, or any calendar uncertainty, as non-trading time. | Phase 03 (`P03-T10`, `P03-T16`), Phase 07 (`P07-T1`), Phase 08 (`P08-T0`, `P08-T1`, `P08-T15`) |
| `DEC-002` | Every required risk limit must be present and valid before an order can be proposed or executed. There are no implicit tradable defaults. | `accepted` | Product owner | Accepted 2026-07-26 | Reject the trade when any required limit is missing, empty, malformed, out of range, or inconsistent. Research-only work may continue. | Phase 01 (`P01-T4`), Phase 03 (`P03-T8`–`P03-T12`, `P03-T16`), Phase 07 (`P07-T1`), Phase 08 (`P08-T0`, `P08-T15`) |
| `DEC-003` | Prefer contract-tested, officially supported Robinhood MCP read capabilities behind the default-deny Non-Trading Gateway, whose reviewed manifest allows 35 read capabilities and 11 non-trading mutations and permanently denies all 8 trading capabilities. Ainvest exposes only its existing 10-operation named read projection. Robinhood MCP is the sole live quote source; there is no live fallback to Alpaca, yfinance, or another provider. | `accepted` | Product owner | Accepted 2026-07-26 | If a required MCP capability is unavailable, stale, incomplete, internally inconsistent, or schema-incompatible, reject trading. Optional sources remain development/offline only. | Phase 04 (`P04-T0`–`P04-T5`), Phase 06 (`P06-T0`–`P06-T3`), Phase 07 (`P07-T1`) |
| `DEC-004` | AI uses Anthropic Claude `claude-opus-5-5` through Pydantic AI and the Messages API with adaptive thinking at `effort=medium`, strict structured output (`output_config.format`) and strict tools, built-in web search/server tools off, and no automatic model fallback (including Anthropic server-side `fallbacks`). Amended 2026-12-12 by owner: provider switched from OpenAI `gpt-5.6-sol`/Responses (`store=false` has no Messages API equivalent). | `accepted` | Product owner | Accepted 2026-07-26; provider amended 2026-12-12 | A model error, timeout, refusal, invalid schema, unsupported evidence, or exhausted one-time transient retry produces no strategy-usable complete `ResearchPacket`. | Phase 04 (`P04-T5`–`P04-T8`, `P04-T12`) |
| `DEC-005` | Telegram approval is Paper-only. It uses a proposal/order-hash-bound, one-time callback in a numeric-ID-authorized private chat and produces only `approval_method=telegram`, `approval_scope=paper`. | `accepted` | Product owner | Accepted 2026-07-26 | Plain approval text, group messages, usernames, mismatched IDs/messages/hashes, expired or replayed nonces, and Telegram approval on a live path are rejected. | Phase 05 (`P05-T0`, `P05-T1`, `P05-T4`–`P05-T10`), Phase 07 (`P07-T1`), Phase 08 (`P08-T15`) |
| `DEC-006` | Every live order requires a fixed HTTPS origin and a single-use Passkey/WebAuthn approval bound to the canonical order hash, with `approval_method=webauthn`, `approval_scope=live`. | `accepted` | Product owner | Accepted 2026-07-26 | Without the live origin, closed bootstrap, recovery-capable credentials, or a valid WebAuthn assertion, live broker writes remain disabled. | Phase 05 (`P05-T2`, `P05-T3`, `P05-T7`), Phase 07 (`P07-T1`, `P07-T6`), Phase 08 (`P08-T15`) |
| `DEC-007` | The first release does not modify a live order in place. A replacement is cancellation followed by a new proposal, risk decision, canonical order hash, and approval. | `accepted` | Product owner | Accepted 2026-07-26 | Reject in-place replacement and never reuse the old approval for a changed order. Reconcile an uncertain cancellation before further action. | Phase 02 (`P02-T4`, `P02-T9`), Phase 05 (`P05-T0`, `P05-T6`), Phase 07 (`P07-T3`, `P07-T5`), Phase 08 (`P08-T13`, `P08-T15`) |
| `DEC-008` | Until a separate owner policy is accepted, the kill switch blocks new submissions and alerts but does not automatically cancel existing orders. | `accepted` | Product owner | Accepted 2026-07-26 | Leave existing orders under normal reconciliation and operator-controlled cancellation; never issue blind bulk cancellation. | Phase 07 (`P07-T4`, `P07-T5`), Phase 08 (`P08-T5`, `P08-T14`, `P08-T15`) |
| `DEC-020` | First-release multi-strategy signal aggregation fails closed: per-symbol conflicts become `NEEDS_REVIEW` / no trade; never emit opposing orders; do not weight `strength` as probability. | `accepted` | Engineering | Accepted 2026-07-27 | Exact duplicates collapse; disagreeing intent, `generated_at`, expiry, strategy version/identity, target weight, or strength → no selected signal. See `docs/decisions/adr-020-multi-strategy-signal-aggregation.md`. | Phase 03 (`P03-T7`, `P03-T6`, `P03-T16`) |

## Owner decisions required for the Paper release

| ID | Decision needed | State | Owner | Deadline | Fail-closed safe default | Affected phases and tasks |
|---|---|---|---|---|---|---|
| `DEC-009` | Owner approved USD 20 per month on 2026-10-05 and switched the provider to Anthropic Claude on 2026-12-12. An Anthropic Console workspace/API key with a USD 20 monthly spend limit, plus a local secret reference outside Git (macOS Keychain or runtime secret store), remain pending. Record only the approved budget and secret reference, never the API key. | `proposed` | Product/account owner | Before a real Claude call is enabled in `P04-T6` | Budget amount approved, not full provisioning or activation. The real AI adapter remains disabled; deterministic fakes may be used. Missing configuration or exhausted budget cannot produce a complete `ResearchPacket`. | Phase 04 (`P04-T6`, `P04-T8`, `P04-T12`) |
| `DEC-010` | Create separate staging and production Telegram Bots and provide, for each environment, the positive numeric expected Bot ID plus bound allowed `(user_id, private_chat_id)` recipient records. Bot tokens stay only in secret storage. | `proposed` | Product/account owner | Before owner-assisted real provisioning/validation in `P05-T10` and before Telegram integration is enabled | Telegram integration and approval consumption are disabled. No real token or ID is recorded in Git. Tests and examples use disabled synthetic IDs and fake/empty token values only. | Phase 05 (`P05-T1`, `P05-T4`, `P05-T5`, `P05-T8`–`P05-T10`) |
| `DEC-011` | Select the first enabled strategy and approve its concrete universe, schedule, and parameters. | `proposed` | Product owner | Before the owner-configured end-to-end Paper run in `P03-T16` | No strategy instance is enabled. Reference strategies and synthetic parameters are test/demo artifacts only and cannot be treated as owner approval. | Phase 03 (`P03-T2`, `P03-T3`, `P03-T16`, `P03-T17`) |
| `DEC-012` | Set concrete per-order, per-symbol, sector, daily turnover/loss, drawdown, cash-reserve, and related required risk limits. 2026-12-12 owner: limits are operator configuration (`ainvest.risk.config_file`, example `config/risk-rules.example.yaml` with conservative suggestions); concrete values are still the operator's to set. | `proposed` (form decided; values pending) | Product/account owner | Before any non-test Paper proposal in `P03-T16` | Under `DEC-002`, every order is rejected. Tests may use explicitly labeled synthetic fixtures. | Phase 01 (`P01-T4`), Phase 03 (`P03-T8`–`P03-T12`, `P03-T16`, `P03-T17`), Phase 07 (`P07-T1`) |
| `DEC-013` | Set retention periods for audit, raw market, research, approval, and execution records, including any legal or provider constraints. | `proposed` | Product owner | Before `P08-T2` is accepted for a persistent environment | Perform no automated deletion, restrict access, and do not claim production readiness until a retention policy and deletion boundary are accepted. | Phase 02 (`P02-T8`), Phase 08 (`P08-T2`, `P08-T6`, `P08-T10`, `P08-T15`) |
| `DEC-014` | Set backup recovery point objective (RPO) and recovery time objective (RTO), plus the systems and records they cover. | `proposed` | Product owner | Before `P08-T2` is accepted for a persistent environment | Do not claim recoverability or enable live trading; preserve source data and document that restore objectives are unverified. | Phase 08 (`P08-T2`, `P08-T10`, `P08-T15`) |

### DEC-004 / DEC-009 owner amendment — Anthropic Claude (2026-12-12)

On 2026-12-12 the owner asked to stop using OpenAI models and use Claude
instead (`可以不用open ai的模型吗？可以用claude`). The research layer is still
research-only: it produces an intermediate narrative that feeds a
`ResearchPacket` and never a trading decision, order or sizing input.

- Model: `claude-opus-5-5` (Claude Opus 5.5, USD 4 / USD 20 per million
  input/output tokens at the time of the change). One fixed model; runtime model
  switching, downgrade and Anthropic server-side `fallbacks` stay off.
- API: Messages API through Pydantic AI's Anthropic model and the official
  `anthropic` Python SDK. Adaptive thinking at `effort=medium`; no sampling
  parameters; strict JSON Schema output and strict, parameter-free tools;
  `tool_choice=auto` (the model rejects forced
  tool choice). No server tools (web search/fetch, code execution, MCP).
- Cost envelope with the existing `ResearchLimits` ceilings (32,000 input and
  4,096 output tokens per run, at most two attempts): worst case about USD 0.21
  per attempt, about USD 0.42 per run. USD 20 per month therefore covers at
  least ~47 worst-case runs, and typically far more. Cache read/write tokens are
  counted as billed input by the adapter so the guard never under-reports.
- Credential: `ANTHROPIC_API_KEY` (logical `SecretId.ANTHROPIC_API_KEY`),
  Research identity only, stored in the macOS Keychain or the runtime secret
  store. Never in Git, chat, fixtures, logs or PRs.
- Narrative filter relaxed by the owner (2026-12-12): digits and any Unicode
  numeral stay banned, and so do trading-intent / promise / amount words (buy,
  sell, purchase, share(s), guarantee*, profit*, percent, million, billion and
  the Chinese trading/promise terms). Plain words that caused false rejections
  (spelled-out numbers, short, order, returns) are allowed. Prompt
  `research-narrative-v2` states the exact list.
- `store=false` is dropped: it was an OpenAI Responses setting. Data retention
  for the Anthropic workspace is governed by the Anthropic Console data
  settings and is recorded at provisioning time.

### DEC-009 partial owner approval — monthly budget

On 2026-10-05 the owner answered the monthly OpenAI API budget question with
`20美元`: the approved ceiling is **USD 20 per month** for ainvest API usage.
This is not a per-request allowance, a trading allocation, permission to raise
the ceiling, or authorization to activate the real model adapter.

The budget carries over unchanged to the Anthropic provider (2026-12-12).
DEC-009 remains `proposed` because the Anthropic Console workspace/key and local
credential reference have not been supplied or verified. No API key belongs in this
register, chat, fixtures, logs or PRs. Runtime configuration, provider settings
and operational storage are not changed by this decision record. The existing
synthetic process-local budget guard does not enforce a durable monthly cap.

Anthropic Console workspace spend limits must be set to USD 20 per month at
provisioning. Like any provider-side limit, enforcement can lag tracked usage,
so it is a backstop, not the application guard. Provider settings
must be verified separately; this record does not assert that a USD 20 hard
limit has been configured or guarantee that provider billing cannot overshoot.
Reviewed application-side admission, durable accounting, pause/notification
wiring and real-model qualification remain required before activation.

## Decisions deferred until live

| ID | Decision needed | State | Owner | Deadline | Fail-closed safe default | Affected phases and tasks |
|---|---|---|---|---|---|---|
| `DEC-015` | Select the fixed approval domain, cloud/runtime environment, TLS termination, production database, and secret manager. | `deferred_until_live` | Product/account owner | Before production completion of `P05-T7` or any live broker write | Run locally or in an explicitly non-live environment only; no live approval origin and `LIVE_TRADING_ENABLED=false`. | Phase 05 (`P05-T3`, `P05-T7`), Phase 07 (`P07-T0`, `P07-T1`), Phase 08 (`P08-T7`, `P08-T15`) |
| `DEC-016` | Define the independent first-Passkey bootstrap authentication and recovery process, including at least two recovery-capable credentials. Telegram cannot bootstrap or reset Passkeys. | `deferred_until_live` | Product/account owner | Before production acceptance of `P05-T2` and any live broker write | Registration/bootstrap stays closed and all `webauthn+live` approval is unavailable. | Phase 05 (`P05-T2`, `P05-T3`, `P05-T7`), Phase 07 (`P07-T1`, `P07-T6`), Phase 08 (`P08-T15`) |
| `DEC-017` | Authorize the dedicated Robinhood Agentic Account and set its live budget. | `deferred_until_live` | Product/account owner | Before any real-order exercise in `P07-T6` | No Robinhood write credentials or capability are provisioned; live trading remains disabled. | Phase 06 (`P06-T0`–`P06-T3` non-trading authorization as applicable), Phase 07 (`P07-T0`, `P07-T1`, `P07-T6`) |
| `DEC-018` | Select the production Operator Control Plane authentication method/provider and assign least-privilege roles. | `deferred_until_live` | Product/account owner | Before exposing a remote production control plane or enabling any live write | No anonymous or Telegram-derived operator identity; remote privileged endpoints and live mode stay disabled. | Phase 07 (`P07-T4`, `P07-T5`), Phase 08 (`P08-T7`, `P08-T14`, `P08-T15`) |
| `DEC-019` | Decide whether a future kill switch may automatically cancel open orders and, if so, define eligible orders, partial-fill handling, ordering, reconciliation, and recovery. | `deferred_until_live` | Product/account owner | Must be accepted before automatic cancellation is implemented or enabled; it is not required to operate live under `DEC-008` | `DEC-008` remains binding: block new submissions and alert, but do not automatically cancel existing orders. | Phase 07 (`P07-T4`, `P07-T5`), Phase 08 (`P08-T5`, `P08-T14`, `P08-T15`) |

## How to update this register

1. Claim the related task in `docs/tasks/status.md`.
2. Add an ADR from `docs/adr/0000-template.md` when a choice changes
   architecture, a public contract, security posture, money safety, deployment,
   or an accepted decision.
3. Keep the original decision row and ID. If replaced, mark it `superseded`,
   identify the replacement ID and ADR, and add the new row.
4. Record the owner decision and its date without copying credentials, tokens,
   private keys, account numbers, or other secret values.
5. Update affected task envelopes and tests in the same PR.

Code, configuration descriptions, tests, task handoffs, and ADRs should cite
decision IDs as `DEC-NNN`. An accepted ADR may add detail, but it must not make
an unresolved external value appear accepted.
