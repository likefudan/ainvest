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

## 3. Canonical instrument identity — not available from the pinned surface

`InstrumentIdentity` needs instrument ID, symbol, exchange MIC, currency,
asset type, identity timestamp, tradability, price tick and quantity
increment. The pinned reads supply only instrument ID (via `search`), symbol,
tradability flags and a country code. No allowed read supplies listing MIC,
trading currency, tick size or quantity increment. Options:

- **A. Operator-reviewed static reference** for each allowlisted symbol (MIC,
  currency, tick, increment), joined to Robinhood's instrument ID and symbol at
  read time; any mismatch or missing row fails closed. Smallest change, no new
  provider surface, but the reference must be reviewed when the allowlist
  changes.
- **B. Wait for a provider instrument-detail tool.** The `rh-mcp` drift
  automation will surface any new tool as default-denied; it would then need
  its own review and a deliberate pin update.
- **C. Second reference-data provider.** Adds a new dependency and secret, and
  conflicts with the "no alternative provider" rule unless scoped to identity
  only.

## Owner decisions needed before Part 2 can be claimed

1. Accept request-bound account binding (section 2) for Paper promotion, or
   require something stronger.
2. Choose the identity source (section 3). Recommended: option A.
3. `DEC-012` risk limits remain required; without them every Paper proposal is
   rejected even with all three proofs.
