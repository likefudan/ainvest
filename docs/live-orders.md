# Live orders, v1: owner approves each order with a passkey

Status: **code only, disabled by default.** Nothing here can place a real
order today:

- `start_runtime` still refuses production Live mode
  (`PRODUCTION_LIVE_DISABLED`).
- There is no Robinhood write client. rh-mcp's reviewed manifest denies every
  order tool, and changing that is a separate owner decision with its own
  review (P07-T0).
- `live.enabled` defaults to `false`, and the guard additionally needs two
  registered passkeys, a same-day arm file and no kill switch.

## Pipeline

```text
daily run -> signal -> sizing -> risk -> OrderProposal (agentic scope, order_hash)
  -> LiveOrderService.propose      APPROVAL_PENDING, request published to the site
  -> owner signs on trading.llmat.dev with a passkey (approve / reject)
  -> LiveOrderService.advance      Mac fetches the decision and verifies it itself
       APPROVED  -> fresh pre-trade risk -> guard preflight -> SUBMITTING (durable)
                 -> one guarded submit -> SUBMITTED | REJECTED | MANUAL_REVIEW
       rejected / invalid / expired -> terminal, nothing sent
```

| Module | Role |
| --- | --- |
| `approval/passkey.py` | Signed request format `ainvest-live-order-approval/1`, registry loading, py_webauthn verification, `webauthn+live` event |
| `approval/live_policy.py` | `LiveApprovalPolicy` (the swappable step), v1 `PasskeyPerOrderPolicy`, HTTP relay to the site |
| `approval/mandate.py` | Shadow mandate: records whether a v2 mandate *would* approve; never approves |
| `execution/live/settings.py` | `live:` settings, disabled unless complete |
| `execution/live/ledger.py` | One JSON record per order, written before every action |
| `execution/live/guard.py` | `PasskeyLiveGuard` (the `LiveGuard` installed into `start_runtime`) |
| `execution/live/service.py` | `LiveOrderService.propose` / `advance` |

## Trust model

The review site is a relay and is **not** trusted:

- The challenge the owner signs is SHA-256 of the canonical JSON of
  `{"format", "request", "decision"}`, where `request` is the object this Mac
  created: proposal id, `order_hash`, a 32-byte random nonce, expiry, RP ID and
  origin, and the order fields and context the owner reads. The Mac recomputes
  the challenge from its own stored request, never from what the site returns.
- Only passkeys in the local registry file count (same JSON shape as
  `.github/reviewer-passkeys.json`). py_webauthn checks type, origin, RP ID
  hash, challenge, user presence and user verification, and the signature.
  A non-zero signature counter may never repeat for a credential.
- A compromised site can withhold a request, hide a decision, or make an order
  invalid (it then stops, terminal, and the owner is alerted). It cannot
  approve, change the order the owner sees, or reuse a signature for another
  order.
- The relay token (Mac -> site) only publishes requests and reads decisions.

## After approval

- The approval is single-use: `APPROVED -> SUBMITTING` is written before the
  broker call. A record found in `SUBMITTING` after a restart goes to
  `MANUAL_REVIEW`, never to a second submit.
- An unknown submit outcome (timeout, disconnect, guard/runtime uncertainty)
  goes `SUBMIT_UNKNOWN -> RECONCILING -> MANUAL_REVIEW`. Automatic
  reconciliation by client order id (P07-T2) is not built yet.
- The guard re-checks, under a lock immediately before the one broker call:
  enabled, complete settings, registry with `min_passkeys` (at least 2), arm
  file naming today, no `KILL_SWITCH`, `webauthn+live` APPROVED bound to the
  hash, agentic account, DAY LIMIT, allowlisted symbol, unexpired, regular
  session, per-order and daily notional caps, daily order count.
- Cancellation is refused (P07-T5 not built).

## Settings (local, on the Mac)

```yaml
live:
  enabled: false                      # the only state that exists today
  site_url: https://trading.llmat.dev
  passkey_registry: ~/.config/ainvest/live-passkeys.json
  min_passkeys: 2                     # cannot go below 2
  approval_ttl_minutes: 30
  symbols: [AAPL]
  max_order_notional: "50"
  max_daily_notional: "100"
  max_orders_per_day: 1
  shadow_mandate:                     # optional, record-only
    mandate_id: mandate-2026-12
    valid_from: "2026-12-01"
    valid_until: "2026-12-31"
    max_order_notional: "50"
    max_daily_notional: "100"
    symbols: [AAPL]
    strategies: ["sma_crossover@1.0.0"]
```

Arming is a file `LIVE_ARMED` in the state directory containing today's
trading day (`YYYY-MM-DD`). It expires by itself the next day.

## Not done yet (before any real order)

1. Robinhood write client (P07-T0), which needs rh-mcp to expose order tools
   to a separately reviewed write profile. Owner decision; not started.
2. Second recovery passkey registered (the guard refuses with one).
3. Wiring into the daily run: build agentic-scope proposals from the real
   account, the live pre-trade check (`LivePretradeCheck`) on fresh
   Robinhood reads, a scheduler tick for `advance`, Telegram notice with the
   approval link.
4. P07-T2 reconciliation, P07-T3 fill monitoring, P07-T5 cancellation,
   P08-T14 authenticated startup confirmation, release attestations.
5. Gate 5 minimal live exercise, only with the owner's explicit go-ahead.

v1.5 (veto window) and v2 (mandate approval) need a new approval method beyond
`webauthn+live`. The schema, handoff and guard refuse that today
(IMPLEMENTATION_TODO rule 26); changing it needs an external security review
first.
