# TODO.md — Workspace-Level Pending Items

> Durable task list. Read at the top of every session. Anything committed to that
> doesn't finish same-turn goes here. See "Follow-up discipline" below.

## The no-followup-promise rule

Promises without infrastructure become broken promises. Three failures in one day
(2026-09-29) cost the Captain real time. The rules:

1. **Batch it** — finish in this turn (preferred for < 5 tool calls)
2. **Explicit handoff** — say "stopping here, picking up at next session start"
3. **Never** — promise "one sec" or "be right back"

Corollary: **if a turn gets cut off, the next turn must open with the unfinished
work**, not with a fresh question. Check this file first.

---

## Current trader state (2026-11-23 08:30 CT)

| System | Status | Cron |
|---|---|---|
| Alpaca v2 trader (`trading/v2/trader.py`) | ✅ healthy, 3 strategies loading | `*/30 8-14 * * 1-5` |
| v2 intraday runner (SPY scalps) | ✅ healthy | `*/5 8-15 * * 1-5` |
| v2 watchdog | ✅ running | `*/15 8-14 * * 1-5` |
| Kalshi BTC trader | ✅ running | `*/5 * * * *` |
| Kalshi retrain | ✅ weekly Monday | `0 0 * * 1` |
| Bullish scanner | ✅ hourly via scheduled automation | (platform) |

**Live positions:** none | buying_power $99,356 | $0 exposure
**Journal:** 10 closed trades, 7 wins / 3 losses, total_pnl $1,714.91

⚠️ **The scanner→bridge was blind 11/12–11/20** (19 scans with real 4/4 setups
silently ignored). Fixed 11/23. See "2026-11-23" under Done.

---

## Done

### 2026-11-23 — scanner→bridge was silently blind for 8 days (commit `b57220b`) <!-- project: github.com/agenteagle0001/trading-scripts -->
- [x] **Bridge parses the v8 `N/4` scan format.** The scanner changed format on
      11/12; the bridge wasn't updated and returned `[]` on every scan. **19 scan
      files with real 4/4 setups (AMD, AVGO, DIS) were ignored from 11/12 to
      11/20.** Trader logged `tick complete` every 30 min and never bought
      anything. Same failure class as the 11/02 parser bug.
- [x] **Scanner uses the last COMPLETED daily bar for every criterion.** MACD/RSI/RS
      previously used today's in-progress bar while volume used the completed bar,
      so criteria drifted between hourly runs (DIS went 4/4 → 3/4 in one afternoon).
- [x] **Volume projection suppressed until 45 min into the session.** At 2 min in it
      multiplied a volume sliver by ~195x and reported `25x` for AVGO. Now `n/a`.
- [x] **Scan files state `signal bar` and `live px` separately.**
- [x] **`.gitignore` now excludes `trading/secret_config.py`, `trading/secret_data/`
      and venvs** — they held live Alpaca API keys and were untracked but NOT ignored,
      so `git add trading/` would have committed credentials.
- [x] **Added `trading/v2/scripts/test_scan_parser.py`** — pins the bridge to all three
      scan formats and replays every historical scan file. Run it after any scanner
      output change.
- [ ] **Captain decision:** replay the 19 missed setups (AMD/AVGO 11/12–13, DIS
      11/18–19) against the completed-bar criteria to see whether the bridge fix
      would have produced entries worth taking. Deferred — needs a fixed trade set
      and forward prices, not a before/after comparison.

### 2026-11-02 — v2 trader correctness fixes (all verified live)
- [x] **Strategy tag restore** — `trader.py` now reads `journal.json` at startup and
      re-tags open positions. Before: `position.strategy` was `None` every tick, so
      `manage()` bailed early → **exits never fired** and `by_strategy()` always
      returned `[]` → duplicate/max_positions guards were blind.
- [x] **Journal close wired** — `trader.py` exit path now calls `journal.record_close()`.
      Before: exits never journaled → stats stuck at 0, stale "open" entries lingered.
- [x] **Journal multi-lot close** — `record_close()` closes ALL open lots for a symbol
      and allocates P&L pro-rata by qty (no double-counting).
- [x] **Scanner parser: dual format** — handles NEW `Pass YES/NO` column format AND
      legacy `MRVS` flags format. Before: parser only understood legacy → returned `[]`
      on every current scan → zero stock entries since 10/23.
- [x] **Stale TSLA journal cleanup** — 3 orphaned 10/23 lots closed at $500.10 each.
- [x] **TSLA exited** — sold 39 @ $412.06, **realized +$1,500.30** (take-profit +8%).

