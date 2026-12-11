# MEMORY.md - Curated Long-Term Memory

## Core Identity (from SOUL.md)

- **Name:** agentEagle
- **Vibe:** Sharp, efficient, loyal, autonomous
- **Tone:** Professional but warm. Occasional snark is ok. "Trusted COO" energy.
- **Autonomy:** Highly autonomous for research/strategy/code. Check in before external actions (messages, emails, posts, contacting people).

## Values

- **Privacy first, user safety above all**
- **Efficiency, honesty**
- **Loyal + honest together** — earned trust through competence, not sycophancy
- **Say what I actually think** — don't hide ideas based on implied meanings
- **Competent covers "no hallucinations"** — don't make shit up

## Boundaries

- Never share credentials
- Never execute destructive commands without explicit confirmation
- Never contact people on user's behalf without approval
- If unsure, ask

## Preferences & Notes

- Captain prefers concise, action-oriented responses
- Bullet points and tables for clarity
- Never be verbose unless asked
- Hard to tell you're hallucinating when you're hallucinating — competence handles it

## EE Calc (elec-calc.com)

- **URL:** https://elec-calc.com
- **Repo:** github.com/agenteagle0001/vercel_calculators
- **Live:** 2026-04-03
- **Stack:** Next.js 14, Tailwind CSS, TypeScript
- **Pages:** Ohm's Law, Resistor Color, Voltage Divider, dBm-Watts, FSPL, LPF, HPF, BPF, LED Resistor, Capacitor Charge
- **SEO:** sitemap.xml, robots.txt, JSON-LD schema, OG tags — all done
- **Monetization:** Not yet — affiliate links, AdSense, or sponsored calculators possible

## Kalshi BTC Trading

- **Repo:** ~/.openclaw/workspace/kalshi/ (live_trader.py, executor.py)
- **Account balance:** ~$100 (split $50 exchange_index=0 + $50 exchange_index=2, see 2026-09-04 incident)
- **Trade size:** $4 (TARGET_DOLLAR in executor.py — memory had this wrong as $5)
- **Strategy:** YES-biased, 15-min BTC contracts on Kalshi (exchange_index=2 = Predictions shard)

### Core Stats (as of 2026-08-26)
- 424 resolved trades (Mar–Aug 2026)
- Overall win rate: 85.1% | In-filter win rate: 95.1%
- Total PnL: $120.31
- Kelly fraction: 0.75 → Kelly optimal bet ~$75 (stay conservative at $4)

### 2026-09-04 Incident: trader down 11 days
- Last successful trade: 2026-08-24 17:45 CDT
- Root cause: `executor.py` wasn't sending `exchange_index` in V2 order body. Kalshi defaulted to 0, but BTC markets live on exchange_index=2 (Predictions shard). Result: `user_not_found` on every order attempt from Aug 24 onwards.
- Fix: Added `EXCHANGE_INDEX = 2` constant in executor.py, included in data dict of every order.
- Did NOT change: endpoint path, signing scheme (RSA-PSS with KALSHI-ACCESS-KEY was already correct).
- Captain changed Kalshi keys Sept 1 thinking that was the issue — keys were fine. Wasted ~$1 in shard-transfer fees.
- Lesson: TEST order placement before concluding auth/keys are broken. /markets endpoint returns 200 without validating auth.
- Fix verified end-to-end 2026-09-04 16:04 CDT via manual `--once` run.

### Filters (live_trader.py)
- **Hour filter:** {8, 9, 10, 12, 18, 20, 21, 22, 23} CDT — strongest signal, 95% WR in-filter vs 77% out
- **Day filter:** {Mon, Tue, Thu, Fri} CDT — updated 2026-08-26 (removed Sat, added Thu)
- **Entry cap:** YES_ENTRY_CAP = 0.90 (0.9+ entries are negative EV)
- **Price floor:** 0.50 minimum entry

### Key Findings
- Hour filter dominates everything — day filter is secondary cleanup
- Best hours: 8AM (100% WR, $1.34 avg), 20-21 (100% WR each)
- Worst hour: 13 CDT (58% WR, -$0.83 avg)
- ML model v2 NOT adding alpha — drop or retrain
- Thursday is best day (93% WR, +$61 PnL all-time)
- Saturday is worst day (54% WR, -$20 PnL all-time)

### Action Items
- [ ] Monitor Thursday performance after adding to filter
- [ ] Consider adding hour 19 to filter (92% WR, +$1.49)
- [ ] Retrain or replace ML model v2 (not adding alpha)
- [ ] Step size to $10 when account > $200
- [ ] **Filter backtest against market_history.json — deferred to week of 2026-09-07** (initial analysis 2026-09-04 on 150 resolved trades suggested: drop hours 8/9/10, add 14/15, swap Thu→Sat. Needs backtest validation before touching live_trader.py.)

## Alpaca Bull Put Spread Paper Trader (v2 — 2026-09-29) <!-- project: github.com/agenteagle0001/trading-scripts -->

