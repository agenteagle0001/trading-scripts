#!/usr/bin/env python3
"""Regression test: rsi_stock must have a daily loss cap that counts open losses.

Why this exists
---------------
2026-12-10: the stock strategy lost $612.93 (-2.5% of a $24.3k equity
account) and NOT ONE guard fired. The risk layer had exposure, position
count, per-strategy budget, sector and rolling-drawdown guards — all of them
measure exposure or history, none of them measure what the DAY cost.

Two traps, both of which this test pins:

  * The cap must count REALIZED + UNREALIZED. MU's open leg was down $297.66
    at the worst moment while the realized part of the day was only -$102.72.
    A realized-only cap would have let the bigger loss through.

  * The cap must be a percentage of EQUITY, not of buying power. This account
    has cash $13,395 and buying power $84,039 (Alpaca's paper multiplier is
    4). A cap taken against buying power would be $1,680 instead of $485 —
    and then the guard that was supposed to stop a bad day would have let
    three bad days through.

Run:  python3 trading/v2/scripts/test_daily_loss_cap.py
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

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


EQUITY = 24273.25
BUYING_POWER = 84039.06
CAP_PCT = 0.02
CAP_DOLLARS = EQUITY * CAP_PCT


def layer(caps=None, max_daily=0.0):
    cfg = RiskConfig(max_daily_loss_pct=max_daily, daily_loss_caps=caps or {})
    return RiskLayer(cfg, BUYING_POWER, equity=EQUITY)


def entry_ok(risk, strategy="rsi_stock"):
    return risk.check_trade(
        current_exposure=5000.0,
        current_position_count=2,
        strategy=strategy,
        proposed_exposure=1000.0,
        strategy_exposure=1000.0,
        sector="tech",
        sector_exposure=1000.0,
    ).allowed


print("== 1. the cap exists for rsi_stock ==")
risk = layer(caps={"rsi_stock": CAP_PCT})
risk.set_daily_pnl("rsi_stock", realized=0.0, unrealized=0.0)
check("a clean day allows entries", entry_ok(risk))

print("\n== 2. the cap counts REALIZED losses ==")
risk.set_daily_pnl("rsi_stock", realized=-CAP_DOLLARS - 1.0, unrealized=0.0)
check("a realized loss over the cap denies entries", not entry_ok(risk))

print("\n== 3. the cap counts UNREALIZED losses too ==")
risk.set_daily_pnl("rsi_stock", realized=-100.0, unrealized=-400.0)
check("realized + unrealized over the cap denies entries", not entry_ok(risk))

print("\n== 4. the 12/10 day itself would have been blocked ==")
# The day closed down $612.93 (equity $24,575.53 -> $23,962.60). With the
# cap at $485 the strategy would have stopped adding to the day partway
# through it, which is the whole point of the guard.
risk.set_daily_pnl("rsi_stock", realized=-315.27, unrealized=-297.66)
check("the 12/10 loss is over the cap", not entry_ok(risk))

print("\n== 5. the unrealized half is what makes the difference ==")
# Realized alone (-$102.72) is far under the cap: a realized-only guard
# would have let the open leg keep bleeding.
risk.set_daily_pnl("rsi_stock", realized=-102.72, unrealized=-500.0)
check("an open loss on top of a small realized loss is blocked", not entry_ok(risk))

print("\n== 5b. and it is honest about its granularity ==")
# The MU leg pair alone (-$400.38) is UNDER the $485 cap. The guard stops
# entries once the day crosses the line; it does not pretend to have
# prevented every losing trade.
risk.set_daily_pnl("rsi_stock", realized=-102.72, unrealized=-297.66)
check("a $400 day is still under the cap", entry_ok(risk))

print("\n== 6. a profitable open position offsets the realized loss ==")
risk.set_daily_pnl("rsi_stock", realized=-300.0, unrealized=+400.0)
check("net positive allows entries", entry_ok(risk))

print("\n== 7. the cap is measured against EQUITY, not buying power ==")
risk = layer(caps={"rsi_stock": CAP_PCT})
cap_dollars = risk.equity * CAP_PCT
check("equity is used as the base", abs(cap_dollars - CAP_DOLLARS) < 0.01, f"got {cap_dollars}")
check("buying power would be a much larger cap",
      BUYING_POWER * CAP_PCT > CAP_DOLLARS * 3,
      "a buying-power base would be ~$1,680 vs $485")
risk.set_daily_pnl("rsi_stock", realized=-CAP_DOLLARS - 1.0, unrealized=0.0)
check("a loss between the two bases denies entries", not entry_ok(risk))

print("\n== 8. a strategy with no cap is unaffected ==")
risk = layer(caps={"rsi_stock": CAP_PCT})
risk.set_daily_pnl("vix_spread_matrix", realized=-9000.0, unrealized=0.0)
check("another strategy is not capped by rsi_stock's cap", entry_ok(risk, "vix_spread_matrix"))

print("\n== 9. the cap is off unless configured ==")
risk = layer()
risk.set_daily_pnl("rsi_stock", realized=-9000.0, unrealized=0.0)
check("no cap configured means no cap", entry_ok(risk))

print("\n== 10. the trader feeds the cap from the journal and the registry ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("realized comes from the journal", "journal.realized_today(strat.name)" in src)
check("unrealized comes from the registry",
      "p.unrealized_pl" in src)
check("both are handed to the risk layer", "risk.set_daily_pnl(" in src)

print("\n== 11. the config carries the cap ==")
import yaml
cfg = yaml.safe_load(open(os.path.join(V2_DIR, "config.yaml")))
check("rsi_stock has a 2% daily cap",
      cfg["risk"].get("daily_loss_caps", {}).get("rsi_stock") == 0.02,
      f"got {cfg['risk'].get('daily_loss_caps')}")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