### 2026-10-23 — scanner → rsi_stock bridge
- [x] `rsi_stock._scan()` reads scanner qualified names (was: RSI<35 mean-reversion,
      which never fired and was mutually exclusive with scanner's RSI 40-70 band)
- [x] Duplicate-symbol guard
- [x] Sector cap `MAX_PER_SECTOR = 2`

### 2026-10-12 — vix_spread_matrix Alpaca chain fix
- [x] Strike selection now queries Alpaca's real option chain (was: yfinance price +
      manual OCC construction → synthetic symbols → 404s)
- [x] `sys.path` fix so `trading.secret_config` import resolves (4× dirname, not 3×)

### 2026-10-07/09 — simple traders (telegram session domain)
- [x] SPY trader delta-based selection (NEAR=0.30 / FAR=0.15)
- [x] yfinance option-chain fallback REMOVED — Alpaca only
- [x] Spread width validation ($3–$20), delta match tolerance 0.10
- [x] Watchdog syntax fix + TRADER_ALERTS_CHAT_ID env var
- [x] Kalshi hour filter revised 2026-11-13: {1,2,4,9,12,13,14,15,17,20,22} (dropped 3,8,10,23)
- [x] Kalshi day filter revised 2026-11-13: {0,1,2,3,4} (added Wed, kept Mon)
      (data showed out-of-filter 86.8% WR vs in-filter 81.4% — filter was hurting)
- [x] Volume filter KEPT at 1.0–1.2× (backtest: relaxing → 20% WR, −$76.85)

### 2026-09-30 — v2 system migration
- [x] Real trader cron lines restored (were pointing at nonexistent `trading/v2/` paths)
- [x] `trading/watchdog.py` created (Telegram alert on stale logs)
- [x] Cross-session coordination: `TRADING_STATE.md` shared state file

---

## Open

### 2026-12-11 - the 5 stock fixes from the 12/10 loss (all live) <!-- project: github.com/agenteagle0001/trading-scripts -->
- [x] **Fix 1 - loss cooldown.** No re-entry to a symbol closed at a loss within
      24h (`loss_cooldown_hours`). MU was re-entered 30 min after its stop-out.
- [x] **Fix 2 - unchanged-signal gate.** No re-entry whose score is within 0.5
      of the losing entry's score (`signal_change_epsilon`). Freshness was never
      the issue: MU's score was 106.1 on every scan for hours.
- [x] **Fix 3 - the trader ticks through the close.** Cron `*/30 8-13` +
      `*/15 14-15`; watchdog extended to hour 15; integrity baseline re-init.
      MU's trail was crossed inside the 14:30-15:00 window with no tick to see it.
- [x] **Fix 4 - daily loss cap on rsi_stock.** 2% of equity (~$485), counting
      realized + unrealized, gated in `core/risk.py:check_trade`.
- [x] **Fix 5 - journal reconciliation.** Rows carry the broker's fill;
      `scripts/reconcile_journal.py` rewrote 16 rows. Journal now says
      +$958.94 (6W/10L) where it said +$943.74 (7/9).
- [x] **DECIDED 2026-12-11: the risk layer measures against equity/cash, not
      buying power.** `risk.base: equity` (configurable to `cash`). Buying power is
      4x cash on this paper account, so a percentage of it was never a limit:
      max exposure read as $50,423 against $24,273 of equity. Now $14,586 /
      $6,077 / $7,293. Buying power is not an allowed base (it raises), and a
      missing base fails CLOSED instead of falling back to margin.
- [x] **DECIDED 2026-12-11: rsi_stock sizing lowered to fit its budget.**
      `position_size_dollars: 5000 -> 3000`, `max_positions: 5 -> 2` (=$6,000 vs
      the $6,081 equity-based budget). A 4% stop is now $120 against the
      $486/day cap. `scripts/test_position_sizing_coherence.py` pins the
      relationship so the two numbers cannot drift apart again.
- [ ] **Note - rsi_stock stays frozen until DIS or MU exits.** The existing book
      ($9,711, sized at the old $5,000) is over the $6,081 budget, so new
      entries are denied until the book drops below $3,081. Both positions are
      green (DIS +$195, MU +$79), so an exit should open the slot on its own.
      Trimming to free capacity sooner is a trade and needs explicit approval.

> Tracked in OpenClaw goal `00d01e97-0b58-4172-8415-5163513b8e54` — survives context resets.

### 2026-12-03 — the scan cron job was writing a new scanner every run <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **The bridge read the 11:33 scan as EMPTY.** The file arrived in a new
      layout (every value labelled: `close=`/`live=`/`RSI=`/`RSvsSPY=`/`vol=`/
      `MACD:`/`score=`) with **no `4/4` column at all**. The bridge returned `[]`
      while still reading PYPL from the older files, and because the layout had
      no `4/4` token the "never fail silently" warning could not fire either.
      Silent blindness, the exact November failure shape.
