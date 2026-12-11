# Trading System State — Shared Document

**Purpose**: Multiple OpenClaw sessions work on different parts of the trading stack and don't automatically see each other's work. This file is the shared source of truth.

**Convention**:
- READ this on session startup
- UPDATE this when you make changes that affect crontab, trader state, or known issues
- APPEND to the Change Log at the bottom

**⚠️ PATH CORRECTION (added 10/08 ~13:30 by main session)**: All `trading/v2/` paths in this document are at `/home/colton/.openclaw/workspace/trading/v2/`, NOT `/home/colclaw/workspace/trading/v2/`. The original draft had a typo on the home directory prefix. Fixed throughout.

---

## TL;DR

- **Telegram session** (Colton via mobile) works on the "simple" traders in `trading/`
- **Main session** manages the crontab and the "v2" system at `trading/v2/`
- **v2 is healthy as of 2026-12-03.** The signal path no longer depends on a model: the
  scan automation is a **command payload** running the canonical scanner via
  `agents/stock-scanner/run_canonical_scan.sh`. On 12/03 a minimax billing cooldown made the
  old LLM job fail four runs and the 14:00 CT trader tick ran BLIND — no model is on that
  path now.
- **v2 was healthy as of 2026-11-30.** Scanner→bridge→trader chain works end to end: the bridge fix (11/23) delivered its first live trade (DIS 4/4, 39 shares, filled 11/27 08:36 CT).
- **Session hours now come from the broker's calendar** (`core/session.py`, 11/30) — half days and holidays handled, DST followed, trader fails closed on a closed market.
- **Watch for format drift in the scanner output** — it has changed 5 times since 10/23 and each change silently blinded the bridge. Prefer the `.json` sidecar; the bridge now warns loudly instead of returning `[]` quietly.
- **Root cause of the "fix → revert" pattern**: the two sessions didn't know about each other

---


## Work In Progress

<!-- WIP_START -->
- (2026-10-13 16:56 CT) **main**: optimization done, handoff
<!-- WIP_END -->

## Last Cleared

- 2026-10-13 16:56 CT — main cleared
- 2026-10-13 16:56 CT — main cleared
- 2026-10-08 17:14 CT — main cleared
(no clearings yet)

## The Two Systems

### 1. Simple traders (telegram session's domain)
- `trading/alpaca_paper_trader.py` — bull put spreads on bullish signals
- `trading/spy_options_trader.py` — SPY options, delta-based
- `trading/watchdog.py` — monitors log file freshness
- Cron entries: `*/30 8-14 * * 1-5` for both traders, `*/5 8-14 * * 1-5` for watchdog

**State as of 10/08 13:25 CT**: code is working and verified. NOT in current crontab (reverted by v2 integrity check).

### 2. v2 unified trader (intended long-term architecture per crontab comments)
- `trading/v2/trader.py` — main trader (at `/home/colton/.openclaw/workspace/trading/v2/trader.py`)
- `trading/v2/strategies/` — rsi_stock, vix_spread_matrix, spy_intraday_meanrev
- `trading/v2/config.yaml` — config
- `trading/v2/spy_intraday_runner.py` — 5-min SPY mean-reversion (separate process, SPY-only)
- `trading/v2/scripts/watchdog.py` — v2 watchdog
- `trading/v2/scripts/crontab_integrity_check.py` — daily 11:30 PM check
- Cron entries: `*/30 8-14 * * 1-5` main, `*/5 8-15 * * 1-5` intraday, `*/15 8-14 * * 1-5` watchdog, `30 23 * * *` integrity check

**State as of 10/08 13:25 CT**: CRASHING every run. `ValueError: SpyIntradayMeanRev is SPY-only` in `trading/v2/strategies/spy_intraday_meanrev.py` line 68. The strategy loader tries to apply this SPY-only strategy to a 48-symbol universe. 16+ crashes today.

---

## Current Crontab (as of 10/08 12:55 CT)

Only the v2 system is active. The simple traders' lines are NOT present.

