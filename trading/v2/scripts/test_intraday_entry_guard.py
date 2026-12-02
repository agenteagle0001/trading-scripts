#!/usr/bin/env python3
"""Regression test: a rejected entry order must not become a position.

Why this exists
---------------
Alpaca refuses fractional short sales (422 "fractional orders cannot be
sold short"), and `Broker.submit_order` returns that rejection as a plain
dict rather than raising. The intraday runner therefore wrote
side=short / qty=1.69 into its state file for an order the broker never
took.

The next tick's reconcile cleared it, so the damage was transient — but in
between, the runner believed it held a position it did not, and
`trades_today` counted a trade that never happened. On 2026-12-01 that
produced three phantom trades in a single afternoon, all at RSI ~78
(overbought 75), i.e. genuine short signals the strategy could not express.

This test drives the real `run_tick` with a fake broker and asserts the
state file contract: a rejected order leaves the position untouched.

Run:  python3 trading/v2/scripts/test_intraday_entry_guard.py
Exit code 0 = pass, 1 = fail.
"""
import importlib.util
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

import pandas as pd

_spec = importlib.util.spec_from_file_location(
    "v2_intraday", os.path.join(V2_DIR, "spy_intraday_runner.py"))
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

from strategies.spy_intraday_meanrev import IntradayState, SpyIntradayMeanRev

# The runner's state carries the trading date. run_tick() rolls the state to a
# fresh one whenever state.date != today, which zeroes current_equity and makes
# the entry path bail before the guard under test is reached. Pin the date to
# TODAY so this test exercises the entry path on any day it runs.
TODAY = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


class RejectingBroker:
    """A broker that refuses the order the way Alpaca refuses fractional shorts."""

    def __init__(self, error):
        self.error = error

    def submit_order(self, order):
        return dict(self.error)

    def get_positions(self):
        return []

    def get_account(self):
        return {"equity": 25000.0}


class AcceptingBroker:
    def __init__(self):
        self.submitted = []

    def submit_order(self, order):
        self.submitted.append(order)
        return {"id": "fake-order-id", "status": "accepted"}

    def get_positions(self):
        return []

    def get_account(self):
        return {"equity": 25000.0}


def run_entry(broker, state):
    """Drive run_tick's entry path with market data stubbed, return final state."""
    saved = {}

    def fake_load():
        return state

    def fake_save(st):
        saved["state"] = st

    # A rising series => RSI low => long signal.
    bars = pd.Series([100.0 + i * 0.5 for i in range(60)])
    monkey = {
        "load_state": fake_load,
        "save_state": fake_save,
        "fetch_5min_bars": lambda *a, **k: bars,
        "fetch_snapshot": lambda *a, **k: {"latestTrade": {"p": 130.0}},
        "reconcile_state_with_broker": lambda b, s: s,
        "session_window": lambda b, n: (n.replace(hour=8, minute=30),
                                        n.replace(hour=15, minute=0)),
        "is_market_hours": lambda *a, **k: True,
    }
    originals = {k: getattr(runner, k) for k in monkey}
    for k, v in monkey.items():
        setattr(runner, k, v)
    try:
        strategy = SpyIntradayMeanRev(universe=["SPY"], rsi_period=14, oversold=25,
                                      overbought=75, target_pct=0.003, stop_pct=0.005,
                                      position_pct=0.05, max_daily_loss_pct=0.01,
                                      eod_exit_hour=15, eod_exit_minute=55,
                                      no_entry_first_min=0)
        runner.run_tick(broker, strategy)
    finally:
        for k, v in originals.items():
            setattr(runner, k, v)
    return saved.get("state", state)


print("== 1. a rejected order leaves the position untouched ==")
state = IntradayState(date=TODAY, current_equity=25000.0, trades_today=2)
before = state.to_dict()
final = run_entry(RejectingBroker({
    "error": True, "status": 422, "code": 42210000,
    "message": "fractional orders cannot be sold short",
}), state)

check("no position was recorded for a rejected order", final.side is None,
      f"side={final.side}")
check("no quantity was recorded", final.qty == 0.0, f"qty={final.qty}")
check("no entry price was recorded", final.entry_price == 0.0, f"entry_price={final.entry_price}")
check("trades_today did NOT count a trade that never happened",
      final.trades_today == before["trades_today"],
      f"{before['trades_today']} -> {final.trades_today}")
check("the pre-existing trade count is preserved", final.trades_today == 2,
      f"got {final.trades_today}")

print("\n== 2. an accepted order DOES record the position ==")
state = IntradayState(date=TODAY, current_equity=25000.0, trades_today=0)
broker = AcceptingBroker()
final = run_entry(broker, state)
check("the order was actually submitted", len(broker.submitted) == 1,
      f"submitted {len(broker.submitted)}")
check("the position is recorded", final.side in ("long", "short"), f"side={final.side}")
check("quantity is recorded", final.qty > 0, f"qty={final.qty}")
check("trades_today counted the trade", final.trades_today == 1, f"got {final.trades_today}")

print("\n== 3. the guard is in the shipped source ==")
src = open(os.path.join(V2_DIR, "spy_intraday_runner.py")).read()
check("the entry path checks the order result", "entry FAILED" in src)
check("the check happens before the position is recorded",
      src.index("entry FAILED") < src.index("state.side = entry_side"),
      "the guard must precede the state mutation")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
