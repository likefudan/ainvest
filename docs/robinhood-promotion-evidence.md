# Robinhood Paper-promotion evidence (P06-T2 Part 2 inputs)

`P06-T2` Part 2 may promote Robinhood reads into Strategy/Sizer/Risk (with the
broker still fixed to `PaperBroker`) only after three prerequisites are
contract-tested: regular-session evidence, verified Agentic-account binding,
and trustworthy canonical instrument identity. This page records what the
pinned `rh-mcp` `v0.4.4` surface (manifest `2026.09.30`) can and cannot supply
for each, and what is implemented.

Nothing on this page enables Part 2, changes the display mapping, or reaches a
Robinhood mutation or trading capability.

## 1. Regular-session evidence — implemented as a separate proof

`ainvest.execution.robinhood.session_proof.verify_regular_session` turns one
normalized quote plus a same-snapshot tradability read into either a
`RegularSessionProof` or a non-empty tuple of stable `SessionProofFailure`
codes. Display models are unchanged and still say `session_unverified`.

A proof requires all of:

- the quote is otherwise live-eligible: `session_unverified` is the only
  ineligibility reason the proof may clear (fresh, two-sided, traded, active,
  not crossed, no future timestamp);
- last-trade, bid and ask venue times are all present, none is after the local
  receipt time, and every one of them plus the receipt time is `OPEN` on every
  required venue calendar, on one America/New_York trading day. Because the
  pinned surface names no listing MIC, the default requires XNYS **and** XNAS
  to agree;
- an `UNKNOWN` calendar answer or any calendar exception fails closed;
- the tradability row is for the same symbol, `tradeable`, `active`, and no
  structured internal halt covers the receipt time. A `regular_hours` or
  `all_day_hours` halt tag without a bounded window counts as an open-ended
  halt. Halt reason/details are untrusted provider text and are never parsed;
- quote and tradability evidence share the pinned manifest digest. The proof
  carries both result digests and the manifest digest for audit.

Production composition must use the reviewed `ExchangeCalendar` horizon (not
`FakeMarketCalendar`) and pass the same `received_at` used by
`map_equity_quotes`. The calendar knows scheduled holidays/early closes, not
real-time market-wide halts; the per-instrument halt check is the only halt
signal the pinned surface offers.

## 2. Agentic-account binding — request-bound (owner accepted 2026-12-12)

`get_accounts` exposes `agentic_allowed`, `state` and deactivation flags, and
`ainvest-robinhood-account` provisions exactly one active Agentic account into
an owner-only secret file. `get_portfolio`, `get_equity_positions` and
`get_equity_orders` take `account_number` as input but do not echo it, so
binding is *request-bound*. The owner accepted that strength on 2026-12-12.

`ainvest.execution.robinhood.account_binding.read_request_bound_snapshot`:

1. reads `get_accounts` and requires exactly one Agentic account that is
   active, not deactivated, and equal (constant-time) to the provisioned
   binding; otherwise no account-scoped read is issued;
2. issues portfolio, positions and orders reads with exactly that number;
3. reads `get_accounts` again and fails with `binding_changed` unless the same
   single active Agentic account is still present;
4. requires one manifest digest across all five reads.

The resulting `AccountBindingProof` holds only result digests; the account
value never appears in the proof, `repr`, errors or logs. Positions
pagination beyond the first page remains the caller's responsibility.

## 3. Canonical instrument identity — operator-reviewed reference (owner chose A)

The pinned reads supply only instrument ID and symbol (via `search`, orders),
tradability flags and a country code; no allowed read supplies listing MIC,
trading currency, tick size or quantity increment. On 2026-12-12 the owner
chose an operator-reviewed static reference table over waiting for a provider
tool or adding a second data provider.

`ainvest.execution.robinhood.identity_proof.verify_instrument_identity` builds
a canonical `InstrumentIdentity` plus price/quantity increments only when:

- the reviewed table (`InstrumentReferenceTable`, example in
  `config/instrument-reference.example.yaml`) has exactly one row for the
  symbol, reviewed no longer ago than the caller's maximum age and not in the
  future. Rows are limited to US-listed USD equities/ETFs on XNYS, XNAS, ARCX,
  BATS or XASE, with positive increments; every field is required;
- a provider read in the same snapshot observed the same
  `(instrument_id, symbol)` pair as the row;
- the same-snapshot tradability read is for that symbol, tradeable, active,
  and its country (when present) matches the row; both reads share the pinned
  manifest digest.

The table is loaded with safe YAML, a 256 KiB bound and no symlinks. It is
not the risk allowlist and grants no trading permission. Keep the real table
untracked, like other production allowlists.

