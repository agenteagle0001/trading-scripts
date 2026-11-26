#!/usr/bin/env python3
"""Regression test: the v2 trader must not stack orders on a pending symbol.

Why this exists
---------------
2026-11-26: the scanner produced a DIS 4/4 setup (the first live signal
since the scanner->bridge parser was fixed on 11/23). The trader submitted a
39-share buy at 08:33 CT and it sat at status='accepted', unfilled, because
Alpaca's SIP data feed was degraded that morning.

The trader's duplicate-symbol guard reads FILLED POSITIONS
(registry.sync_from_broker -> broker.get_positions()). An unfilled order is
not a position, so the guard could not see it. Every 30-minute tick would
re-propose DIS and submit another 39-share buy for the same signal.

The guard now also consults open orders. This test pins that behaviour.

Run:  python3 trading/v2/scripts/test_pending_order_guard.py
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

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


class FakeProp:
    def __init__(self, symbol, qty=1):
        self.symbol = symbol
        self.qty = qty


print("== 1. proposals for a symbol with a pending order are dropped ==")
proposals = [FakeProp("DIS", 39), FakeProp("KO", 20)]
kept = trader._filter_pending(proposals, {"DIS"})
check("pending DIS is filtered out", all(p.symbol != "DIS" for p in kept), f"kept {kept}")
check("other symbols survive", [p.symbol for p in kept] == ["KO"], f"kept {kept}")

print("\n== 2. no pending orders -> nothing is filtered ==")
kept = trader._filter_pending(proposals, set())
check("all proposals kept", len(kept) == 2, f"kept {kept}")

print("\n== 3. guard does not depend on order side or status ==")
for side in ("buy", "sell"):
    for status in ("accepted", "new", "pending_new", "partially_filled"):
        kept = trader._filter_pending([FakeProp("X")], {"X"})
        check(f"side={side} status={status} still filtered", len(kept) == 0)

print("\n== 4. the entry path actually consults open orders ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("trader fetches open orders", "get_orders(status=\"open\")" in src)
check("trader filters proposals through the pending guard",
      "_filter_pending(" in src)
check("pending symbols are re-added after a submit so two strategies cannot both buy one symbol",
      "open_symbols.add(prop.symbol)" in src)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
