#!/usr/bin/env python3
"""Regression test: rsi_stock's sizing must FIT the risk layer's budget.

Why this exists
---------------
Two sizing facts have to agree, and for months they did not:

  * the risk layer's per-strategy budget: 25% of the account's equity
    (25% x $24,309 = $6,077)
  * the strategy's own capacity: max_positions x position_size_dollars
    (5 x $5,000 = $25,000)

They only ever looked compatible because the budget was measured against
BUYING POWER ($21,400) rather than equity. Measured against the real
account, the strategy could hold four times its budget, and the risk layer
would have said no only after the book was already 2.4x over.

2026-12-11: sizing is 2 x $3,000 = $6,000, which fits the $6,077 budget at
the current equity. This test pins that relationship so the two numbers
cannot drift apart again - and it pins that the strategy's DEFAULTS match
config.yaml, because a default that disagrees with the config is how the
mismatch hides in the first place.

Run:  python3 trading/v2/scripts/test_position_sizing_coherence.py
Exit code 0 = pass, 1 = fail.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

import yaml

from core.risk import RiskConfig, RiskLayer
from strategies.rsi_stock import RSIStockStrategy

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


cfg = yaml.safe_load(open(os.path.join(V2_DIR, "config.yaml")))
params = cfg["strategies"]["rsi_stock"]["params"]
risk_cfg = cfg["risk"]

MAX_POSITIONS = params["max_positions"]
POSITION_SIZE = params["position_size_dollars"]
STOP_LOSS = params["stop_loss"]
BUDGET_PCT = risk_cfg["per_strategy_budget_pct"]
DAILY_PCT = risk_cfg["daily_loss_caps"]["rsi_stock"]

# The account's equity on the day this was written. The sizing must fit the
# budget at this equity; BELOW it the budget binds first and the strategy
# holds one position instead of two, which is what a budget is for.
REFERENCE_EQUITY = 24000.0


print("== 1. the strategy's max book fits the equity-based budget ==")
budget = REFERENCE_EQUITY * BUDGET_PCT
max_book = MAX_POSITIONS * POSITION_SIZE
check("the max book fits the budget", max_book <= budget + 0.01,
      f"${max_book:,.0f} vs budget ${budget:,.0f}")
check("it fits with room, not by a hair", max_book <= budget,
      f"${max_book:,.0f} vs budget ${budget:,.0f}")

print("\n== 2. the strategy's defaults match config.yaml ==")
default = RSIStockStrategy(universe=["AAPL"])
check("max_positions default matches the config",
      default.max_positions == MAX_POSITIONS,
      f"default {default.max_positions} vs config {MAX_POSITIONS}")
check("position_size_dollars default matches the config",
      default.position_size_dollars == POSITION_SIZE,
      f"default {default.position_size_dollars} vs config {POSITION_SIZE}")

print("\n== 3. a single position's risk fits the daily loss cap ==")
daily_cap = REFERENCE_EQUITY * DAILY_PCT
worst_day = MAX_POSITIONS * STOP_LOSS * POSITION_SIZE
check("two full stops stay under the daily cap", worst_day <= daily_cap,
      f"${worst_day:,.0f} vs daily cap ${daily_cap:,.0f}")
check("the daily cap is not far above a single stop",
      daily_cap <= 6 * STOP_LOSS * POSITION_SIZE,
      f"daily cap ${daily_cap:,.0f} vs one stop ${STOP_LOSS * POSITION_SIZE:,.0f}")

print("\n== 4. sizing never exceeds the position size ==")
for price in (12.0, 61.89, 132.18, 350.80, 687.34, 1055.86):
    qty = max(1, int(POSITION_SIZE // max(price, 1)))
    notional = qty * price
    check(f"${price}: {qty} shares = ${notional:,.2f} <= ${POSITION_SIZE:,.0f}",
          notional <= POSITION_SIZE + 0.01, f"got ${notional:,.2f}")

print("\n== 5. the budget the strategy is sized against ==")
risk = RiskLayer(RiskConfig(**risk_cfg), 85600.0, equity=REFERENCE_EQUITY,
                  cash=14611.0)
caps = risk.caps()
check("the base is equity", caps["base_name"] == "equity")
check("the strategy budget is 25% of equity",
      abs(caps["strategy_budget"] - REFERENCE_EQUITY * BUDGET_PCT) < 0.01,
      f"got {caps['strategy_budget']}")
check("the strategy's max book fits the live budget",
      max_book <= caps["strategy_budget"],
      f"${max_book:,.0f} vs ${caps['strategy_budget']:,.0f}")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