```
*/30 8-14 * * 1-5 cd /home/colclaw/workspace/trading/v2 && python3 trader.py >> /tmp/v2_trader.log 2>&1
*/5 8-15 * * 1-5 cd /home/colclaw/workspace/trading/v2 && python3 spy_intraday_runner.py >> /tmp/spy_intraday.log 2>&1
*/15 8-14 * * 1-5 cd /home/colclaw/workspace/trading/v2 && python3 scripts/watchdog.py >> /tmp/v2_watchdog.log 2>&1
30 23 * * * python3 /home/colclaw/workspace/trading/v2/scripts/crontab_integrity_check.py >> /tmp/v2_crontab_check.log 2>&1
```

---

## Known Issues

1. **v2 trader crashes** — see v2 section. 5-line fix in the strategy loader, but the Captain needs to decide if v2 is the intended system before investing time. **Main session's take**: v2 IS the intended system (per crontab comments). Fix is well-localized: 2-line config change (`spy_intraday_meanrev.enabled: false`) or 5-line code change (add SPY-only clause to `filter_by_strategy` in `core/universe.py`). 22 crashes confirmed in `/tmp/v2_trader.log` since 10/08 market open.

2. **Session isolation** — telegram and main sessions can't see each other's work directly. This is the root cause of the "fix → revert" pattern from 10/06-10/08. Solution: this shared state document.

3. **Integrity check does NOT overwrite changes** — corrected by main session 10/08 ~13:30. The integrity check script (`trading/v2/scripts/crontab_integrity_check.py`) only writes alerts; it never restores the crontab. The "reversion" pattern is actually a different actor running `--init` after making intentional code changes, which captures the new crontab as the baseline. The 4:56 PM 10/07 event fits this pattern exactly: code edits at 16:56:06, baseline capture at 16:56:07 (1-second gap = same actor, deliberate accept). The "mystery reverter" is whoever was editing code at that time.

4. **Volume filter too strict** — the 1.0x volume gate after 10:30 CT means most days see 0/30 passers. Has been the case all week. Captain deferred this for a week of data first.

5. **RESOLVED (11/30)**: the intraday runner's empty SPY bar fetches. Alpaca's `limit` returns the OLDEST N bars of the window, not the newest, so the RSI window froze once the day exceeded 100 bars, and holidays/half days broke the session gates entirely. Now: tail of a full-day fetch, calendar-driven session hours.

6. **OPEN — intraday runner cannot short (11/30).** `qty = round(notional/price, 2)` produces a fractional size; Alpaca rejects fractional short sales (422 "fractional orders cannot be sold short"). The short side is 100% inert and the strategy has never once shorted. Paper account, so no real money at risk. Needs the Captain's call: round shorts to whole shares, scale the notional down, or drop shorts.

8. **RESOLVED (12/03) — a model provider was on the critical path of the signal feed.** The
   hourly scan automation was an `agentTurn` job, so minimax sat between the deterministic
   scanner and the trader. A **billing cooldown** made it fail four runs in a row; no scan file
   was written after 11:33 CT and the trader's 2h staleness guard made the 14:00 CT tick run
   blind — on a day with a genuine 4/4 setup (PYPL). Now a command payload; no model involved.
   **Rule: if the output is computed by code, run the code.**

9. **RESOLVED (12/03) — the scan file was written non-atomically.** Truncate-then-write meant a
   reader could open a half-written scan; the bridge picks the newest file by name and a
   truncated scan still has its header, so it parsed as "no passers" and the trader concluded
   there was no setup. Silent, like the 11/12-11/20 blindness. Now written via temp file +
   rename. The overlap was real: the scan fires at :30 past each hour and the trader also
   ticks at :30.

10. **RESOLVED (12/03) — the intraday runner could double-sell.** It had no pending-order
    guard: an exit that was accepted but not yet filled was invisible, so the state was
    cleared, the next tick's reconcile re-adopted the position, and a second exit order went
    out. If the first order then filled, the position would be sold twice and the account
    would go SHORT. A working SPY order now blocks every new SPY order. The trader has had
    this guard since 11/26; the intraday runner never did.

11. **OPEN — a strategy at its position cap is now LOGGED, but the cap still contradicts the
    budget (12/03).** `rsi_stock` wants 5 x $5,000 = $25,000 but the risk budget is 25% of
    buying_power (~$17.8k), and buying_power FALLS as positions open, so the cap is a
    ratchet. PYPL cleared all four criteria and was DENIED on budget. **Captain decision.**