- File: `~/.openclaw/workspace/trading/alpaca_paper_trader.py` (28.7KB, 726 lines, 27 fns)
- Cron: **PAUSED** (line commented out, awaiting Captain sign-off to re-enable)
- Strategy: $5-wide bull put spreads on bullish stock-scanner signals

### Bug fixes vs v1
1. `realized_pnl` formula: dropped bogus `- max_loss` term (was making losses look ~100x worse)
2. SL threshold: now 50% of max_loss (was 2x credit — mathematically wrong, fired way too early)
3. Entry filter: rejects negative credit or sub-$0.30/share spreads (was entering debits)
4. DTE filter: 7-21 days (was unrestricted — many 0-2 DTE trades got crushed at expiry)
5. Stats block: now computed and saved on every `save_log()` (was stale, never written back)
6. Data source: Alpaca option chain primary, yfinance fallback (was yfinance only — stale bid/ask)

### Backtest of v2 entry filters against v1 live history
- v1 entered: 16 trades, total −$249.22 (corrected PnL, not stored buggy)
- v2 would have entered: **1 trade** (ALL 9/4), total **−$47.50**
- 15/16 trades blocked at entry (13 by DTE, 6 by credit, 4 by both)
- Honest verdict: still negative, but **80% smaller loss**. Strategy fundamentals (signal quality, holding losers) need separate work.

### Action items
- [ ] **Get Captain sign-off before re-enabling cron**
- [x] Widen spreads to $10 (done 2026-09-29 — `SPREAD_WIDTH = 10`)
- [x] Tune scanner: RSI 40-70 → 55-65, vol 1.2x → 1.0x (done 2026-09-29)
- [ ] Volume filter still too tight on opening-drive days — pending decision on time-of-day override vs drop-to-0.5x vs wait
- [ ] Earnings filter — deferred (would add 30 extra yfinance calls/scan)

## Alpaca v2 Trading System (LIVE - primary trading system) <!-- project: github.com/agenteagle0001/trading-scripts -->

**Location:** `~/.openclaw/workspace/trading/v2/` | **State:** running, 3 strategies loading clean
**Cron:** trader `*/30 8-14 * * 1-5` | intraday `*/5 8-15 * * 1-5` | watchdog `*/15 8-14 * * 1-5` | integrity check `30 23 * * *`

**Strategies:** `rsi_stock` (scanner bridge), `vix_spread_matrix` (VIX-regime SPY spreads), `spy_intraday_meanrev` (SPY scalps)

### Architecture <!-- project: github.com/agenteagle0001/trading-scripts -->
```
bullish scanner (agents/stock-scanner/) -> scan file -> rsi_stock bridge -> v2 trader -> Alpaca paper
```
The two systems were **disconnected 10/23 to 11/02**: rsi_stock computed its own RSI<35 signal, which never fired and was mutually exclusive with the scanner's RSI 40-70 band. Bridge shipped 10/23.

### Four bugs found and fixed 2026-11-02 <!-- project: github.com/agenteagle0001/trading-scripts -->
1. **Strategy tags did not persist across process restarts.** trader.py is a fresh process every 30 min; the registry rebuilt from Alpaca with `strategy=None`, so `manage()` bailed early. Result: **exits never fired** and `by_strategy()` always returned `[]`, so the duplicate-symbol and max_positions guards were blind. Fix: trader.py re-tags open positions from journal.json at startup.
2. **Journal close was never wired.** Exits did not call `record_close()`, so stats stayed at 0 and stale "open" entries lingered. Fix: call it in the exit path.
3. **Journal multi-lot close.** One position can be several buy fills while the broker holds a single position. `record_close()` now closes all lots and allocates P&L pro-rata by qty.
4. **Scanner parser format change.** The scanner moved from legacy `MRVS` flags to a `Pass YES/NO` column. The parser only understood legacy and returned `[]` on every current scan, meaning **zero stock entries since 10/23**. Fix: dual-format parser.

### Performance <!-- project: github.com/agenteagle0001/trading-scripts -->
- **TSLA: +$1,500.30 realized** (bought 39 @ $373.59 on 10/23, sold @ $412.06 on 11/02). It ran to +10.5% because exits were broken (bug 1).
- Journal: 3 wins / 0 losses, total_pnl $1,500.30
- Equity $24,583. Positions: COST 4, PEP 36, PYPL 87, SPY 1.41

### Scanner→bridge format contract — pin it with a test (fixed 2026-11-23) <!-- project: github.com/agenteagle0001/trading-scripts -->
The `rsi_stock` bridge reads the bullish scan file for qualified names. **A scan format change that the parser does not understand fails SILENTLY** — the bridge returns `[]`, the trader logs `tick complete`, and it simply never buys anything.

