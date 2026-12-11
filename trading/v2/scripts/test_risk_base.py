#!/usr/bin/env python3
"""Regression test: the risk caps must be measured against equity or cash.

Why this exists
---------------
The risk layer measured every percentage cap against BUYING POWER. On this
paper account the multiplier is 4, so buying power is margin, not size:

    cash          \$13,395
    buying power  \$84,039
    equity        \$24,273

Measured against buying power, the caps read:

    max exposure    \$50,423   (208% of equity)
    strategy budget \$21,009   (87% of equity)
    sector cap      \$25,212   (104% of equity)

None of those is a limit. The broker will always offer more buying power,
so a percentage of it cannot bound anything. Measured against equity they
become \$14,564 / \$6,068 / \$7,282.

Buying power is not an allowed base at all: the config rejects it, and a
missing base fails CLOSED (no entries) rather than falling back to margin.

Run:  python3 trading/v2/scripts/test_risk_base.py
Exit code 0 = pass, 1 = fail.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

import yaml

from core.risk import RiskConfig, RiskLayer

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


EQUITY = 24273.25
CASH = 13394.97
BUYING_POWER = 84039.06


def layer(base="equity", equity=EQUITY, cash=CASH, buying_power=BUYING_POWER, **kw):
    cfg = RiskConfig(base=base, **kw)
    return RiskLayer(cfg, buying_power, equity=equity, cash=cash)


print("== 1. the caps are measured against equity ==")
caps = layer().caps()
check("max exposure is 60% of equity",
      abs(caps["max_total_exposure"] - EQUITY * 0.60) < 0.01, f"got {caps['max_total_exposure']}")
check("strategy budget is 25% of equity",
      abs(caps["strategy_budget"] - EQUITY * 0.25) < 0.01, f"got {caps['strategy_budget']}")
check("sector cap is 30% of equity",
      abs(caps["sector_cap"] - EQUITY * 0.30) < 0.01, f"got {caps['sector_cap']}")
check("the old buying-power number is gone",
      caps["max_total_exposure"] < BUYING_POWER * 0.60,
      f"got {caps['max_total_exposure']}")

print("\n== 2. buying power does not move a single cap ==")
huge = layer(buying_power=10_000_000).caps()
check("the caps are identical with 10x the buying power",
      huge["max_total_exposure"] == caps["max_total_exposure"]
      and huge["strategy_budget"] == caps["strategy_budget"]
      and huge["sector_cap"] == caps["sector_cap"],
      f"got {huge}")

print("\n== 3. cash is available as the base ==")
cash_caps = layer(base="cash").caps()
check("the base is cash", cash_caps["base_name"] == "cash")
check("max exposure is 60% of cash",
      abs(cash_caps["max_total_exposure"] - CASH * 0.60) < 0.01,
      f"got {cash_caps['max_total_exposure']}")

print("\n== 4. buying power is not an allowed base ==")
try:
    layer(base="buying_power")
    check("an invalid base is rejected", False, "no error raised")
except ValueError as exc:
    check("an invalid base is rejected", True)
    check("the error says why", "margin" in str(exc) or "lever" in str(exc), f"got {exc}")

print("\n== 5. a missing base fails closed, it does not fall back to margin ==")
blind = layer(equity=0, cash=0)
check("the base is unavailable", not blind.base_is_available)
check("entries are denied", not blind.check_trade(
    current_exposure=0.0, current_position_count=0, strategy="rsi_stock",
    proposed_exposure=100.0).allowed)
check("the denial explains itself",
      "base unavailable" in blind.check_trade(
          current_exposure=0.0, current_position_count=0, strategy="rsi_stock",
          proposed_exposure=100.0).reason)

print("\n== 6. the daily loss cap follows the same base ==")
r = layer(daily_loss_caps={"rsi_stock": 0.02})
r.set_daily_pnl("rsi_stock", realized=-EQUITY * 0.02 - 1, unrealized=0)
check("the daily cap is 2% of equity",
      not r.check_trade(current_exposure=0.0, current_position_count=0,
                        strategy="rsi_stock", proposed_exposure=100.0).allowed)
r2 = layer(base="cash", daily_loss_caps={"rsi_stock": 0.02})
r2.set_daily_pnl("rsi_stock", realized=-CASH * 0.02 - 1, unrealized=0)
check("the daily cap follows the cash base too",
      not r2.check_trade(current_exposure=0.0, current_position_count=0,
                         strategy="rsi_stock", proposed_exposure=100.0).allowed)

print("\n== 7. the trader hands the risk layer equity AND cash ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("cash is passed", "cash=cash" in src)
check("equity is passed", "equity=equity" in src)
check("the equity fallback to buying power is gone",
      'account.get("portfolio_value") or buying_power' not in src)
check("the tick log states the base", "risk base:" in src)

print("\n== 8. the config picks the base ==")
cfg = yaml.safe_load(open(os.path.join(V2_DIR, "config.yaml")))
check("the config sets base: equity", cfg["risk"].get("base") == "equity",
      f"got {cfg['risk'].get('base')}")

print("\n== 9. the intraday runner already used equity ==")
runner = open(os.path.join(V2_DIR, "spy_intraday_runner.py")).read()
check("the runner sizes off equity", "current_equity" in runner)
check("the runner never used buying power", "buying_power" not in runner)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
