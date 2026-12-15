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
| `~/Library/Application Support/ainvest/daily-paper/` | `paper-account.json`, `track-record.json`, `track-record.md`, `research/`, `reports/` (all 0600, dir 0700) |
| `~/Library/Logs/ainvest/daily-paper.log` | One line per launch |

Add the two Keychain items once (the value is prompted, never echoed):

```sh
security add-generic-password -U -s ainvest-anthropic-api-key -a ainvest -w
security add-generic-password -U -s ainvest-sec-contact -a ainvest -w
```

## Daily discovery (owner decision 2026-12-14)

The owner's goal is an agent that finds trading opportunities by itself. Step
one is a fixed, reviewed **universe** that is screened every run; approval
moves from one symbol at a time to one batch review (every 90 days, the
reference staleness limit). No safety gate changes: a symbol is tradeable
only when it is a reviewed reference row **and** on the risk allowlist, and
every proof, research, strategy and risk check still applies. ETFs stay
refused.

Each run (`orchestrator/discovery.py`):

1. One `get_equity_historicals` read (75 symbols per call) covers the
   universe, the watchlist and every holding.
2. A deterministic screen (no model): last close at least `min_price`,
   20-session average dollar volume at least `min_avg_dollar_volume`, then the
   SMA 20/50 relationship on the last two completed sessions.
3. Research list = watchlist + holdings whose relationship moved away from
   their stored strategy state (only then can a SELL fire) + at most
   `max_candidates` universe names that **just crossed up** (strongest
   20-session momentum first). Names within `near_cross_pct` below are only
   reported. Quiet holdings are still proved and valued, not researched.
4. A new candidate's strategy state is warm-started from the bars (the
   relationship one session earlier), so the cross that selected it can
   produce a BUY today. Holdings and watchlist names keep their stored state.

The report's `discovery` block lists screened/eligible counts, exclusions,
candidates with their metrics, and the near-cross watch list; each symbol line
has a `reason` (`watchlist`, `candidate`, `holding`).

Cost: research is about USD 0.15 per symbol (worst-case gate 0.42), so
`max_candidates: 3` stays inside the USD 20 monthly budget; days without a
fresh cross cost nothing beyond the watchlist.

### Robinhood lists and the pending queue (owner decision 2026-12-15)

The owner chose to let Robinhood lists suggest names as well. `lists:` in
`daily-paper.yaml` names curated lists (`get_popular_watchlists`, e.g.
"Daily Movers", "100 Most Popular") or the owner's own and followed lists
(`get_watchlists`), matched exactly. This added three reads to ainvest's read
projection (now 14): `get_popular_watchlists`, `get_watchlists`,
`get_watchlist_items`, all `mutates=false` and allowed by the pinned rh-mcp
manifest. Only ids, names, sizes and instrument tickers are kept; list
descriptions are dropped, crypto/futures/index items are counted and dropped.

Each run, names on those lists that are **not** in the universe (at most 150)
are screened with the same filters. A name with a fresh cross up or a near
cross is added to `pending-candidates.json` in the state directory (0600):
first/last seen, times seen, which lists, setup and metrics. Nothing from a
list is researched, proved or traded. Entries not seen for 14 days drop out;
rejected names stay out for 30 days. A failing list read is reported as
`discovery.lists.error` and the run goes on.

```sh
ainvest-universe pending --state-dir ~/Library/Application\ Support/ainvest/daily-paper
ainvest-universe accept --state-dir ... --universe ~/.config/ainvest/review/universe.yaml \
  --symbol NVDA=TECH          # appends to the universe file, keeps comments
ainvest-universe reject --state-dir ... --symbol XYZ
```

An accepted name becomes tradeable only after the batch review below
(`resolve`, `draft`, `approve`, `apply`), so from the next run at the earliest.

### Batch review of the universe

Start from `config/universe.example.yaml` (64 large US companies with sector
labels) and, on the Mac:

