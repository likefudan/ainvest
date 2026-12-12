# Phase 4 Acceptance — Robinhood Reads Promoted into Paper (Gate 4)

**Decision / task:** `P06-T3` (with `P06-T2` Part 2)  
**Automated gate status:** **passed** (CI on the merging PR)  
**Release acceptance status:** **pending operator rehearsal**  
**Acceptance candidate date:** 2026-12-12  
**Acceptance baseline:** squash commit of the PR that adds this file

## Scope

Gate 4 proves that real, pinned Robinhood **reads** can drive the existing
Paper pipeline without gaining any trading authority:

1. ainvest opens only its named read projection of the reviewed `rh-mcp`
   v0.4.4 manifest (`2026.09.30`): 11 reads, now including `search`;
2. a quote is promoted only with a verified regular-session proof (XNYS/XNAS
   calendar) and a verified canonical-identity proof (operator-reviewed
   reference row + same-snapshot provider observation + tradability);
3. the portfolio is promoted only from a request-bound account snapshot,
   holding only cash and promoted equities, Paper-scoped, with buying power
   capped at cash;
4. sizing and risk use the operator's risk file (`DEC-012`, fail closed when
   missing or invalid) and the reference row's increments and sector; and
5. `run_paper_flow` always uses `PaperBroker` (`write_port` is never set).

This gate grants no Live authority. There is no Robinhood write client, no
order tool in the projection, no live quote fallback and no change to the
`RejectingLiveGuard`. Passkey/WebAuthn and Live execution remain Phase 7.

## Capability audit

`tests/contract/execution/test_gate4_capability_audit.py` classifies every
tool in the pinned manifest against ainvest's projection and proves:

- the reviewed class sizes: 10 denied trading tools, 11 provider mutations,
  20 other denied tools (alerts, SEC filings, non-mutating extras), and an
  11-read projection;
- no public adapter method names an unreachable capability;
- the private read path refuses every unreachable capability name with
  `CAPABILITY_DENIED` before any gateway invocation; and
- the Gate 4 rehearsal and promotion modules reference no unreachable
  capability.

## Automated evidence

| Evidence | Test |
| --- | --- |
| Session proof | `tests/unit/execution/robinhood/test_session_proof.py` |
| Identity proof and reference tool | `tests/unit/execution/robinhood/test_identity_proof.py`, `test_instrument_reference_tool.py` |
| Exact-match `search` mapping | `tests/unit/execution/robinhood/test_instrument_search.py` |
| Request-bound account binding | `tests/unit/execution/robinhood/test_account_binding.py` |
| Risk config file | `tests/unit/risk/test_config_file.py` |
| Promotion → PaperBroker fill | `tests/integration/test_robinhood_promotion.py` |
| Rehearsal stops at approval, fails closed | `tests/integration/test_gate4_rehearsal.py` |
| Capability audit | `tests/contract/execution/test_gate4_capability_audit.py` |

```bash
uv run --locked pytest -q \
  tests/contract/execution/test_gate4_capability_audit.py \
  tests/integration/test_robinhood_promotion.py \
  tests/integration/test_gate4_rehearsal.py
```

## Operator rehearsal (required to close the gate)

Run once on the Mac that holds the Read Broker credential, during regular
session hours, with untracked files:

```bash
uv run --extra broker ainvest-gate4-rehearsal \
  --env-file ~/.config/ainvest/staging.env \
  --secrets-dir ~/.config/ainvest/secrets \
  --risk-config ~/.config/ainvest/risk-rules.yaml \
  --instrument-reference ~/.config/ainvest/instrument-reference.yaml \
  --research-packet research.json --symbol <SYMBOL> \
  [--strategy-state state.json]
```

Accept when the JSON report shows `read_only: true`,
`execution: "paper_not_submitted"`, all three proofs verified, and a terminal
state of `APPROVAL_PENDING` (or a documented fail-closed code that the
operator agrees is correct, such as a risk rejection). Record the date, the
report's digests and terminal state here; never paste account values.

| Date | Symbol | Terminal state | Manifest digest | Operator |
| --- | --- | --- | --- | --- |
| _pending_ | | | | |

## Known limits

- Realized P&L is not in the read projection; the rehearsal assumes zero and
  says so in the report. This is acceptable only because it never submits.
- ETFs fail closed until the reference records leveraged/inverse status.
- Positions beyond the first page fail closed.
- A real-model research packet (Gate 2, `DEC-009`) is still open; the
  rehearsal accepts any validated packet file.
- Scheduling is left to the operator (for example launchd).