12. **OPEN — a parallel session's edit broke a test (12/03), now fixed.** Another session made
    `run_tick()` take an injectable clock (a good change) but its test pinned the clock to a
    literal date while `state.date` is TODAY — so from the next day the runner's day-roll
    wiped the position and the test broke. It also conflated "no EOD exit" with "no order at
    all", which the runner's regular RSI-revert exit path breaks. Fixed in `78ae8e9`. **Watch
    for this: a test that pins a literal date breaks the day after it is written.**

7. **OPEN — scanner format drift is a standing risk (11/30).** Five format changes since 10/23, two of which cost real trading time (8 days silent on 11/12-11/20). The `.json` sidecar is the stable contract; text layout is the fallback. Any new scanner output format must land in `test_scan_parser.py` the same day, or the bridge goes blind without saying so.

---

## Open Questions (need Captain decision)

1. **Which system is the source of truth?**
   - Option A: v2 (intended per crontab comments) — fix the bug, invest time
   - Option B: Simple traders — disable v2, fix the reversion mechanism
   - Option C: Something else

2. **Who/what reverts the crontab?**
   - The integrity check only ALERTS, doesn't restore
   - But the baseline was re-captured at 4:56 PM on 10/07 to the v2 state
   - Need to find out who ran `crontab_integrity_check.py --init` at that time

3. **What to do about the v2 SPY-only strategy bug?**
   - `spy_intraday_meanrev` is being loaded for the full 48-symbol universe
   - Fix A: make the strategy loader skip SPY-only strategies for non-SPY universes
   - Fix B: make `filter_by_strategy` return `["SPY"]` for `spy_intraday_meanrev`
   - Fix C: restrict config to not enable `spy_intraday_meanrev` in the 48-symbol strategy

---

## Session Ownership Rules

Until the structural questions above are resolved:

- **Telegram session** (Colton via mobile): READ this file. May edit simple trader code. DO NOT touch the crontab.
- **Main session**: manages the crontab, owns the v2 system. READ this file.
- **Any session that makes a crontab change**: MUST update this file and the Change Log.
- **Any session that finds a bug or issue**: MUST add to Known Issues.

---

## Change Log

- **2026-10-08 ~13:30 CT** — Main session investigation. Confirmed crontab state (v2 only, simple traders commented out). Analyzed 4:56 PM 10/07 event: file timestamps show `spy_intraday_meanrev.py` + `config.yaml` modified at 16:56:06, baseline files written at 16:56:07 — 1-second gap is signature of deliberate "edit + accept new baseline" workflow, NOT a reversion. The integrity check script only writes alerts (line 70-77 of `crontab_integrity_check.py`); it never restores the crontab. The actor at 4:56 PM was making intentional changes and capturing the new state. Direct evidence of who ran `--init` is not in main session's memory; the 4:56 PM time is after market close (3 PM CT) and not consistent with any scheduled cron. **Recommendation: fix v2 (2-line config change or 5-line code change), don't revert to simple traders.** Also fixed path typo throughout this doc (`/home/colclaw/workspace/` → `/home/colton/.openclaw/workspace/`).
- **2026-10-08 13:25 CT** — Initial creation by telegram session. Captures current multi-system state after discovery of session isolation pattern. Document at `~/.openclaw/workspace/TRADING_STATE.md`.
- **2026-10-07 16:56** — v2 integrity check baseline re-captured (by unknown actor — needs investigation)
- **2026-10-07 10:24** — Telegram session shipped 3 fixes to simple traders: yfinance removal, spread width validation, watchdog fix
- **2026-10-06 11:30** — Telegram session restored crontab after 5-day v2 outage
- **2026-10-01** — v2 system introduced, simple traders disabled in crontab

---

## 2026-10-08 ~17:10 CT — Main session: bug fixes applied

- **FIXED**: `strategies/spy_intraday_meanrev.py` no longer raises on non-SPY universe; coerces to ["SPY"] instead (preserves the safety check while letting the v2 trader load all 3 strategies)
- **FIXED**: `spy_intraday_runner.py` now uses correct Alpaca endpoint `/v2/stocks/SPY/bars` (single-symbol form) instead of the broken `/v2/stocks/bars?symbols=SPY`
- **ADDED**: `fetch_snapshot()` helper to `spy_intraday_runner.py` for fallback data source
- v2 trader should now load and tick cleanly on next cron run (next at 8:30 AM Friday 10/9 or the next 30-min slot)
- Intraday runner should get real bar data starting next 5-min tick after 8:00 AM Friday