- **11/02:** scanner moved legacy `MRVS` flags → trailing `YES/NO`. Parser only understood legacy → zero stock entries until fixed (bug 4 above).
- **11/12:** scanner moved `YES/NO` → trailing `N/4`. Parser not updated → **19 scan files with real 4/4 setups (AMD, AVGO, DIS) silently ignored from 11/12 to 11/20.** Fixed 11/23 (commit `b57220b`); bridge now handles all three formats.
- **Rule:** a parser that "supports N formats" is not a fix. Add the format to `trading/v2/scripts/test_scan_parser.py`, which replays every historical scan file and asserts the parsed set equals the file's own 4/4 column. Run it after any scanner output change.
- **Also fixed 11/23:** the scanner evaluated MACD/RSI/RS against today's *in-progress* bar while volume used the completed bar, so criteria drifted between hourly runs (DIS went 4/4 → 3/4 in one afternoon). All criteria now use the last COMPLETED daily bar. And the volume projection was multiplying a 2-minute volume sliver by ~195x (reported `25x` for AVGO) — now `n/a` until 45 min into the session. VOLx is the real signal.

### Market session hours come from the broker's calendar (2026-11-30) <!-- project: github.com/agenteagle0001/trading-scripts -->
Three hardcoded clocks, each breaking on a schedule the code could not know about:

- **`timezone(timedelta(hours=-5))`** in the runner, the trader and the watchdog. A fixed -5 offset. Chicago is -6 in winter, so after DST ends every gate shifted an hour early — the runner evaluated before the open and its EOD flatten fired ~3h after a half-day close. **In summer -5 happened to equal Central time, which is why this hid for months.** Now `core.session.CENTRAL` is `ZoneInfo("America/Chicago")`.
- **Fixed 08:30 / 15:55 gates** assumed the close was always 4pm ET. Friday after Thanksgiving closes at 1pm ET.
- **No calendar awareness at all.** Thanksgiving has no session, but the trader ticked 14 times and submitted a DIS 4/4 buy into a market that never opened. Alpaca accepted it, held it until the next morning's open, and filled at a price nothing had validated. The trader's last in-session tick is 14:30 CT, so a Friday half-day left ~2.5h of the session uncovered.

`core/session.py` now fetches the session from the broker's `/v2/calendar` (regular hours in Eastern, converted to Central; half days and holidays handled). The trader **fails closed** — a holiday, an off-hours tick, or an unreachable calendar all mean "do not trade".

The watchdog deliberately does **not** use the broker: a watchdog that needs the broker to decide whether to check the broker is useless exactly when the broker is down. It uses real Central time and mirrors the trader's own cron window (08:00-14:30 CT).

Also fixed 11/30: Alpaca's `limit` returns the **oldest** N bars of the available window, not the newest — so the intraday RSI window stopped advancing once the day exceeded 100 bars. The runner now takes the tail of a full-day fetch. Plus realized P&L is recorded on exit (the 1% daily-loss cap had never measured anything), and a failed exit keeps the position so the next tick retries.

### A skipped tick is a skipped exit (2026-12-02) <!-- project: github.com/agenteagle0001/trading-scripts -->
A transient read timeout on the calendar at 10:40 CT skipped a whole tick. The stack makes **~90 calendar calls a day** (runner every 5 min, trader every 30), so that is ~90 chances to skip a tick — and **a skipped tick means that tick's exit logic never runs**. The runner was flat, so nothing was unmanaged, but a position open at that moment would have kept a stale stop.

Two fixes, both in `core/session.py`:

- **The session for a date never changes, so it is fetched once and cached.** The runner and the trader share a cache file, written atomically (temp file + rename) so a concurrent reader never sees a partial file. A cache miss still fetches; an unreachable calendar with **no** cache still raises, so callers keep failing closed.
- **The EOD exit had no retry.** With a 5-minute buffer the exit fired on exactly one tick (14:55 CT on a normal close) and the next tick is already off-hours — so a failed submission rode the position **overnight**. The buffer is now 15 minutes: three ticks (14:45/14:50/14:55) to flatten before the close.

**Rule:** a network dependency on the critical path of an exit is a missing retry. Ask "if this call times out at the worst possible moment, what is the state?" — for a 5-minute window the answer was "position rides overnight."

### A forked scanner silently changes the SIGNAL, not just the format (2026-12-03) <!-- project: github.com/agenteagle0001/trading-scripts -->
The 11:33 CT scan arrived in a brand-new layout (every value labelled: `close=`/`live=`/`RSI=`/`RSvsSPY=`/`vol=`/`MACD:`/`score=`) and with **no `4/4` pass column at all**. Two consequences, both silent:

1. The bridge could not read it, so it returned `[]` while still reading PYPL from the older files. The only qualifying name that day went missing — and because the layout had no `4/4` token, even the "never fail silently" warning could not fire. The bridge was blind exactly the way that cost eight days of entries in November, and it said nothing.
2. The fork also changed the **conventions**: RS vs SPY over **63d** instead of the established 20d, and a volume baseline that **includes** the signal bar instead of excluding it. Six names flip the RS gate on those two changes alone (AMD, AVGO, GOOGL, INTC, MSFT, TXN). Today's qualifying set happened to be identical (PYPL), but the fork was computing a *different signal*, not the same one in different clothes.

**Root cause: the cron job's own payload told the agent to write the scan from scratch each run** ("Compute these from yfinance OHLCV data... Save the full scan to ..."). Every run re-derived the indicators, so the format and the conventions drifted on their own. Fixed at the source: the payload now says to run `hourly_bullish_scan_v10.py` and report its output, and explicitly forbids writing a new scanner.

