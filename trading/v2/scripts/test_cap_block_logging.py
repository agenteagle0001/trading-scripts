#!/usr/bin/env python3
"""Regression test: the trader must say WHY it did not trade.

Why this exists
---------------
A strategy at its position cap returns [] from evaluate(). That is
indistinguishable from "the scanner found nothing", so the trader logged
"tick complete" and looked healthy while a qualifying setup went unbought.

2026-12-03: PYPL cleared all four criteria — the first such name since
the bridge fix on 11/23. At the 09:00 tick the strategy held 5 positions
(an NFLX exit had been submitted but not yet filled), so evaluate()
returned [] and PYPL was never proposed. Nothing in the log mentioned the
cap. The 09:30 tick proposed it and the risk layer denied it on budget —
so two different blocks applied, and only one of them was visible.

The block is a real constraint, not a bug: a portfolio at its cap cannot
buy another name. But a constraint you cannot see is indistinguishable
from a broken signal path, which is exactly the failure that cost eight
days of entries in November.

This test pins that the cap is stated out loud.

Run:  python3 trading/v2/scripts/test_cap_block_logging.py
Exit code 0 = pass, 1 = fail.
"""
import importlib.util
import os
import sys
from io import StringIO

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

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


class FakePos:
    def __init__(self, symbol, strategy):
        self.symbol = symbol
        self.strategy = strategy


class FakeRegistry:
    def __init__(self, positions):
        self.positions = positions

    def by_strategy(self, name):
        return [p for p in self.positions if p.strategy == name]


class CappedStrategy:
    """A strategy that declares a position cap, like rsi_stock."""

    name = "rsi_stock"
    max_positions = 5


class UncappedStrategy:
    """A strategy with no cap, like the options and intraday strategies."""

    name = "vix_spread_matrix"


def capture(strategy, registry):
    buf = StringIO()
    stdout = sys.stdout
    sys.stdout = buf
    try:
        trader._log_cap_block(strategy, registry)
    finally:
        sys.stdout = stdout
    return buf.getvalue()


print("== 1. a strategy at its cap says so ==")
full = FakeRegistry([FakePos(f"S{i}", "rsi_stock") for i in range(5)])
out = capture(CappedStrategy(), full)
check("the cap is stated", "position cap" in out, f"got {out!r}")
check("the counts are included", "(5/5)" in out, f"got {out!r}")
check("the strategy is named", "rsi_stock" in out, f"got {out!r}")

print("\n== 2. a strategy below its cap says nothing ==")
room = FakeRegistry([FakePos(f"S{i}", "rsi_stock") for i in range(3)])
out = capture(CappedStrategy(), room)
check("no cap message below the cap", out.strip() == "", f"got {out!r}")

print("\n== 3. a strategy with no cap never logs a cap message ==")
out = capture(UncappedStrategy(), full)
check("no cap message for an uncapped strategy", out.strip() == "", f"got {out!r}")

print("\n== 4. an empty portfolio is not 'at cap' ==")
out = capture(CappedStrategy(), FakeRegistry([]))
check("no cap message with no positions", out.strip() == "", f"got {out!r}")

print("\n== 5. the trader calls it on the no-proposal path ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("the entry loop logs the cap when there are no proposals",
      "_log_cap_block(strat, registry)" in src)
check("it is called on the empty-proposal path",
      "if not proposals:\n            _log_cap_block(strat, registry)" in src,
      "the log must fire exactly when the strategy produced nothing")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