### Honest acknowledgment
- The v2 trader was crashing on every tick since 10/8 market open. I claimed "Healthy" because dashboard/watchdog only check log mtime, not exit code.
- The intraday runner was 404'ing on every tick for the same reason — broken API endpoint that I never validated.
- Both bugs shipped by me on 10/7, both undetected by my own monitoring.

### Coordination note
- Both fixes are local to v2/. No crontab changes needed.
- Telegram session: feel free to verify the v2 trader loads now (will see clean ticks tomorrow morning).
- Per ownership rules, telegram session still doesn't touch crontab or v2 system files; just code in `trading/`.

---

## 2026-10-08 ~18:50 CT — Main session: intraday runner fixed end-to-end

### What was broken
- v2 trader crashed all day on `ValueError: SpyIntradayMeanRev is SPY-only` (fixed 17:10)
- Intraday runner was getting 404 / 401 / 403 from the bar endpoint:
  - `paper-api.alpaca.markets/v2/stocks/SPY/bars` → 404 (endpoint not on trading host)
  - `data.sandbox.alpaca.markets/v2/stocks/SPY/bars` → 401 (sandbox data host rejects this paper key)
  - `data.alpaca.markets/v2/stocks/SPY/bars?timeframe=5Min&limit=100&start=...&end=...` → 403 (sub-second timestamp precision in start/end rejected)
- `get_latest_trade` on paper-api returned 404

### What's fixed
- **broker.py** now uses two hosts: paper-api for trading, `data.alpaca.markets` for market data (live data host accepts paper key; data is read-only and safe for paper accounts)
- **broker.py** has new methods: `get_stock_bars`, `get_stock_snapshot`, `get_latest_trade`
- **spy_intraday_runner.py** now uses limit-based pagination (no start/end). Returns 10-100 bars reliably.
- **spy_intraday_runner.py** uses snapshot for current price (avoids trades/latest 404)
- **spy_intraday_meanrev.py** coerces to ['SPY'] when given broader universe (was raising ValueError)

### End-to-end verification (17:21 CT)
- Fetched 10 real 5-min bars via broker
- Computed RSI(14) = 58.0 (neutral zone, no signal)
- State file updated with current_equity = $23,090.53
- No position opened (correct behavior in neutral RSI)

### Exit-code monitoring gap (still being addressed)
- v2 trader was crashing 22+ times today with visible "ValueError" lines in the log
- Dashboard's get_v2trader() does count tracebacks in error_count field, but only shown if the dashboard is queried
- Watchdog only checks log mtime, NOT exit codes or tracebacks
- Result: trader can be completely broken while dashboard says "Healthy"
- Fix in progress: extending watchdog to grep recent log lines for Traceback/ValueError

---

## 2026-10-08 ~19:30 CT — Main session ending, handoff to Telegram

**Main session status (this session): DONE**

**What was accomplished this session:**
- Discovered root cause of AVGO not trading: rsi_stock uses different criteria (RSI<35) than legacy scanner
- Discovered trader was dead 2 days; restarted, fixed crontab
- Built v2 trader (3 strategies: rsi_stock, vix_spread_matrix, spy_intraday_meanrev)
- Built watchdog with crash detection
- Built crontab integrity check
- Built WIP coordination helper (`scripts/wip.py`)
- Fixed 3 bugs I had shipped earlier in the day:
  1. v2 trader ValueError on SPY-only strategy
  2. Intraday bar endpoint (wrong host — needs `data.alpaca.markets`, not paper-api)
  3. Intraday timestamp format (limit-based, no start/end)

**Known remaining issues:**
- v2 trader "tick complete" line is written before exit — so exit-code crash detection is not perfect. Log-mtime + log-grep catches it within 15 min.
- Volume filter on legacy scanner still too strict (0/30 passers most days) — Captain deferred for a week of data
- Two sessions, no git repo (yet) — still using TRADING_STATE.md as the coordination layer