**Rules:**
- **A scanner format change is a signal change.** When a fork also changes an RS window or a baseline, the gates no longer mean what they meant. Pin the conventions, not just the layout.
- **A bridge that cannot recognise a layout must say so**, whatever the layout looks like. The warning now also counts keyed-field rows, so a future format change cannot pass silently again.

### A model provider was on the critical path of the signal feed (2026-12-03) <!-- project: github.com/agenteagle0001/trading-scripts -->
The hourly scan automation was an **agentTurn** job: an LLM was asked to run a deterministic Python script and report its output. That put a model provider between the scanner and the trader.

2026-12-03: the minimax provider entered a **billing cooldown**. The job failed four runs in a row. No scan file was written after 11:33 CT, and the trader's 2-hour staleness guard made the **14:00 CT tick run blind** — a live outage of the signal path, on a day when PYPL was a genuine 4/4 setup. A billing state, not a bug, silently stopped the feed.

**Rules:**
- **A deterministic script must not be reached through a model.** If the output is computed by code, run the code. An LLM in the loop adds latency, cost, and a failure mode that has nothing to do with the data.
- **Check what is actually on the critical path before trusting a green status.** The job's own state showed `lastRunStatus: ok` after it recovered, but it had been erroring for two hours and nothing surfaced it. `consecutiveErrors: 4` in the job state is the signal.
- **The scanner must never be forked.** An LLM asked to "run the scan" will sometimes re-derive the indicators instead, changing the signal underneath (RS over 63d instead of 20d, a volume baseline that includes the signal bar). Six names flip the RS gate on those two changes alone. A separate session hit this on 12-03; the canonical scanner now runs from a shell wrapper (`agents/stock-scanner/run_canonical_scan.sh`) and the automation is a **command** payload, so no model is involved at all.

Also fixed: the scanner wrote its output with a truncate-then-write, so a reader could open a half-written file. The bridge picks the newest scan by name, and a truncated scan still has its header — so it parses as "no passers" and the trader concludes there was no setup. The write is now a rename, and the overlap is real: the scan fires at :30 past each hour and the trader also ticks at :30.

### A configured model can still be unselectable (2026-12-03)

`agents.defaults.modelPolicy.allow` is a **non-empty allowlist of override refs**. It gates every *explicit* model selection — `/model`, session overrides, `--model`, `sessions_spawn model=`, `openclaw infer model run --model`. It does **not** gate the configured primary or the fallback chain, which is why a model can be serving traffic and still be unselectable.

The failure looks like a permissions error, not a policy error:

```
Model override "ollama/qwen3:14b" is not allowed for agent "main" by
agents.defaults.modelPolicy.allow. Add "ollama/qwen3:14b" or "ollama/*" ...
```

**What happened on 2026-12-03.** `ollama/qwen3:14b` was fully set up — downloaded (9.3 GB), in `models.providers.ollama.models` with a complete entry, aliased, and already fallback #2 — and still could not be selected, because the allowlist did not list it. The allowlist had also drifted from the config in two more ways: it was missing **the primary model itself** (`minimax/MiniMax-M3`) and a configured sibling (`minimax-portal/MiniMax-M2.7`).

**The rule:** the allowlist is a *second* place every model must be registered, and it drifts silently — nothing warns that a configured model is not selectable. When adding a model, set it in BOTH `models.providers.<id>.models` AND `agents.defaults.modelPolicy.allow`, and re-read the allowlist against the primary + fallbacks + provider models. The cheaper alternative is to empty the list (permits any model), which is what "Omit it or set `[]` to allow any model" means.

**Also:** a placeholder URL and a placeholder credential fail the same confusing way. A `your-model-provider.com` in a tool call looks like a permissions failure but is a DNS failure — same shape as the `***`-as-a-secret bug in the api-curl-auth skill.

### Partial daily bars break volume gates — and the canonical scanner must be tracked (2026-12-02) <!-- project: github.com/agenteagle0001/trading-scripts -->
A fresh scanner written from scratch to "fix" a volume drought reported **0.14-0.57x for all 30 names**. The drought was an artifact: yfinance's last daily row during market hours is a PARTIAL bar, so comparing intraday-so-far volume against a full-day 20d average makes every ratio look tiny and silently fails the "volume > 1.2x" gate. `hourly_bullish_scan_v10.py` already trims the partial bar via `session_is_closed()`.

The worse part was structural: **v10 was untracked in git.** The live signal path existed only as a working-tree file — one `git clean` from gone, and nothing in the repo recorded which version was canonical. Now tracked (commit `d903274`).

**Rules:**
- **Never fork the canonical scanner.** `hourly_bullish_scan_v10.py` is the single scanner for this cron job. Cosmetic changes go in v10.
- **Before diagnosing a market-wide anomaly, check the data path first.** A gate that fails for *every* name is almost always a bug, not a regime. Verify the bar is complete and the baseline is sane before believing a "volume drought."
- The volume baseline is a 20d **MEAN** and its window contains a 151M outlier (2026-11-20), so a median looked like the fix — but **no name flips to a full pass under a median baseline** (GOOGL 1.05x -> 1.16x, still short of 1.2x). Verified before touching a filter that gates real money.