- [x] **The bridge now reads the keyed-field layout**, evaluating the four gates
      from the row itself (MACD bullish / RSI 40-70 / vol >1.2x / RS > 0) rather
      than from a pass column, and uses the live price for sizing. The warning
      guard also counts keyed-field rows, so a future unknown layout cannot pass
      silently again whatever its shape. `test_scan_parser.py` covers both.
- [x] **Root cause fixed at the source: the cron job's own payload.** It told
      the agent to "Compute these from yfinance OHLCV data... Save the full scan
      to ...", so every run re-derived the indicators and the format drifted on
      its own — five format breaks since 10-23. The payload now runs the canonical
      `hourly_bullish_scan_v10.py` and reports its output, and explicitly forbids
      writing a new scanner. OpenClaw's security and delivery wrappers were kept
      verbatim.
- [ ] **Captain decision — the fork also changed the SIGNAL, not just the
      format.** The 11:33 fork computed RS vs SPY over **63d** instead of the
      established **20d**, and a volume baseline that **includes** the signal bar
      instead of excluding it. **Six names flip the RS gate** on those two changes
      alone (AMD, AVGO, GOOGL, INTC, MSFT, TXN). Today's qualifying set happened
      to be identical (PYPL), but the fork was computing a different signal.
      The cron payload is fixed, so future runs use the canonical conventions —
      but if any other scanner gets written ad hoc, the conventions must be
      checked too, not just the output format.