**Telegram session handoff (you):**
- WIP flag is set: `main: session ending - handoff to Telegram for next interaction`
- Cron jobs are live and should fire normally:
  - v2 trader: `*/30 8-14 * * 1-5` → next tick Friday 8:00 AM CT
  - Intraday runner: `*/5 8-15 * * 1-5` → next tick Friday 8:00 AM CT
  - Watchdog: `*/15 8-14 * * 1-5` (now with crash detection)
  - Integrity check: `30 23 * * *` (nightly)
- **If you're in Telegram, please verify v2 trader is healthy at 8:00 AM Friday 10/9:**
  1. Read `/tmp/v2_trader.log` — should show "2 strategies loaded" then "tick complete" (no ValueError, no Traceback)
  2. Read `/tmp/spy_intraday.log` — should show real bars being fetched (status 200) and RSI calculated
  3. Check dashboard: `http://127.0.0.1:8080/project/v2trader` — should show "Healthy"
- **If you see any errors, you can clear the WIP flag and work on fixes yourself.**

**Path correction (already applied):** All paths in this doc are `/home/colton/.openclaw/workspace/...` — the original draft had a typo on the home directory prefix that earlier sessions had to correct.

---

## 2026-10-13 16:54 CT — Main session: token use optimization

**Issue:** User reported hitting token limits repeatedly. Root cause: intraday runner was logging 5-min ticks aggressively. After 5 days, `spy_intraday.log` was 175KB / 1245 lines, mostly noise ("no signal rsi=58.0" repeated 60+ times per day).

**Fix applied:**
- Intraday runner now silent on no-action ticks (no `tick start` / `tick complete` / `no signal` logs)
- Error deduplication: same error suppressed for 5 minutes (was logging 60+ identical 403s during rate limits)
- Order logs show only ID, not full response dict (saves ~5 lines per trade)
- Added daily summary line at EOD close: "daily summary: N trades, P&L $X.XX (Y.YY% on $Z)"
- Startup line logged once per process lifetime (not every tick)
- Truncated existing log to clean state

**Expected log volume after fix:** 5-10 lines per day (entries, exits, EOD summary, occasional errors) vs 60-100 lines before.

**Other token-saving recommendations (not yet done):**
- Stop tailing large log files in responses; use `wc -l` and `head -3` instead
- Don't dump full TRADING_STATE.md content in responses
- Shorter daily memory file writes

---

## 2026-10-13 ~16:55 CT — Token use optimization: complete

**Change:** Intraday runner now silent on no-action ticks. Edits applied 10/13 16:56 CT:
- Removed `tick start` / `tick complete` from every tick
- Removed `off-hours, skipping` log
- Removed `no signal rsi=...` log
- Removed `first 15min, no entry` log
- Removed `HOLD ...` log (no log when holding)
- Made `daily loss cap` a one-shot (deduplicated)
- Made `not enough bars` a one-shot
- EOD order log shows just ID, not full response dict
- Added daily summary at EOD: "daily summary: N trades, P&L $X.XX"
- Truncated `/tmp/spy_intraday.log` to 0 bytes (was 175KB / 1245 lines)

**Expected log volume after fix:** 5-10 lines per day (startup, entries, exits, EOD summary) vs 60-100 before. Effective token reduction: roughly 80-90% in intraday log content.

**Verification:** Off-hours run produces 1 line (startup). No-signal market-hours tick produces 0 additional lines. Entry/exit/EOD still log normally.

**Open followup:** The trader's "tick complete" line is still written before exit in `trader.py:303` — not changed in this optimization since it's a 30-min cadence and the v2 trader is a different concern. Could be addressed in a followup.

---

## 2026-10-13 ~16:58 CT — EOD summary fix applied

Daily summary line at EOD close now in place. The optimization is complete.

---

## 2026-11-23 ~09:05 CT — Scanner→bridge was silently blind for 8 days (FIXED, commit `b57220b`) <!-- project: github.com/agenteagle0001/trading-scripts -->

**Why this matters to any other session:** the bullish scanner and the v2 trader were
disconnected 11/12 → 11/20. The trader ran every 30 minutes, logged `tick complete`,
and never bought a stock. If you were watching for "why aren't there any trades?"
— that was the answer, and it was a code bug, not the market.