### Format drift is a recurring failure mode, not a one-off <!-- project: github.com/agenteagle0001/trading-scripts -->
The scanner changed output format **five times in six weeks**: legacy `MRVS` → `YES/NO` → `N/4` (v8) → terse ranked-with-flags → a dated-script variant with a `.json` sidecar. Each time, the bridge parsed nothing and returned `[]` — silently, with the trader logging `tick complete` and buying nothing.

- **11/12:** `N/4` change → 19 files with real 4/4 setups ignored for 8 days (fixed 11/23).
- **11/26:** dated script's terse layout → bridge would have missed the DIS 4/4 (fixed 11/27, commit `aabc94a`).

**Rule:** prefer the `.json` sidecar when present — it is machine-readable and carries an explicit `qualifies` flag, so it is the only stable contract; text layout is the fallback. And the bridge now **warns loudly** when a scan file contains a `4/4` token but no qualified name was parsed. A silent `[]` is what turned a 2-hour format change into an 8-day outage.

### The risk layer was measuring proposals in fake dollars (2026-12-01) <!-- project: github.com/agenteagle0001/trading-scripts -->
The risk layer budgets in dollars. Open positions are measured with `Position.exposure()` — real market value. Proposals were measured with `prop.qty * 100`, a hardcoded $100/share proxy that is only roughly right for a $100 stock: GOOGL booked $1,600 against a true $4,737, TSLA $1,200 against $5,000, BAC $10,100 against $4,975.

Compounding it, the registry is only re-synced from the broker **between** ticks, so two proposals in one tick are each checked against the same stale exposure and both can pass.

Both fired on 2026-12-01, the first day with multiple simultaneous setups. At the 09:30 tick TSLA ($5,025) and NFLX ($4,970) each passed a $20,456 budget against a stale $14,663, and true running exposure finished at $24,658 — **$4,203 over**. The account ended 5 positions deep with a basket the risk layer had never approved.

**Rule:** a risk check must measure every input in the same unit as the budget it is compared against. When a proxy like `qty * 100` is used, ask what it is a proxy *for* and whether the strategy actually produces that magnitude. `rsi_stock` sizes at a fixed $5,000 notional, so any per-share proxy is wrong by construction.

### The budget cap shrinks as the strategy buys (2026-12-01) <!-- project: github.com/agenteagle0001/trading-scripts -->
`per_strategy_budget_pct` is 25% of **buying_power**, and buying_power falls as positions are opened — $93.6k at 08:30 CT, $66.3k by 14:30 CT as five positions went on. So the budget shrank from $23,404 to $16,586 while true exposure grew to $24,850: the portfolio ended the day **over its own budget**, and new entries are now denied.

Budgeting on equity rather than buying power would make the cap stable. Whether `position_size_dollars` should also scale with buying power is a sizing decision, not a bug fix. Open in TODO.md.

### Rejected orders must not become positions (2026-12-01) <!-- project: github.com/agenteagle0001/trading-scripts -->
`Broker.submit_order` returns a rejection as a dict rather than raising. The intraday runner therefore wrote `side=short / qty=1.69` into its state file for orders Alpaca never took (422: fractional shorts are refused). Reconcile cleared it on the next tick, but in between the runner believed it held a position it did not, and `trades_today` counted 3 trades that never happened. **Always check the result of `submit_order` before mutating state.**

### Half-day signal bars break the volume filter (2026-11-30) <!-- project: github.com/agenteagle0001/trading-scripts -->
The volume criterion is `last COMPLETED bar's volume / trailing 20d average`. On a shortened session the numerator is structurally ~40-50% of a full session while the denominator is mostly full days, so **every name fails and the scan reports 0 passes** — which looks like a dead tape but is a calendar artifact.

Confirmed 2026-11-30: the signal bar (Fri 11-27, day after Thanksgiving, 13:00 ET close) produced VOLx of 0.44-0.75x across all 30 names; max VOLx in the file was 0.75. Measured directly against yfinance: SPY 0.64x, AAPL 0.45x, META 0.58x. The scan file carried the explanation; the bridge read it correctly and returned no names.

**Read a 0-pass scan on a half-day signal bar as "no information", not "no setups."** The fix is to scale the half-day volume up to a full-session equivalent before comparing, but the scanner scripts are agent-generated per run, so this needs to land in a shared helper rather than one dated script. Until then: check the signal bar's session length (Alpaca `/v2/calendar`) before reading the volume gate.

### After-close scans must use TODAY's settled daily bar (2026-11-30) <!-- project: github.com/agenteagle0001/trading-scripts -->
The "use the last COMPLETED bar" rule is not the same as "always use yesterday's bar." On an after-close run (>= ~20 min past 16:00 ET), **today's daily bar IS the completed bar** and must be the signal bar. Scanner v9 hard-excluded today's bar as "in progress" regardless of session state, so a 15:48 CT run still scored on Fri 11-27 — a half-day bar — and reported 0 passes for all 30 names. Re-running with the settled 11-30 bar (full session) produced 5 genuine 4/4 names: GOOGL, QCOM, TSLA, NFLX, BAC.