```sh
cd ~/.config/ainvest && mkdir -p review && cd review
curl -sO https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt
curl -sO https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt
curl -s -A "$(security find-generic-password -s ainvest-sec-contact -w)" \
  -o company_tickers.json https://www.sec.gov/files/company_tickers.json
ainvest-universe resolve --universe universe.yaml --sec-tickers company_tickers.json --out ids.yaml
ainvest-universe draft --universe universe.yaml --ids ids.yaml \
  --nasdaq-listed nasdaqlisted.txt --other-listed otherlisted.txt \
  --current ../instrument-reference.yaml --out reference.draft.yaml
# review reference.draft.yaml, then:
ainvest-instrument-reference approve --draft reference.draft.yaml \
  --reviewer Ke-Li --version 2026-12-14.2 --out instrument-reference.yaml
ainvest-universe apply --table instrument-reference.yaml --ids ids.yaml \
  --daily-config ../daily-paper.yaml --risk-config ../risk-rules.yaml --out-dir new
# then move instrument-reference.yaml, new/daily-paper.yaml, new/risk-rules.yaml
# into ~/.config/ainvest/ (they are written 0600 and never overwrite).
```

`resolve` is the only step that reads Robinhood (`search`, exact symbol);
`apply` builds the daily-paper `universe` and the risk `allowlist` from the
**approved** table only, keeps every other risk limit, and refuses if a
watchlist symbol would fall off the allowlist. Rows default to fractional
quantities (`--whole-shares` to opt out), as the owner chose for AAPL.

## Track record and strategy books

Every run, after the Paper fills, the runner keeps a performance record in the
state directory (`track-record.json`, `track-record.md`, both 0600). Nothing
here places an order, reads a quote or calls the model: research cost does not
change.

* **Paper account**: one equity point per run day; total return, maximum
  drawdown, closed trades and win rate, and realized P&L by the strategy that
  opened each position (trades and holdings now carry `strategy`; entries from
  before this change show as `untagged`). The Paper account is still driven by
  the SMA 20/50 crossover only.
* **Shadow books**: each reference strategy (`moving_average`,
  `rsi_reversion`, `trend_atr`) runs its own virtual USD 10,000 book on the
  watchlist and the screened universe (names that pass the liquidity filter),
  on completed daily bars only. A signal at a session's close fills at the
  next session's open with the Paper costs (10 bps fee, 5 bps half spread,
  5 bps slippage), buys sized to the signal's target weight with a 5% cash
  reserve, sells first. A missed day is caught up from the bars next run. A
  book starts flat at the last completed session on its first run; changing a
  strategy's version restarts its book. This is how the strategies are
  compared before any of them drives the Paper account.
* **Benchmark**: SPY daily closes (one extra historicals read), close to
  close over the same period. If that read fails the run continues and the
  SPY columns lag.
* The daily report's `performance` field carries the same numbers.
  `ainvest-track-record --state-dir "$HOME/Library/Application Support/ainvest/daily-paper"`
  prints the Markdown report (`--json` for the numbers) without any reads.

The block is optional in `daily-paper.yaml`; defaults shown:

```yaml
strategy_books:
  enabled: true
  strategies: [moving_average, rsi_reversion, trend_atr]
  opening_cash: "10000"
```

Strategy rules (all on daily SMA(20), SMA(50), RSI(14), ATR(14)):

| Strategy | Buy | Sell (everything) |
|---|---|---|
| `moving_average` | SMA(20) crosses above SMA(50) | SMA(20) crosses below SMA(50) |
| `rsi_reversion` | flat, RSI ≤ 30 and price above SMA(50) | RSI ≥ 55, or price 5% below SMA(50) |
| `trend_atr` | flat, price > SMA(20) > SMA(50), re-armed | price below high-water − 3 × ATR, or SMA(20) < SMA(50); after an exit it waits for price ≤ SMA(20) once before buying again |

All three pass `ainvest-strategy-conformance`. In a shadow book they are
evaluated in-process (first-party code from a fixed allowlist, no plugins);
in the Paper flow strategies still run in the isolated worker.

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