**Root cause:** `trading/v2/strategies/rsi_stock.py::_read_scanner_qualified()` parses
the scan file for qualified names and returns `[]` when it doesn't understand the
format. The scanner changed format on 11/12 (trailing `YES/NO` → trailing `N/4`);
the parser was never updated. Same failure class as the 11/02 bug — and the 11/02
fix added no guard, which is why it recurred.

**Missed:** 19 scan files with genuine 4/4 setups (AMD + AVGO 11/12, AVGO 11/13 ×6,
DIS 11/18 ×6, DIS 11/19 ×4).

**Shipped:**
- Bridge parses v8 `N/4`; all three historical formats still supported.
- Scanner evaluates MACD/RSI/RS on the last COMPLETED daily bar (was: today's
  in-progress bar, while volume used the completed bar → criteria drifted hourly).
- Volume projection suppressed until 45 min into the session (was multiplying a
  2-minute sliver by ~195x and reporting `25x` for AVGO).
- Scan files now report `signal bar` and `live px` separately.
- `.gitignore`: excluded `trading/secret_config.py`, `trading/secret_data/` (live
  Alpaca keys), venvs. These were untracked but NOT ignored — `git add trading/`
  would have committed credentials.
- New `trading/v2/scripts/test_scan_parser.py` — replays every historical scan file
  and asserts the parsed set equals the file's own 4/4 column. Run after any scanner
  output change.

**Verified:** 19 affected files parse correctly; 0 regressions / 0 false positives
across 562 scan files; strategy produces a proposal end-to-end on a historical file.

**Open:** replay the 19 missed setups against completed-bar criteria to see if the
fix would have produced entries worth taking. Needs a fixed trade set + forward
prices — NOT a before/after comparison (the two periods have different populations).

**Rule for future scanner changes:** change the output format and the parser in the
same commit, and update `test_scan_parser.py`. A format change without a parser
update fails silently, not loudly.

## 2026-11-30 ~09:05 CT — Main session: session hours from the broker calendar

**What changed**
- New `trading/v2/core/session.py` + `broker.get_session()`. Session hours now come from the broker's `/v2/calendar` instead of hardcoded clocks.
- Runner, trader and watchdog all off the fixed `-5` offset (now `ZoneInfo`).
- Trader refuses to trade a closed market, and fails closed if the calendar is unreachable.
- Watchdog: real Central time, covers the trader's 08:00-14:30 CT tick window, and deliberately has **no** broker dependency.
- Bar window now takes the tail of a full-day fetch; realized P&L recorded on exit; failed exit keeps the position.
- Crontab baseline re-captured (drift was the additive Instagram job from 11/19; all v2 lines byte-identical).

**Why it mattered**
Thanksgiving exposed it: the trader ticked 14 times on a closed market and put a DIS 4/4 buy into a market that never opened. Alpaca held it overnight and filled it the next morning at a price nothing had validated. The same class of failure as the 11/12-11/20 bridge outage — a system that looks healthy because it never complains.

**Verification**: `test_scan_parser.py`, `test_pending_order_guard.py`, `test_session_hours.py` all pass. Trader and runner both ticked live and behaved correctly in-session.

## 2026-12-03 ~18:15 CT — Main session: signal path is model-free, scan written atomically, intraday double-sell closed <!-- project: github.com/agenteagle0001/trading-scripts -->

Four defects found and fixed, plus one coordination failure.

**Signal-feed outage (live).** The scan automation was an `agentTurn` job — an LLM ran a
deterministic script — so minimax sat between the scanner and the trader. A **billing
cooldown** failed four runs in a row: no scan file after 11:33 CT, and the trader's 2h
staleness guard made the **14:00 CT tick run blind** on a day with a genuine 4/4 setup
(PYPL). The job's own status read `ok` once it recovered; only `consecutiveErrors: 4` in the
job state showed the gap. Now a **command payload** running
`agents/stock-scanner/run_canonical_scan.sh` — no model on the path. Verified end to end:
`ok`, delivered, ~5s per run (was ~225s via the model).

**Scan file written atomically** (`da332ed`). It was truncate-then-write, so a reader could
open a half-written file; the bridge picks the newest scan by name and a truncated scan still
has its header, so it parsed as "no passers" — silent, exactly like the 11/12-11/20 blindness.