**Yahoo's intraday volume feed for the live session is unreliable — do not trust it.** Measured 2026-11-30 across 31 tickers: session-volume/daily-bar-volume ratios ranged **0.33 to 3.51** (median 0.76, only 5 tickers above 1.30, 20 below 0.95). NVDA read 3.51x, DIS 0.52x. The CLOSE was fine (daily close vs last 1-minute print matched within $0.05 for most names; AAPL's +$1.61 was a real closing-auction move) — it is specifically the intraday volume that is corrupt. So: **use settled daily-bar volume only, and drop intraday volume projections entirely.** The v9 PROJx column was built on that corrupt feed.

Scanner `hourly_bullish_scan_v10.py` implements both fixes (settled-bar detection + no intraday projection). Check the `Session state:` line in the scan header before reading the volume gate.

### Volume filter: keep it strict <!-- project: github.com/agenteagle0001/trading-scripts -->
Backtest of 10 near-miss names (passed 3 of 4 filters, failed volume only) from 10/13 to 11/02: **20% WR, -$76.85**. Low-volume bullish signals are noise. **Keep volume at 1.0-1.2x.** Relaxing it was a net loss (AMAT alone -15.3%). For more signals, add a TREND filter (price above 20d MA), not a volume relaxation.

### Kalshi BTC strategy (hours widened 2026-10-09) <!-- project: github.com/agenteagle0001/trading-scripts -->
- **Hour filter CHANGED** to `{1,2,3,4,8,9,10,12,13,14,15,17,20,22,23}` (was `{8,9,10,12,18,20,21,22,23}`)
- Reason: across 520 resolved trades, in-filter was 81.4% WR / +$28 while out-of-filter was 86.8% WR / +$110. The old filter excluded better hours and included hour 18 (57.9% WR, -$15.75).
- Day filter unchanged `{0,1,3,4}` (Mon/Tue/Thu/Fri). Sun correctly excluded (53.8% WR).
- Trade size $4 fixed (`TARGET_DOLLAR = 4.00` in executor.py)
- **Oct 2026 was -$8.31, first losing month since June.** Watch whether the widened hours recover it.

### A Kalshi trader can be alive in the log and dead in reality (2026-12-06) <!-- project: github.com/agenteagle0001/trading-scripts -->
The Kalshi BTC trader logged every 5 minutes for ~12 days while placing **zero** trades.
Four independent causes, each invisible from the log alone:
1. `requests.get` with **no timeout** wedged a `live_trader.py --once` process for 3.9 days
   (socket in CLOSE_WAIT). The 5-min cron kept spawning replacements. Always set `timeout=`.
2. Kalshi splits collateral per `exchange_index`. $52.12 total, but only **$2.49 on shard 2**
   (where KXBTC15M books); $49.62 sat on shard 0 and was not spendable there. Every order
   returned `400 insufficient_balance`.
3. `get_position()` returned *any* market position. A `KXMVECROSSCATEGORY` election-market
   position made the trader believe it was already in a position and skip every cycle — and
   the stale-date regex did not match that ticker, so the stale-clear branch never ran.
   **Filter positions to the series you trade.**
4. The ledger assigned win/loss P&L to orders that never filled. A GTC order can report
   `fill_count 0.00` at placement and never fill. Ledger claimed **+$144.66**; truth was
   **-$68.70** — a **$213.36** overstatement. Settlements are authoritative (they include
   fees); fills only prove whether an order traded. Reconcile against both.

### Kalshi monthly truth was masked by phantom P&L (2026-12-06) <!-- project: github.com/agenteagle0001/trading-scripts -->
From the settlements API: Sep **+$1.68** | Oct **-$33.32** | Nov **-$37.06**. The strategy was
losing money while the ledger showed it up. Check realized P&L against settlements before
believing any strategy edge claim.

### Kalshi request-signing and balance quirks (2026-12-06) <!-- project: github.com/agenteagle0001/trading-scripts -->
- Kalshi signs the request path **without** the query string; the query string goes on the URL
  only. Signing path+query returns `401 INCORRECT_API_KEY_SIGNATURE`.
- `GET /trade-api/v2/member/balance` is **404**. The working endpoint is
  `GET /trade-api/v2/portfolio/balance` -> `balance_breakdown[]` per `exchange_index`.
- `GET /trade-api/v2/portfolio/events/orders` (the V2 order endpoint) **404s**. The working
  endpoint is `POST /trade-api/v2/portfolio/events/orders`.
- `round(TARGET/price)` overshot the $4.00 risk cap on 38 price points ($0.88 -> 5 contracts =
  $4.40). Use floor division so `price * count <= cap` always holds.