### Maintaining the table

`ainvest-instrument-reference` keeps upkeep to reviewing a diff:

1. Download Nasdaq Trader's public `nasdaqlisted.txt` and `otherlisted.txt`.
2. `draft --symbols ... --nasdaq-listed ... --other-listed ... --current table.yaml --out draft.yaml`
   fills MIC and ETF/equity from the directories (test issues, deficient
   Nasdaq issuers, IEX listings and symbols listed in both files are
   excluded), the SEC Rule 612 penny tick, whole-share quantity increments
   unless `--fractional` lists the symbol, and carries Robinhood instrument IDs
   forward from the current table or explicit `--instrument-id SYMBOL=ID`.
   It prints added/changed/removed/unresolved symbols and never guesses.
3. `approve --draft draft.yaml --reviewer NAME --version V --out new.yaml`
   stamps review time and reviewer; outputs never overwrite existing files.
4. `check --table table.yaml --symbols ... --max-age-days 90` exits non-zero
   when a symbol is missing or stale, suitable for a scheduled reminder.

The tool reads local files only. New symbols still need their Robinhood
instrument ID supplied once. The allowed, non-mutating `search` read is now in
ainvest's named read projection (11 reads); `map_instrument_search` keeps only
exact symbol matches and fails closed on conflicting IDs. The Gate 4
rehearsal calls it for every in-scope symbol, so the reference row is checked
against a same-snapshot `(instrument_id, symbol)` observation even when the
symbol has no open order. Rows may carry an optional `sector` label
(`--sector SYMBOL=SECTOR` on `draft`), which the rehearsal feeds to the
per-sector exposure rule; a symbol without one is rejected by risk. The penny tick assumes
instruments priced at or above USD 1; sub-dollar instruments should not be
added.

## Owner decisions

1. Request-bound account binding: accepted 2026-12-12.
2. Identity source: operator-reviewed table, decided 2026-12-12.
3. `DEC-012` risk limits: decided 2026-12-12 to make them operator
   configuration. `ainvest.risk.config_file.load_risk_rule_config` builds the
   strict `RiskRuleConfig` from YAML and fails closed on a missing file,
   missing/unknown field, placeholder or invalid value, so no valid file still
   means every order is rejected. `config/risk-rules.example.yaml` lists
   conservative suggestions (USD 500 per order, 10% per symbol, 30% per
   sector, USD 2,000 daily turnover, 20% cash reserve, USD 200 daily loss,
   15 s / 5 s quote age, 25 bps spread). The operator still sets the values.

## 4. Promotion path into Paper

`ainvest.orchestrator.robinhood_promotion` is the only route from Robinhood
reads into Strategy/Sizer/Risk:

- `promote_quote` needs a verified session proof for that exact quote result
  and a verified identity proof built from the same tradability read and
  manifest; it returns a `MarketQuote` with the canonical identity.
- `promote_instrument` builds risk `InstrumentMetadata` (long-only, cash, no
  options/crypto) from the identity proof. ETFs fail closed until the
  reference records leveraged/inverse status.
- `promote_portfolio` maps a `BoundAccountSnapshot` into a `PortfolioSnapshot`.
  The account must hold only cash and equities whose quotes were promoted in
  the same run; options, crypto, futures, event contracts, mutual funds or
  fixed income, paginated results, dollar-based or foreign open orders, and a
  provider equity value more than 1% (min USD 1) from the recomputed value
  all fail closed. The snapshot is Paper-scoped, buying power is capped at
  cash, and the binding proof is returned alongside it.
- `promoted_paper_flow_config` binds that portfolio into the strategy context
  and always leaves `write_port` unset, so `run_paper_flow` uses
  `PaperBroker`. An integration test drives proven reads to a simulated fill.

## 5. Gate 4 rehearsal command

`ainvest-gate4-rehearsal` (`ainvest.orchestrator.gate4_rehearsal`) runs the
whole path once against real reads on the operator's Mac: request-bound
snapshot, quotes, tradability and `search` for the target, held and
open-order symbols (at most 20), session and identity proofs, promotion,
sizing from the reference increments and the operator risk file, then
`run_paper_flow` with no approval. It stops at `APPROVAL_PENDING` or an earlier
fail-closed state and submits nothing, not even to PaperBroker. The JSON
report holds verdicts, failure codes, digests and the terminal state, never
the account value or provider text. Daily turnover is computed from today's
closed-order executions and unrealized P&L from promoted positions; realized
P&L is not readable and is reported as assumed zero. Scheduling it is left to
the operator (for example launchd); acceptance is recorded in
`docs/releases/phase-4-acceptance.md`.
