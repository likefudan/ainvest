# Daily Paper run on real data

`ainvest-daily-paper` runs the whole chain once per trading day on the
operator's Mac:

```text
Robinhood reads (pinned rh-mcp read projection)   SEC EDGAR capture
  quotes, tradability, search, daily bars, book    filings, XBRL facts, 8-K/Form 4 events
                         \                        /
                    Claude research (ResearchPacket, evidence-bound)
                                   |
                 strategy (isolated worker, SMA 20/50) -> sizing -> risk
                                   |
              Paper approval (owner policy) -> pre-trade risk on a fresh quote
                                   |
                  PaperBroker fill -> persistent virtual Paper account
```

Execution is PaperBroker only. No module on this path imports a write client,
and the Robinhood gateway in use is the read projection, so there is no live
path to switch on by configuration.

## Owner decisions (2026-12-13)

| Question | Decision |
|---|---|
| Approval for each Paper order | `approval: paper_auto`: approved automatically, marked `paper_auto` on every trade. `pending` stops each order at `APPROVAL_PENDING`. |
| Paper account basis | Standalone virtual account (default USD 10,000) whose fills accumulate across days, valued with real promoted quotes. Not a mirror of the Robinhood account. |
| Scheduling | launchd LaunchAgent on the Mac (no self-hosted runner). |
| First strategy | The reference SMA 20/50 crossover until DEC-011 picks another. |

## What a run does

1. **Precheck, before any read**: regular session open, at or after 10:00
   America/New_York, and no run yet today. Otherwise it prints a `skipped`
   report and exits without opening the gateway.
2. **Proofs**: quotes, tradability and `search` for the watchlist and every
   holding; session and identity proofs as in the Gate 4 rehearsal. A holding
   that cannot be promoted stops the whole run (it could not be valued).
3. **Reads**: 60 completed daily sessions (`interval=day`,
   `bounds=regular`, `adjustment_type=split`; today's forming bar is
   dropped), the price book, and an SEC capture when the watchlist entry has a
   `cik` and the SEC contact is set.
4. **Research** per symbol with `claude-opus-5-5`, required tools `quote`,
   `history`, `indicators`, `concentration`. The archive is written to
   `research/<date>/<SYMBOL>.json`. Monthly list-price spend is tracked in the
   account file; a symbol is skipped when the worst case (two attempts at the
   full token ceiling, about USD 0.42) would exceed
   `monthly_research_budget_usd`.
5. **Paper flow**: quotes are re-proved right before the flow (research takes
   longer than the 15 s quote limit), strategy state is loaded per symbol,
   pre-trade risk re-reads a fresh quote and evaluates at its receive time,
   the fill uses that quote. Duplicate rules see the last day's Paper
   submissions; the kill switch is real (see below).
6. **Account**: fills are applied (average cost; 10 bps fee), the new
   strategy state is saved, the report is written to `reports/<date>.json` and
   appended to `reports/history.jsonl`, and macOS shows a one-line
   notification.

With SMA 20/50 the first run per symbol only initialises the strategy state
(`SMA_RELATIONSHIP_INITIALIZED`); trades happen only on later crossovers,
which are rare. Most days end in `HOLD`/`SMA_NO_CROSS`.

## Files on the Mac

| Path | What |
|---|---|
| `~/.config/ainvest/daily-paper.yaml` | Watchlist, approval, opening cash, budget (`config/daily-paper.example.yaml`) |
| `~/.config/ainvest/risk-rules.yaml` | Operator risk limits (DEC-012); every watchlist symbol must be allowlisted |
| `~/.config/ainvest/instrument-reference.yaml` | Reviewed instrument identities (`ainvest-instrument-reference`) |
| `~/.config/ainvest/staging.env`, `secrets/` | Read-account binding, as for the Gate 4 rehearsal |
| Keychain `ainvest-anthropic-api-key` | Anthropic API key (research) |
| Keychain `ainvest-sec-contact` | SEC User-Agent contact, e.g. `Name you@example.com` |
| `~/Library/Application Support/ainvest/daily-paper/` | `paper-account.json`, `research/`, `reports/` (all 0600, dir 0700) |
| `~/Library/Logs/ainvest/daily-paper.log` | One line per launch |

Add the two Keychain items once (the value is prompted, never echoed):

```sh
security add-generic-password -U -s ainvest-anthropic-api-key -a ainvest -w
security add-generic-password -U -s ainvest-sec-contact -a ainvest -w
```

## Install

```sh
cd ~/codebase/ainvest
git pull
./scripts/dev setup && ./scripts/dev broker-install
deploy/macos/install.sh            # deploy/macos/install.sh --remove to stop
```

The job fires every 30 minutes (and once after wake); only the first launch
after 10:00 ET on a trading day does work.

## Operating

* **Stop new Paper orders now**: `touch ~/Library/Application\ Support/ainvest/daily-paper/KILL_SWITCH`.
  Pre-trade risk then rejects every order (research and reports continue).
  Remove the file to resume.
* **Stop everything**: `deploy/macos/install.sh --remove`.
* **Start the account over**: move `paper-account.json` aside; the next run
  opens a new one with `opening_cash`.
* **Run now** (in session, after 10:00 ET): `bash deploy/macos/run-daily-paper.sh`.

## Known limits

* `daily_realized_pnl` and turnover come from the virtual account's own trades
  today; there is no intraday mark-to-market beyond the run itself.
* Research spend uses list prices and the token counts the API reports.
* Without the SEC contact or `cik`, research sees an explicitly partial, empty
  filings view and no SEC events.
* Real AI in scheduled research is the owner's Gate 2 call; this runner is how
  it is exercised, and the archives in `research/` are the evidence.