**Intraday double-sell closed** (`221776d`). No pending-order guard: an exit accepted but not
yet filled was invisible, the state was cleared, the next tick's reconcile re-adopted the
position, and a second exit order went out. If the first order then filled, the position
would be sold twice and the account would go SHORT. My own 12/02 change (widening the EOD
buffer 5→15 min) made this three times more likely, in exactly the window where a market
order sits unfilled. A working SPY order now blocks every new SPY order.

**A parallel session's edit broke a test** (`78ae8e9`). Another session made `run_tick()`
take an injectable clock — correct, since the EOD exit otherwise only gets tested part of the
day — but pinned the clock to a literal date while `state.date` is TODAY, so from the next
day the day-roll wiped the position under test. It also conflated "no EOD exit" with "no
order at all", which the regular RSI-revert path breaks. Fixed and committed together with
their runner change, since the test depends on it.

**Crontab: unchanged by anyone.** Verified after the parallel session's edits. Nothing
references the legacy scanner scripts it deleted.

**Not committed (another session's work, left alone):** `BOOTSTRAP.md` (deleted),
`HEARTBEAT.md` (emptied), and the legacy `agents/stock-scanner/` cleanup
(`bull_scan.py`, `bullish_scan.py`, `scan.py`, `scan_bullish.py`, `scanner.py`,
`scan_cron.sh`, `README.md`, `scan_venv/pyvenv.cfg`). The canonical scanner and the
automation are unaffected - verified the wrapper still runs clean end to end.
## 2026-12-11 ~14:45 CT - Main session: the 5 stock fixes are in and live <!-- project: github.com/agenteagle0001/trading-scripts -->

Approved by the Captain at 11:17 CT and lost with the telegram session's
context overflow before any code was written. Implemented here.

**Why:** the 12/10 session lost $612.93 (-2.5% of equity) on one name. MU was
bought at 08:30, stopped out at 10:00, and bought AGAIN at 10:30 on the
identical scanner score (106.1) that had just failed. No guard fired.

| Fix | What |
|---|---|
| 1 | Loss cooldown: no re-entry to a symbol closed at a loss within 24h |
| 2 | Unchanged-signal gate: no re-entry whose score matches the losing entry's (+/-0.5) |
| 3 | Trader cron covers the close: `*/30 8-13` + `*/15 14-15` (14:00/14:15/14:30/14:45/15:00 CT) |
| 4 | Daily loss cap on rsi_stock: 2% of EQUITY (~$485), realized + unrealized, gated in `core/risk.py` |
| 5 | Journal reconciliation: rows carry the broker's fill; `scripts/reconcile_journal.py` rewrites history |

**Crontab:** the trader line changed (one line -> two) and the watchdog line
now covers hour 15, so the 15:00 tick is monitored.
`.crontab_baseline.sha256` was re-initialised so the nightly check does not
alert on the intentional change. The previous crontab is at
`/tmp/crontab.old.v2`.

**Journal truth:** after reconciliation the journal says +$958.94 (6 wins /
10 losses / 16 closed) where it used to say +$943.74 (7/9). The broker's fills
are the truth: MU leg 1 was -$102.73, not the -$97.57 the mark said.

**Buying power is not equity:** this account's buying power is 4x cash (paper
multiplier), so the risk layer's percentage limits are 3.5x looser than they
look - max exposure reads as $50,423 against $24,273 of equity. The daily
loss cap is measured against equity. The other caps still use buying power;
that is a separate, unfixed issue.
## 2026-12-11 ~16:45 CT - Main session: hourly scan results no longer go to Telegram <!-- project: github.com/agenteagle0001/trading-scripts -->

The Captain killed the hourly scan messages. The job `hourly-bullish-scan`
(5d2e77ac-3924-421d-9fd0-f81315d416a0) now runs with `delivery.mode: none`.

**What did NOT change:** the scan itself. It still runs on `30 8-14 * * 1-5`
CT, still runs `run_canonical_scan.sh` -> `hourly_bullish_scan_v10.py`, and
still writes `scans/<UTC>_bullish.txt` — **that file is what the trader
reads**. Verified by a forced run: the file appeared, Telegram did not.

**The Telegram message was a subset of the trader's data**, not a different
scan: the scanner writes one file and prints the same text to stdout; the
wrapper trims stdout for delivery (header + TOP 5 + the [SAVED] path) while
the trader reads the full 30-name ranking with the N/4 pass column.

