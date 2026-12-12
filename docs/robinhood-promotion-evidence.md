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

## 2. Agentic-account binding — partially available

`get_accounts` exposes `agentic_allowed`, `state` and deactivation flags, and
`ainvest-robinhood-account` already provisions exactly one active Agentic
account into an owner-only secret file. `get_portfolio`,
`get_equity_positions` and `get_equity_orders` take `account_number` as input
but do not echo it in the result, so binding can only be *request-bound*: the
read was issued with the provisioned number, and a fresh `get_accounts` in the
same snapshot still shows that number as the single active Agentic account.
Whether request-bound evidence is acceptable for Paper promotion is an owner
review question (see "Owner decisions" below). Not implemented here.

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
instrument ID supplied once; making that automatic requires adding the
allowed, non-mutating `search` read to ainvest's named read projection, which
is a reviewed P06-T0 scope change left for a follow-up. The penny tick assumes
instruments priced at or above USD 1; sub-dollar instruments should not be
added.

## Owner decisions needed before Part 2 can be claimed

1. Accept request-bound account binding (section 2) for Paper promotion, or
   require something stronger.
2. ~~Choose the identity source~~: decided 2026-12-12, operator-reviewed table.
3. `DEC-012` risk limits remain required; without them every Paper proposal is
   rejected even with all three proofs.