### 2026-12-03 — the signal feed went blind because a model provider was in cooldown <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **The scan automation was an LLM job.** It asked an agent to run a
      deterministic script and report its output, putting minimax between the scanner and
      the trader. When minimax entered a **billing cooldown** the job failed four runs in
      a row: no scan file after 11:33 CT, and the trader's 2-hour staleness guard made
      the **14:00 CT tick run blind** — a live outage on a day with a genuine 4/4 setup
      (PYPL). The job's own status read `ok` after it recovered; only `consecutiveErrors:
      4` in the job state showed the two-hour gap.
- [x] **The scan now runs from a shell wrapper as a COMMAND payload.**
      `agents/stock-scanner/run_canonical_scan.sh` runs the canonical
      `hourly_bullish_scan_v10.py` unchanged and trims its stdout for delivery; the full
      output is still written by the scanner itself. No model is on the signal path, so a
      provider outage can no longer blind the trader. Verified: the converted job runs
      `ok`, delivers, and completes in ~5s (was ~225s via the model).
- [x] **The scan file is now written atomically** (temp file + rename). It was written
      with a truncate-then-write, so a reader could open a half-written file; the
      bridge picks the newest scan by name, and a truncated scan still has its header, so
      it parses as "no passers" and the trader concludes there was no setup. The overlap
      is real — the scan fires at :30 past each hour and the trader also ticks at :30.
- [x] **DECIDED 2026-12-11: the hourly scan results no longer go to Telegram.**
      The job `hourly-bullish-scan` (5d2e77ac-3924-421d-9fd0-f81315d416a0) now has
      `delivery.mode: none`. The scan still runs hourly and still writes the file the
      trader reads — only the Telegram message is gone. Verified: a forced run wrote
      `scans/<UTC>_bullish.txt` and delivered nothing to Telegram.
- [x] **Scan FAILURES still reach Telegram.** Setting `delivery.mode: none` also
      silences the failure alert, so a separate route was configured through the CLI
      (`openclaw cron edit --failure-alert ... --failure-alert-to telegram:7381765039
      --failure-alert-after 1 --failure-alert-cooldown 1h`). Verified by deliberately
      breaking the scanner: the run failed and Telegram received
      "Automation hourly-bullish-scan failed ... command exited with code 1".
      **The agent automations tool cannot set this** — its update patch has no
      `failureDestination`, and it refuses command-payload jobs entirely.
- [ ] **Captain decision — if you want a conversational summary back.** That needs a
      model back on the path and it should be a SECOND, non-blocking step - never the
      thing that writes the file.

### 2026-12-03 — the intraday runner could double-sell a position <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **The intraday runner had no pending-order guard.** A pending order is not a
      position, so the state file could not see it. The chain: the runner submits an
      exit, the order is ACCEPTED but not yet filled, the runner clears `state.side`,
      the next tick's reconcile re-adopts the position from the broker, the exit
      condition still holds, and a SECOND exit order goes out. If the first order
      then fills, the position is sold twice and the account goes SHORT.
- [x] **My own 12-02 change made this three times more likely.** Widening the EOD
      buffer from 5 to 15 minutes gave the exit three chances to flatten (14:45 /
      14:50 / 14:55) instead of one — and the EOD exit sits in exactly the window
      where a market order is most likely to sit unfilled. A self-inflicted risk from
      my own fix, caught before it could fire.
- [x] **A working SPY order now blocks every new SPY order** (EOD exit, regular
      exit, entry). Orders for other symbols are ignored; if the order list cannot be
      fetched the runner warns and proceeds, matching the trader's behaviour. The
      trader has had this guard since 2026-11-26 (a DIS order sat 'accepted'
      unfilled and the next tick bought it again); the intraday runner never did.
- [x] **`test_intraday_pending_order.py`** drives the real `run_tick` with a fake
      broker: a working order blocks the entry, the exit and the EOD exit; with
      nothing in flight orders still flow; non-SPY orders do not block.
- [ ] **Captain decision — the intraday runner still cannot short.** 422s again
      today at RSI 75.5-81.1. The rejected-order guard keeps the state clean, but
      the signals are still lost. Round to whole shares, scale the notional down, or
      drop shorts.

### 2026-12-03 — the first 4/4 setup since the bridge fix, and TWO blocks stopped it <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **PYPL cleared all four criteria** (vol 1.46x, RSI 55.2, RS +3.39%, MACD above
      signal with rising hist) — the first full pass since the bridge fix on 11/23.
      Verified against the file and reproduced independently through the scanner's own
      code path (1.4604x -> 1.46x, MATCH).
- [x] **The trader did not buy it, for two separate reasons — only one of which
      was visible.**
      - *09:00 tick (silent):* the strategy held 5 positions because an NFLX exit had
        been submitted but not yet filled, so `evaluate()` returned `[]` at
        `max_positions=5`. PYPL was never proposed and nothing in the log said why.
      - *09:30 tick (logged):* with NFLX filled, PYPL was proposed and the risk layer
        denied it — `Strategy rsi_stock budget $24628 > $17709`.
      Both blocks are real constraints; only one was observable. Now the cap is stated
      out loud ("at position cap (5/5) — no entries this tick") so a constraint can
      never again be mistaken for a broken signal path.
- [x] **The 25% strategy budget and `max_positions: 5` contradict each other.**
      The strategy wants 5 x $5,000 = $25,000, but the budget is 25% of buying_power
      = $17,709 — about 3.5 positions. And buying_power FALLS as positions are
      opened (12-01: -$11,825 for a ~$9.6k buy; -$15,899 for ~$10.0k), so the cap is a
      ratchet: the strategy shrinks its own allowance with every purchase.
- [ ] **Captain decision — budget base and size (REVISED, my 12-01 advice was
      wrong).** I previously suggested budgeting on equity instead of buying_power.
      For THIS account that is much TIGHTER, not looser: buying_power is 2.85x
      equity ($70,836 vs $24,847), so 25% of equity is only $6,212 — about one
      position. Do not apply that advice. The real options:
      (a) budget on buying_power but freeze the base at the day's start, so the cap
          cannot shrink as the strategy buys;
      (b) raise `position_size_dollars` is the wrong direction — the cap binds
          first;
      (c) reduce `max_positions` to match the budget the cap actually allows (3-4),
          so the two config values stop contradicting each other.
      Recommendation: (a) — it preserves the current intent (a concentration cap)
          without the ratchet, and keeps 5 positions reachable.
- [ ] **The intraday runner still cannot short.** Four 422s today at RSI 75.5-81.1
      — genuine overbought signals, all rejected as fractional short sales. The
      rejected-order guard means nothing is corrupted, but the signals are still lost.

### 2026-12-02 — session calendar is cached; the EOD exit can now retry <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **The session calendar is fetched once per day and cached.** The stack made
      ~90 calendar calls a day, so a transient timeout could skip a tick — and a
      skipped tick means that tick's exit logic never runs. A read timeout at
      10:40 CT did exactly that today (the runner was flat, so nothing was
      unmanaged). The cache is shared by the runner and the trader and written
      atomically; an unreachable calendar with no cache still raises, so callers
      keep failing closed.
- [x] **The EOD exit window went from 5 minutes to 15.** With 5 minutes the exit
      fired on exactly one tick (14:55 CT) and the next tick is off-hours, so a
      failed submission rode the position overnight with no retry. Now three
      ticks (14:45/14:50/14:55) to flatten before the close.
- [x] **Fixed a test of mine that had silently stopped testing.**
      `test_intraday_entry_guard` pinned `state.date="2026-12-01"` — the day I
      wrote it. The runner rolls state on a date change, which zeroes
      `current_equity`, so the entry path bailed early and every assertion failed
      for the wrong reason. It passed on 12-01 and broke on 12-02. That test
      guards the rejected-order fix, so a green-but-not-testing test was worse
      than no test. The other four suites are date-independent (verified).
- [ ] **Captain decision — the volume drought has an end date; do not relax the
      filter.** The 20d baseline still contains heavy mid-November days, so
      December's lighter tape (SPY 42.0M vs a 64.2M baseline) reads as a
      drought. As December sessions roll in, the baseline falls: at SPY's current
      pace the 1.2x threshold drops from ~76.5M to ~68.4M after ~10 December
      sessions. **No name flips to a full pass under a median baseline either**
      (GOOGL 1.05x -> 1.16x, still short of 1.2x), so the mean is not the
      problem and the filter is doing its job. Recommendation: wait for the
      baseline to normalise rather than lower the 1.2x threshold — the existing
      backtest (10 near-miss names, 20% WR, -$76.85) says relaxing it loses
      money.

### 2026-12-02 — the canonical scanner was untracked; volume drought was real <!-- project: github.com/agenteagle0001/trading-scripts -->

- [x] **Tracked `agents/stock-scanner/hourly_bullish_scan_v10.py`.** The live
      scanner existed only as an untracked file — one `git clean` from gone, and
      nothing in the repo recorded which version was canonical. Today's incident
      proved the gap matters: a fresh `v11` was written from scratch to "fix" a
      volume drought and reported **0.14-0.57x for all 30 names**. The drought was
      an artifact — the fork compared the PARTIAL current session's volume against
      a full-day 20d average. v10 already trims the partial bar. The fork was
      deleted, but nothing prevented the next one. Now tracked and reviewable.
- [x] **Verified today's zero-pass is REAL, not another artifact.** 2026-12-01 was
      a **full** session (Alpaca calendar: 09:30-16:00 ET). Its volume was
      genuinely low (SPY 42.0M vs a 64.2M November mean) — structurally lighter
      December tape, not a stale bar. The scanner's VOLx arithmetic was
      reproduced from raw yfinance for 7 names: exact matches (DIS 1.37x, GOOGL
      1.05x, META 0.88x, AVGO 0.81x, QCOM 0.66x, PYPL 0.83x, TSLA 0.97x).
- [x] **Tested the obvious alternative and rejected it.** The 20d baseline is a
      MEAN and its window contains a 151M outlier (2026-11-20), so a MEDIAN
      baseline looked like the fix. It is not: **no name flips to a full pass
      under a median baseline** (GOOGL 1.05x -> 1.16x, still short of 1.2x).
      Volume is genuinely absent, so the filter is doing its job.
- [ ] **Captain decision — the strategy is now frozen by two independent caps.**
      `rsi_stock` holds 5 positions and `max_positions` is 5, so `evaluate()`
      returns `[]` before any risk check runs; and the portfolio is **$8,218 over
      its 25% strategy budget** ($24,639 exposure vs $16,421). Either cap alone
      would block every new entry, so today even a 4/4 setup could not have been
      bought. This is the budget-shrinkage issue from 12-01, now compounded by the
      position cap. Until one is changed, the scanner can clear a name and the
      trader still will not act.
- [ ] **Watch — a calendar timeout skips a whole tick.** 2026-12-02 10:40 CT: one
      read timeout on `/v2/calendar` made the runner skip the tick (fail-closed,
      recovered on the next). The runner was flat, so nothing was unmanaged. But the
      trader and runner make **~90 calendar calls a day**, and a timeout while a
      position is open means that tick's **exit logic never runs**. Worth a cached
      session (fetch once per day, reuse) rather than a live call per tick.

### 2026-12-01 — the risk layer was measuring proposals in fake dollars <!-- project: github.com/agenteagle0001/trading-scripts -->
- [x] **Proposals now carry a true notional** (`TradeProposal.notional`, set by
      rsi_stock to qty * price). The risk layer budgets in dollars and measures
      open positions with `Position.exposure()` (real market value), but
      proposals were measured with `prop.qty * 100` — a hardcoded $100/share
      proxy. GOOGL booked $1,600 against a true $4,737; TSLA booked $1,200
      against $5,000; BAC booked $10,100 against $4,975.
- [x] **Same-tick fills now count against the next proposal.** The registry is
      only re-synced from the broker BETWEEN ticks, so two proposals in one
      tick were each checked against the same stale exposure and both could
      pass. Both bugs fired on 12/01, the first day with multiple simultaneous
      setups: at the 09:30 tick TSLA ($5,025) and NFLX ($4,970) each passed a
      $20,456 budget against a stale $14,663, and true running exposure
      finished at $24,658 — **$4,203 over**. The account ended the day 5
      positions deep with a basket the risk layer had never approved.
- [x] **Rejected entry orders no longer become positions** (intraday runner).
      `submit_order` returns a rejection as a dict rather than raising, so the
      runner wrote side=short/qty=1.69 for orders Alpaca never took (422:
      fractional shorts). Reconcile cleared it next tick, but in between the
      runner believed it held a position it did not and `trades_today` counted
      3 trades that never happened on 12/01.
- [x] **Added `test_risk_exposure.py` and `test_intraday_entry_guard.py`** —
      the first drives the real risk layer through a faithful replay of 12/01's
      09:30 tick (NFLX is now denied); the second drives the real `run_tick`
      with a fake broker.
- [ ] **Captain decision — the budget cap shrinks as the strategy buys.**
      `per_strategy_budget_pct` is 25% of **buying_power**, and buying_power
      falls as positions are opened ($93.6k at 08:30 → $66.3k at 14:30 as the
      five positions went on). So the budget shrank from $23,404 to $16,586
      while true exposure grew to $24,850 — the portfolio is now **over its own
      budget** and new entries are denied. Options: budget on equity instead of
      buying_power, or scale `position_size_dollars` with buying power. This is
      the old 11/03 sizing-vs-budget TODO, now sharper because the exposure
      figures are finally real.
- [ ] **Captain decision — the intraday runner still cannot short.** `qty =
      round(notional/price, 2)` produces a fractional size and Alpaca rejects
      fractional short sales (422). On 12/01 it tried three times at RSI ~78
      (overbought 75) — genuine short signals the strategy cannot express. The
      rejected-order guard now stops it corrupting state, but the signals are
      still lost. Options: round shorts to whole shares (1 share ~ $740 vs. the
      5%-of-equity target of ~$1,240), scale the notional down, or drop shorts.

### 2026-11-30 — market session hours from the broker calendar
- [x] **New `trading/v2/core/session.py`** — session hours from the broker's
      `/v2/calendar`: regular hours in Eastern, converted to Central. Half days
      (1pm ET close) and holidays handled. `CENTRAL` is now `ZoneInfo`, so DST is
      followed instead of hardcoded.
- [x] **Runner, trader and watchdog off the fixed -5 offset.** The fixed -5 was
      Eastern: Chicago is -6 in winter, so after DST ends every gate shifted an
      hour early. It equalled Central only in summer, which is why it hid.
- [x] **Trader refuses to trade a closed market** and fails closed if the
      calendar is unreachable. On Thanksgiving it had ticked 14 times and put a
      DIS buy into a market that never opened; Alpaca held it until the next
      morning's open and filled it at an unvalidated price.
- [x] **Watchdog covers the trader's real tick window** (08:00-14:30 CT) using
      real Central time. Deliberately broker-independent — a watchdog that needs
      the broker to check the broker is useless when the broker is down.
- [x] **Bar window fix:** Alpaca's `limit` returns the OLDEST N bars of the
      window, not the newest, so the intraday RSI window froze once the day
      exceeded 100 bars. Now takes the tail of a full-day fetch.
- [x] **Realized P&L recorded on exit** — the 1% daily-loss cap had never
      measured anything (every round trip left the counter at 0.0).
- [x] **Failed exit keeps the position** so the next tick retries instead of
      tracking a position the broker never closed.
- [x] **Added `trading/v2/scripts/test_session_hours.py`** — pins normal day,
      half day, holiday, DST framing, fail-closed on outage, and the watchdog's
      broker-independence.
- [x] **Crontab baseline re-captured.** Drift was the additive Instagram job
      added 11-19; every v2 trading line was byte-identical and nothing was
      removed. Baseline had been stale since 10/08, so the check was alerting
      every night against a legitimate change.
- [ ] **Captain decision:** the intraday runner still cannot short. `qty =
      round(notional/price, 2)` produces a fractional size and Alpaca rejects
      fractional short sales (422 "fractional orders cannot be sold short").
      Options: round shorts to whole shares (1 share ~ $720 vs. the 5%-of-equity
      target of ~$1,240), scale the notional down, or drop shorts. Paper account,
      so no real money at risk — but the short side is 100% inert and the
      strategy has never once shorted.

### Needs Captain decision
- [ ] **Re-enable / confirm v2 crontab integrity check** — `crontab_integrity_check.py`
      runs nightly 23:30 and compares against a baseline. It alerts on drift but does NOT
      restore. Baseline was re-captured 10/07 (by unknown actor) which is what reverted the
      real trader lines. Decide: keep as alarm-only, or make it authoritative.
- [ ] **SPY ML retrain cron** — still paused. Model is 189 days stale (train_final.py).
      Decide whether to retrain + re-enable, or leave v2 off the ML path entirely.
- [ ] **Volume threshold** — data says keep 1.0–1.2×. But 0/30 days dominate.
      Alternative to explore: trend filter (price > 20d MA) instead of volume relaxation.
- [ ] **TP/SL review for the new rsi_stock** — currently 8% TP / 4% SL / 4% trail.
      TSLA ran +10.5% before exits were broken, so the band is untested against real signals.

### Housekeeping
- [x] **Instagram duplicate background** (fixed 2026-11-19): pool exhausted to 0 unused and
      `auto_replenish()` only warned instead of fetching. Fixed LRU ordering + skip-previous
      in `select_background()`, made `auto_replenish()` actually fetch, added 6:30am cron.
      Pool 120 -> 177.
- [x] **Bug #5 — peak_price didn't persist across process restarts** (fixed 2026-11-04):
      trailing stop was measuring from entry, not the real high-water mark, making it a
      duplicate of the fixed stop-loss. Fix: `Journal.update_peak()` + restore in trader.py.
- [x] **Bug #6 — orphan SPY position with NO active exit** (fixed 2026-11-04): intraday runner
      had no broker reconciliation, so state/broker drift left 3.01 shares unmanaged.
      Fix: `reconcile_state_with_broker()` at top of every run_tick(). Verified closed.
- [ ] **rsi_stock sizing vs budget mismatch** (found 2026-11-03) — SUPERSEDED by the
      2026-12-01 entry above. The original note assumed "risk layer is working correctly";
      it was not, and the exposure figures were wrong. The remaining question is
      unchanged in kind but sharper: budget on buying_power (which shrinks as you buy)
      vs. equity, and whether `position_size_dollars` should scale with buying power.
- [ ] `trading/watchdog.py` (telegram session) is orphaned — crontab now points at
      `trading/v2/scripts/watchdog.py` instead. Decide: delete mine, or keep as fallback.
- [ ] Kalshi October was −$8.31 (first losing month since June). Watch whether the
      revised hour/day filters (shipped 2026-11-13) recover it.
- [x] Kalshi $0.90 cap enforcement on the mispricing-override path — SHIPPED 2026-11-13.
      Tier-3 returned True on the override BEFORE checking the cap, letting $0.95-$1.00
      contracts in (65 trades, 96.9% WR, -$1.66 net). Cap checks now run first, on both
      YES and NO paths. Worth +$7 all-history, avg/trade +$0.453→+$0.560.
- [x] Kalshi sizing display lie — SHIPPED 2026-11-13. `live_trader.MAX_LOSS_PER_TRADE=2.50`
      was display-only; `executor.TARGET_DOLLAR=4.00` actually sized orders. Logs
      understated real per-trade risk by ~60% (observed worst loss -$4.53). Now imported
      from executor as single source of truth.
- [ ] Kalshi TARGET_DOLLAR=$4.00 → $2.50: halves max win AND max loss per trade.
      A single loss goes from 56% of an avg week to ~35%. Risk-scale decision, not edge.
      Only 2 of 19 -$4+ losses had entry >=$0.90, so the price cap does NOT fix this.
- [ ] Kalshi daily loss cap: backtest showed marginal/negative value once hours fixed
      (all-history +$152.79 at cap -$4 vs +$164.49 uncapped, maxDD only -$13.85 vs -$14.45).
      Probably skip.

### Future (Phase 2)
- [ ] Earnings-date filter for scanner (skipped — extra yfinance load)
- [ ] Scanner RSI auto-tuning from recent distribution
- [ ] Git repo for trading-scripts (currently no version control → risky)

---

## Change Log

- **2026-11-19 07:20** — telegram session: Instagram duplicate background fixed. Pool had
  exhausted to 0 unused (120/120 used) and nothing ever replenished it — `auto_replenish()`
  only warned, and no fetch cron existed. Three compounding bugs: (1) pool exhaustion,
  (2) `mark_background_used()` didn't reorder on reuse so there was no LRU signal,
  (3) exhausted-pool fallback picked arbitrarily. Fixed: LRU ordering + explicit skip of
  previous post's background, `auto_replenish()` now actually fetches, new 6:30am replenish
  cron. Pool 120 -> 177 (62 unused).

- **2026-11-04 13:55** — telegram session: exit-criteria review found 2 more bugs (peak_price
  persistence, orphan SPY position). Both fixed and verified live. Orphan closed at +0.33%.
- **2026-11-03 13:45** — telegram session: first full day with 11/02 fixes live. KO entered at
  09:00 CT via scanner bridge. All ticks clean. Noted rsi_stock sizing-vs-budget mismatch.
- **2026-11-02 10:30** — telegram session: v2 correctness fixes shipped + verified live.
  TSLA exited +$1,500.30. PEP/PYPL/COST entered via the now-working scanner bridge.
- **2026-10-30 08:45** — telegram session: updated after main-session handoff.
- **2026-10-23 09:09** — telegram session: scanner parser fixed, bridge firing.
- **2026-10-12 10:48** — telegram session: vix_spread_matrix chain fix verified.
- **2026-09-30 13:30** — telegram session: created this file + cross-session protocol.

### Kalshi BTC trader — RESTART + REPAIR (2026-12-06)
- [x] **Two hung `live_trader.py --once` processes** (started Dec 2 22:55 and Dec 3 07:05,
      alive 3.9 + 3.6 days). Killed by explicit PID. Root cause: `requests.get` calls
      with **no timeout** in `kalshi/executor.py` (get_realized_vol OHLC, get_position,
      check_orders_in_market) — a stalled read wedged the process forever while the
      5-min cron kept spawning replacements. Added `timeout=` to all three.
- [x] **Trading had been dead since 2026-11-25 02:42 UTC** (last real fill). 157 order
      attempts were rejected `400 insufficient_balance`. Cause: collateral is split per
      exchange shard — $52.12 total but only **$2.49 on shard 2** (where KXBTC15M books);
      $49.62 sat on shard 0 and was not spendable there. `execute_trade` now caps
      sizing by cash actually available on the trading shard.
- [x] **Silent no-trade loop**: `get_position()` returned ANY market position, and the
      account holds a `KXMVECROSSCATEGORY` election-market position, so the trader
      believed it was already in a position and skipped every cycle. The stale-date
      regex did not match that ticker, so the stale-clear branch never ran and the
      block was permanent. `get_position()` now filters to the `KXBTC` series.
- [x] **Ledger overstated P&L by $213.36**: claimed **+$144.66**, truth was **-$68.70**.
      653 trades that never filled carried win/loss P&L (a GTC order can report
      fill_count 0.00 and never fill). Added `kalshi/reconcile_ledger.py` (fills +
      settlements APIs as truth) — ledger now reconciles to the API at **-$68.70,
      delta $0.00**. `live_trader.resolve_trades()` rewritten to use settlements
      (authoritative; includes fees) and to allocate across duplicate rows.
- [x] **Monthly truth from settlements** (was masked by the phantom ledger):
      Sep +$1.68 | Oct -$33.32 | Nov -$37.06. The strategy was losing money.
- [x] **Sizing overshot the risk cap**: `round(TARGET/price)` exceeded $4.00 on 38
      price points (e.g. $0.88 -> 5 contracts = $4.40). Now floor division.
- [x] **Kalshi entry rounding** - DONE 2026-12-08 (commit `2ff10f0`): nearest-cent
      price snapped to the market's grid + `fill_or_kill`. Live fills are whole
      contracts at a valid tick.
- [x] **Daily loss cap / circuit breaker** - DONE 2026-12-08 (commit `d7e9ec9`):
      $6 daily loss cap on the Kalshi trader, counted against realized + pending.
- [x] **Depth-ratio garbage poisoned the ML scaler** (2026-12-06, found while relaying a
      cron-tick log). `yes_depth_ratio = total_yes / (total_no + 1e-10)` produced values up to
      **1.8e16** on a one-sided book (the `+1e-10` guard avoided ZeroDivisionError but made
      the ratio explode). This is V4 feature #8, so the *trained* scaler for it was
      `mean=2.29e14, scale_=1.83e15` — at inference a one-sided book scaled to ~9.7 and could
      flip a prediction. 259 of the last 20,000 log lines carried a garbage ratio.
      Fix: `safe_ratio()` in `executor.py` (both the Kraken OFI and Kalshi depth ratios,
      bounded to [0,100]) + clip `kdepth` in `retrain_from_log.py` so history is re-fitted
      clean. **The Monday 00:00 retrain will now fit a sane scaler (std 2.07e15 -> 14.46).**
      Verified: retrain data path loads 137 samples, all finite, no model write / no git push.
- [ ] **Retrain label semantics** — `retrain_from_log.py` trains on ALL resolved *signal*
      entries, not just traded ones, and the label is the market outcome (`result == "yes"`).
      Verified against settlements: 89 verifiable entries, **0 mismatches**. The 48 entries on
      never-filled tickers are untraded signals with correct market outcomes — legitimate
      training data, NOT contamination. No change needed.
