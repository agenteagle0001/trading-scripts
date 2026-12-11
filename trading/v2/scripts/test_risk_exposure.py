#!/usr/bin/env python3
"""Regression test: the risk layer must measure proposals in real dollars.

Why this exists
---------------
The risk layer budgets in dollars. Open positions are measured with
`Position.exposure()`, which is real market value. Proposals were measured
with `prop.qty * 100` — a hardcoded $100-per-share proxy that happens to
be roughly right for a $100 stock and badly wrong for anything else:

    GOOGL  16 sh @ $296.05 -> true $4,737, booked $1,600  (UNDER by $3,137)
    TSLA   12 sh @ $416.63 -> true $5,000, booked $1,200  (UNDER by $3,800)
    BAC   101 sh @ $ 49.26 -> true $4,975, booked $10,100 (OVER  by $5,125)

A second, compounding bug: the registry is only re-synced from the broker
BETWEEN ticks, so two proposals in the same tick are each checked against
the same stale exposure. Both can pass a check that neither would pass
alone.

Both bugs fired on 2026-12-01. At the 09:30 tick TSLA ($5,025) and NFLX
($4,970) were each checked against a stale $14,663 exposure; both passed a
$20,456 budget, and the true running exposure finished at $24,658 —
$4,203 over. The account ended the day 5 positions deep with a basket the
risk layer had never actually approved.

This test pins both fixes.

Run:  python3 trading/v2/scripts/test_risk_exposure.py
Exit code 0 = pass, 1 = fail.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

import importlib.util

_spec = importlib.util.spec_from_file_location("v2_trader", os.path.join(V2_DIR, "trader.py"))
trader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trader)

from core.risk import RiskConfig, RiskLayer
from strategies.base import TradeProposal

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


class FakeProp:
    def __init__(self, symbol, qty, notional=None, tags=None, limit_price=None):
        self.symbol = symbol
        self.qty = qty
        self.notional = notional
        self.tags = tags or {}
        self.limit_price = limit_price


print("== 1. proposals are measured in real dollars ==")
prop = FakeProp("GOOGL", 16, notional=16 * 296.05)
check("a proposal with a known notional uses it",
      trader._proposed_notional(prop) == 16 * 296.05,
      f"got {trader._proposed_notional(prop)}")

print("\n== 2. the qty*100 fallback is unchanged for the options path ==")
# vix_spread_matrix never traded and its proposals carry no notional, so its
# figure must stay byte-identical to the old behaviour.
opt = FakeProp("SPY261218C00650000", 2, notional=None, limit_price=3.25)
check("options proposal still books qty*100",
      trader._proposed_notional(opt) == 200, f"got {trader._proposed_notional(opt)}")
check("options proposal is NOT changed to a premium-based figure",
      trader._proposed_notional(opt) != 2 * 100 * 3.25,
      "a spread's dollar risk is its width, not its premium — leave that model alone")

print("\n== 3. the two proxies disagree in both directions ==")
rows = [("GOOGL", 16, 296.05), ("QCOM", 29, 170.83), ("TSLA", 12, 416.63),
        ("NFLX", 81, 61.12), ("BAC", 101, 49.26)]
for sym, qty, price in rows:
    true_n = qty * price
    fake_n = qty * 100
    p = FakeProp(sym, qty, notional=true_n)
    check(f"{sym}: books true notional ${true_n:,.0f} not ${fake_n:,.0f}",
          trader._proposed_notional(p) == true_n,
          f"got {trader._proposed_notional(p)}")

print("\n== 4. in-tick exposure accumulates across proposals ==")
t = trader._TickExposure()
check("starts empty", t.total == 0.0 and t.strategy("rsi_stock") == 0.0)
t.add("rsi_stock", "tech", 5000.0)
check("total tracks the addition", t.total == 5000.0, f"got {t.total}")
check("per-strategy tracks the addition", t.strategy("rsi_stock") == 5000.0)
check("per-sector tracks the addition", t.sector("tech") == 5000.0)
t.add("rsi_stock", "tech", 2000.0)
check("a second addition accumulates", t.total == 7000.0, f"got {t.total}")
check("per-strategy accumulates both", t.strategy("rsi_stock") == 7000.0)
check("per-sector accumulates both", t.sector("tech") == 7000.0)
t.add("vix_spread_matrix", "index", 100.0)
check("a different strategy is tracked separately", t.strategy("vix_spread_matrix") == 100.0)
check("total still sums everything", t.total == 7100.0, f"got {t.total}")
check("a different sector is tracked separately", t.sector("index") == 100.0)

print("\n== 5. faithful replay: today's 09:30 tick under the equity base ==")
# Exact figures from the live 2026-12-01 09:30 tick.
#
# 2026-12-11: the caps are measured against EQUITY, not buying power. On
# this account buying power was 4x cash (paper multiplier), so the old
# budget of 25% x $81,822 = $20,455 was 83% of the account's real size.
# The equity-based budget is 25% x $24,583 = $6,146.
EQUITY = 24583.0
BUYING_POWER = 81822.0
budget = EQUITY * 0.25
prior_exposure = 4950.0 + 4788.0 + 4925.0   # DIS + GOOGL + QCOM
TSLA_NOTIONAL = 12 * 418.756666
NFLX_NOTIONAL = 81 * 61.36

risk = RiskLayer(RiskConfig(max_total_exposure_pct=0.60, max_open_positions=8,
                             per_strategy_budget_pct=0.25, per_sector_cap_pct=0.30,
                             drawdown_pause_pct=0.10, rolling_window=20,
                             drawdown_min_trades=10),
                  BUYING_POWER, equity=EQUITY, cash=13683.0)


def replay(prior):
    """Run the two proposals against the risk layer, return what was allowed."""
    tick = trader._TickExposure()
    allowed, running = [], prior
    for sym, notional in (("TSLA", TSLA_NOTIONAL), ("NFLX", NFLX_NOTIONAL)):
        res = risk.check_trade(
            current_exposure=running + tick.total,
            current_position_count=3 + len(allowed),
            strategy="rsi_stock",
            proposed_exposure=notional,
            strategy_exposure=prior + tick.strategy("rsi_stock"),
            sector="auto", sector_exposure=tick.sector("auto"))
        if res.allowed:
            allowed.append(sym)
            tick.add("rsi_stock", "auto", notional)
            running += notional
    return allowed, running


# (a) The basket that actually existed at 09:30 on 12/01: $14,663 of prior
# rsi_stock exposure. Against an equity-based budget of $6,146 it was
# already 2.4x over, so the FIRST proposal is denied too. That is the whole
# point: the old code allowed a $24,658 basket on a $24,583 account.
allowed_full, running_full = replay(prior_exposure)
check("the 12/01 basket is denied from the first proposal",
      allowed_full == [], f"allowed {allowed_full}")
check("the prior book alone already exceeded the equity-based budget",
      prior_exposure > budget,
      f"${prior_exposure:,.0f} vs budget ${budget:,.0f}")

# (b) The same two proposals against a book that fits: the first fits, the
# second does not. This is the original intent of this test - a proposal is
# measured in real dollars, and the basket stops at the budget.
allowed_small, running_small = replay(950.0)
check("TSLA is allowed when the book fits", "TSLA" in allowed_small,
      f"allowed {allowed_small}")
check("NFLX is DENIED — the basket would exceed budget",
      "NFLX" not in allowed_small, f"allowed {allowed_small}")
check("true running exposure stays within the strategy budget",
      running_small <= budget, f"${running_small:,.0f} vs budget ${budget:,.0f}")

# (c) Sanity: the pre-fix path really did exceed the OLD budget, which is
# why this test existed in the first place.
old_budget = BUYING_POWER * 0.25
check("the old behaviour would have let NFLX through",
      prior_exposure + TSLA_NOTIONAL + NFLX_NOTIONAL > old_budget,
      "sanity: the pre-fix path really did exceed budget")

print("\n== 6. the two fixes are wired into the live entry path ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("entry path uses _proposed_notional", "proposed_exposure=_proposed_notional(prop)" in src)
check("entry path adds in-tick exposure to the strategy budget",
      "tick_exposure.strategy(strat.name)" in src)
check("entry path adds in-tick exposure to the total cap",
      "registry.total_exposure() + tick_exposure.total" in src)
check("entry path adds in-tick exposure to the sector cap",
      "tick_exposure.sector(sector)" in src)
check("accepted proposals are recorded in the tracker",
      "tick_exposure.add(" in src)

rsi = open(os.path.join(V2_DIR, "strategies", "rsi_stock.py")).read()
check("rsi_stock declares its proposal notional", "notional=qty * price" in rsi)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