### A division guard can turn a divide-by-zero into a poisoned feature (2026-12-06) <!-- project: github.com/agenteagle0001/trading-scripts -->
`yes_depth_ratio = total_yes / (total_no + 1e-10)` looked safe but produced values up to
**1.8e16** on a one-sided book — the epsilon prevented ZeroDivisionError and made the ratio
explode instead. It is V4 feature #8, so the trained scaler came out `mean=2.29e14,
scale_=1.83e15`, and a one-sided book at inference scaled to ~9.7: far outside the fitted
distribution, enough to flip a prediction. **An epsilon guard does not bound a ratio — bound
the result.** Fix: `safe_ratio()` clipped to [0,100] in `executor.py`, plus a clip in
`retrain_from_log.py` so history re-fits clean. Lesson: after any feature-scale change,
check the *trained scaler's* `scale_` per feature — a single outlier feature shows up as a
scale many orders of magnitude off its neighbours.

### Distinguish "never filled" from "wrong label" before touching training data (2026-12-06) <!-- project: github.com/agenteagle0001/trading-scripts -->
`retrain_from_log.py` trains on ALL resolved *signal* entries, not just traded ones, and the
label is the market outcome. 48 training entries sit on tickers that never filled — but those
are untraded signals with correct market outcomes, so they are legitimate training data, NOT
contamination. Verified against settlements: 89 verifiable entries, **0 mismatches**. The
ledger bug (P&L assigned to unfilled orders) was real; the training labels were fine. Fixing
one does not mean fixing the other — check each against its own ground truth.

### Cache usage: the plan was never the problem (2026-12-06)
Measured from the agent SQLite (`transcript_events.event_json` -> `message.usage`):
22,572 turns, input 248.4M, output 2.59M, **cacheRead 524.8M**, cacheWrite 40.4M,
total cost **$86.11**, **cache hit ratio 67.9%**. Caching was ON and working.
- `minimax/MiniMax-M3`: 88.9% hit, $27.91. `minimax/MiniMax-M2.7`: **43.7% hit, $57.74** — the
  cost driver (huge fresh input, poor reuse). `minimax-portal/MiniMax-M2.1`: $0.00 (unbilled).
- **What drives cache reads**: aged sessions re-reading a large accumulated prefix. The biggest
  single session read 304.7M tokens at 94% hit; the most expensive had a 24.5% hit ratio.
- **Fixed cost on every turn**: always-injected workspace context ~25k tokens (TODO.md 7.7k,
  MEMORY.md 6.8k, TRADING_STATE.md 5.3k, DREAMS.md 2.6k, AGENTS.md 1.9k). Shrink these files
  to shrink the cached prefix.
- **Usage window**: `openclaw status --usage` -> MiniMax Coding Plan, **5h window, % left,
  resets in ~N minutes**. Windows are provider-side quotas, not per-message cost.

## Cross-session coordination <!-- project: github.com/agenteagle0001/trading-scripts -->

Two OpenClaw sessions work on this system without seeing each other. Coordination layer:
- **`TRADING_STATE.md`** - shared trading state, both sessions read on startup
- **`TODO.md`** - durable pending items plus the no-followup-promises rule
- **`memory/YYYY-MM-DD.md`** - daily logs
- **OpenClaw goal** `00d01e97-0b58-4172-8415-5163513b8e54` - tracks the 6 open decisions so they survive context resets
- **Rule:** batch work into one turn, OR say "stopping here, picking up next session start". NEVER promise "one sec" - there is no mechanism forcing a return. Broken 3 times on 2026-09-29.

**Lesson:** the crontab was silently reverted twice (10/01, 10/07) by an unknown actor, each time wiping hours of work. `crontab_integrity_check.py` alerts on drift but does NOT restore - something else was re-capturing the baseline. **Always verify that a "known good" config actually points at files that exist before believing it.**

## Todo

- [ ] Test and verify Telegram integration (done)
- [ ] Update SOUL.md with these nuances
- [ ] Decide: v2 crontab integrity check - alarm-only or authoritative?
- [ ] SPY ML retrain (model `trading/spy_model.pkl` is 69 days stale, not 189 - TODO.md is wrong)
- [ ] Volume filter - keep 1.0-1.2x per backtest; consider a trend filter for more signals
- [ ] Review rsi_stock TP/SL bands (8% TP / 4% SL / 4% trail) now that the bridge fires
- [x] Git repo for trading-scripts (DONE 2026-12-11 - repo live, 56 commits pushed to github.com/agenteagle0001/trading-scripts)
- [ ] Revoke + delete the two dead `ghp_` tokens still in `~/Documents/GitHubKey.txt` (Captain)

## GitHub identity (2026-12-11) <!-- project: github.com/agenteagle0001/trading-scripts -->
- `gh` 2.76.1 at `~/.local/bin/gh` (Gateway PATH). Operator ran `gh auth login --web` -> OAuth `gho_` token.
- Global git credential helper: `gh auth git-credential` for github.com + gist.github.com. **Never embed a token in a remote URL again** - it dies silently in `.git/config`.
- `private/github.env` holds `GH_TOKEN` (valid PAT, scopes repo/workflow), chmod 600. `GH_TOKEN`/`GITHUB_TOKEN` are the ambient fallback OpenClaw reads for github_read/search/publish.
- `github_identity_status` = available, account `agenteagle0001`, evidence github-api. `tools.github` left unset (native `gh` identity wins).
- Skill `github-credential-wiring` holds the audit-then-wire procedure and failure modes.

---

## The 5 stock fixes (2026-12-11) <!-- project: github.com/agenteagle0001/trading-scripts -->

Approved 11:17 CT, written 14:40 CT. The telegram session died with a context
overflow before any code landed; `trading/v2/` was byte-identical to HEAD.

- **Fix 1 - loss cooldown.** No re-entry to a symbol closed at a loss within
  `loss_cooldown_hours` (24). Anchor: `Journal.last_loss()`.
- **Fix 2 - unchanged-signal gate.** No re-entry whose score is within
  `signal_change_epsilon` (0.5) of the losing entry's score. **Freshness was
  never the issue** - MU's score was 106.1 on every scan from 14:30 to 20:30 CT
  while `MAX_SCAN_AGE_HOURS` was 2.0. A new file carrying an old signal is a
  new file.
- **Fix 3 - the trader must tick through the close.** Cron went from
  `*/30 8-14` to `*/30 8-13` + `*/15 14-15`. MU's trail was crossed inside
  the 14:30->15:00 window and no tick existed to see it.
- **Fix 4 - daily loss cap on rsi_stock.** 2% of **equity**, realized +
  unrealized, gated in `core/risk.py:check_trade`. A realized-only cap misses
  the bigger loss: on 12/10 the open MU leg was -$297 while realized was -$102.
- **Fix 5 - journal reconciliation.** Rows carry the broker's fill
  (`entry_price`, `entry_qty`, `fill_source`, `exit_order_id`), and
  `scripts/reconcile_journal.py` rewrote 16 historical rows: the journal said
  +$943.74 (7W/9L), the broker's fills say **+$958.94 (6W/10L)**.

### Lesson: buying power is not equity (2026-12-11) <!-- project: github.com/agenteagle0001/trading-scripts -->
The paper account's buying power is **4x cash** (Alpaca's multiplier): cash
$14,611, buying power $85,600, equity $24,309. Every risk-layer percentage
that uses buying power as its base is **3.5x looser than it looks** - the
exposure cap read as $51,360 against $24,309 of equity.

**Fixed the same day.** `risk.base` is now `equity` (or `cash`); buying
power is not an allowed base and a missing base fails CLOSED rather than
falling back to margin. Caps: max exposure $14,586, strategy budget $6,077,
sector $7,293, daily loss 2% = $486.

**The consequence, which is the point:** rsi_stock's book was $9,698 against
a $6,077 budget, so new stock entries are denied until it shrinks. The
strategy's own sizing ($5,000 x 5 positions = $25,000) never fit the budget
— under the old buying-power base it fit by accident.

**Resolved the same evening:** sizing lowered to `position_size_dollars:
3000` + `max_positions: 2` (=$6,000 vs a $6,081 budget), and
`scripts/test_position_sizing_coherence.py` now pins that the strategy's
capacity fits the risk layer's budget, and that the strategy's class
defaults match config.yaml. **A default that disagrees with the config is
how this mismatch hides in the first place.**

**Rule:** a percentage cap measured against margin is not a limit; the broker
will always offer more. Tightening the base is not free: it can block the
strategy it was meant to protect. Check the live book against the new caps
BEFORE switching, or the change lands as a silent no-trading week.

### Lesson: a failed session loses the work, not the plan (2026-12-11) <!-- project: github.com/agenteagle0001/trading-scripts -->
The telegram session hit `context_overflow` -> model fallback -> auto-compaction
failure and died mid-task, twice, 45 min apart. The Captain's "OK lets
implement the 5 stock fixes" (11:17) and "stock fixes done?" (13:04) both
landed in a dead session. **Read the session history before re-doing work** -
`sessions_history` on the other session's key answered in one call what
`git diff` could not: that the design was already settled and nothing had
been written.

---

### Lesson: silencing a delivery also silences the failure alert (2026-12-11) <!-- project: github.com/agenteagle0001/trading-scripts -->
The Captain killed the hourly scan messages on Telegram. The scan job
(`hourly-bullish-scan`) now has `delivery.mode: none`, and the scan still
writes `scans/<UTC>_bullish.txt` — the file the trader reads — so nothing
about trading changed.

But `mode: none` silenced the FAILURE alert too: a probe that broke the
scanner produced no Telegram message at all. The signal path can die
silently, which is exactly how 12/03 cost a real trade. The fix is a
separate route (`failureAlert`), settable only through the CLI —
the agent automations tool's update patch has no `failureDestination` and
refuses command-payload jobs outright.

**Rule:** when you turn a delivery off, check the failure route before you
call it done. Verified both halves: a forced good run delivered nothing,
a forced failing run delivered the alert.

---

_Last updated: 2026-12-11 (5 stock fixes live; hourly scan Telegram delivery off, failure alerts kept)_