**Failure alerts were restored separately.** `delivery.mode: none` also
silenced the failure alert — a probe that broke the scanner produced no
message at all. A separate `failureAlert` route was set through the CLI
(`--failure-alert --failure-alert-to telegram:7381765039 --failure-alert-after 1
--failure-alert-cooldown 1h`), then verified with another deliberate
failure: Telegram received "Automation hourly-bullish-scan failed ...".
The agent automations tool cannot set this — its update patch has no
`failureDestination` and it refuses command-payload jobs.
## 2026-12-11 ~17:00 CT - Main session: rsi_stock sized to fit its own budget <!-- project: github.com/agenteagle0001/trading-scripts -->

Captain approved the lower position size. `position_size_dollars: 5000 -> 3000`
and `max_positions: 5 -> 2`, so the strategy's capacity is $6,000 against the
$6,081 equity-based budget (25% of a $24.3k equity account).

**Why this had to move with the base change.** The budget and the sizing were
two numbers that never agreed: 5 x $5,000 = $25,000 of capacity against a
$6,077 budget. They only looked compatible because the budget was measured
against buying power ($21,400). Rebased onto equity, the strategy could hold
four times its budget, and the risk layer would have said no only after the
book was already 2.4x over.

**Coherence now:** a 4% stop is $120 against the $486/day loss cap (two full
stops = $240), so the daily cap binds before a third stop instead of after
five. Below $24,000 of equity the budget binds first and the strategy holds
one position — the budget doing its job.

**New:** `scripts/test_position_sizing_coherence.py` pins that the strategy's
max book fits the budget, that the strategy's CLASS DEFAULTS match
config.yaml (a default that disagrees with the config is how the mismatch
hides), that a position's risk fits the daily cap, and that sizing never
exceeds the position size. 13/13 test scripts pass.

**State to be aware of:** rsi_stock's existing book is $9,711 (DIS $5,146 +
MU $4,562, both sized at the old $5,000) against a $6,081 budget, so
**new stock entries stay denied until that book drops below $3,081** - i.e.
until DIS or MU exits. Both are green (DIS +$195, MU +$79), so a TP/SL/trail
exit should open the slot on its own. Trimming to free capacity sooner is a
trade and needs explicit approval.

## 2026-12-11 ~16:55 CT - Main session: the risk layer measures against equity, not margin <!-- project: github.com/agenteagle0001/trading-scripts -->

The Captain's call: the risk layer must measure against cash/equity, not
buying power. On this paper account buying power is 4x cash (multiplier 4),
so every percentage cap was a percentage of a LEVER.

| Cap | Old (buying power $85,600) | New (equity $24,309) |
|---|---|---|
| max total exposure (60%) | $51,360 | **$14,586** |
| per-strategy budget (25%) | $21,400 | **$6,077** |
| sector cap (30%) | $25,680 | **$7,293** |
| daily loss (2%) | $1,712 | **$486** |

**Implementation:** `risk.base: equity` in config (settable to `cash`).
Buying power is not an allowed base - the config rejects it. A missing base
(equity and cash both unavailable) fails CLOSED: no entries, with the reason
on the tick log, instead of quietly falling back to margin. The daily loss
cap follows the same base. The intraday runner already used equity and was
left alone.

**Consequence to decide on:** rsi_stock's book is $9,698 (DIS $5,137 + MU
$4,562) against the new $6,077 budget, so **new stock entries are denied**
until it shrinks. The strategy's own sizing (`position_size_dollars: 5000`,
`max_positions: 5` = $25,000) never fitted that budget - it only looked
like it did because the budget was measured against margin. Coherent fix:
`position_size_dollars: 3000` + `max_positions: 2` (=$6,000), which also
makes a 4% stop $120 against the $486/day cap.

**Tests:** new `test_risk_base.py` (9 checks: the caps are equity-based,
buying power moves nothing, cash works, buying power is rejected, a missing
base fails closed, the daily cap follows the base, the trader passes both
numbers, the config picks the base). `test_risk_exposure.py` updated: its
2026-12-01 replay now shows the basket was denied from the FIRST proposal -
the old code allowed a $24,658 basket on a $24,583 account. 12/12 test
scripts pass.



