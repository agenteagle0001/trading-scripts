#!/usr/bin/env python3
"""Regression test: the intraday runner must not stack a second SPY order.

Why this exists
---------------
The intraday runner had no pending-order guard. A pending order is not a
position, so the state file cannot see it, and the runner's only record of
one was the order itself.

The failure chain:

  1. The runner submits an exit (target, stop, RSI-revert, or EOD).
  2. The order is ACCEPTED but not yet filled.
  3. The runner clears state.side — the position is "gone" locally.
  4. The next tick's reconcile sees the broker still holding SPY, finds
     state.side is None, and ADOPTS the position again.
  5. The exit condition still holds, so a SECOND exit order is submitted.
  6. If the first order fills, the position is sold twice and the account
     goes SHORT.

The EOD exit is the sharpest case: it sits in a narrow window right before
the close, where a market order is most likely to sit unfilled — and the
window is walked by several ticks. Widening the EOD buffer from 5 to 15
minutes (2026-12-03) made three chances to double-sell instead of one.

The trader has had this guard since 2026-11-26, when a DIS order sat
'accepted' unfilled and the next tick bought the symbol a second time. The
intraday runner never got one.

This test drives the real run_tick with a fake broker and asserts that a
working order blocks every new SPY order — exit, EOD exit, and entry.

Run:  python3 trading/v2/scripts/test_intraday_pending_order.py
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

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


CENTRAL = ZoneInfo("America/Chicago")
_TODAY = datetime.now(CENTRAL).date()
TODAY = _TODAY.isoformat()


class FakeBroker:
    """A broker with a configurable working (open) order for SPY."""

    def __init__(self, working=None, positions=None, equity=25000.0):
        self.working = working or []
        self.positions = positions or []
        self.equity = equity
        self.submitted = []

    def get_orders(self, status="open"):
        return self.working if status == "open" else []

    def get_positions(self):
        return self.positions

    def get_account(self):
        return {"equity": self.equity}

    def submit_order(self, order):
        self.submitted.append(order)
        return {"id": f"order-{len(self.submitted)}", "status": "accepted"}


# A fixed clock. The EOD exit only fires after close minus EOD_BUFFER_MINUTES,
# so a test that reads the wall clock exercises that path for only part of the
# day and passes vacuously the rest of the time. Every case below says which
# part of the session it is simulating.
#
# The clock is anchored to TODAY, not to a literal date. run_tick() rolls the
# state to a fresh one whenever state.date != now.date(), so a hardcoded
# clock stops matching state.date on the next day and the position under test
# is silently wiped before the exit path is reached. That is the same
# date-dependence bug this suite already had once.
MID_SESSION = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 11, 0, tzinfo=CENTRAL)   # 11:00 CT
EOD_WINDOW = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 14, 50, tzinfo=CENTRAL)   # 14:50 CT


def run_tick(broker, state, bars=None, now=None):
    """Drive run_tick with the network bits stubbed out."""
    saved = {}

    def fake_load():
        return state

    def fake_save(st):
        saved["state"] = st

    if bars is None:
        # Rising series => RSI low => long signal.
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
        runner.run_tick(broker, strategy, now=now if now is not None else MID_SESSION)
    finally:
        for k, v in originals.items():
            setattr(runner, k, v)
    return saved.get("state", state)


def strategy(**over):
    base = dict(rsi_period=14, oversold=25, overbought=75, target_pct=0.003,
                stop_pct=0.005, position_pct=0.05, max_daily_loss_pct=0.01,
                eod_exit_hour=15, eod_exit_minute=55, no_entry_first_min=0)
    base.update(over)
    return SpyIntradayMeanRev(universe=["SPY"], **base)


print("== 1. a working order blocks a NEW ENTRY ==")
broker = FakeBroker(working=[{"symbol": "SPY", "side": "buy", "id": "w1"}])
state = IntradayState(date=TODAY, current_equity=25000.0)
run_tick(broker, state)
check("no order was submitted while one was in flight", len(broker.submitted) == 0,
      f"submitted {len(broker.submitted)}")

print("\n== 2. a working order blocks a NEW EXIT ==")
# Falling series => RSI high => short signal; a long position is far enough
# below its entry to trip the stop, which forces the exit path.
broker = FakeBroker(working=[{"symbol": "SPY", "side": "sell", "id": "w1"}])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=200.0,
                      current_equity=25000.0)
run_tick(broker, state, bars=pd.Series([200.0 - i * 0.5 for i in range(60)]))
check("no exit order was submitted while one was in flight", len(broker.submitted) == 0,
      f"submitted {len(broker.submitted)}")

print("\n== 3. a working order blocks the EOD exit ==")
broker = FakeBroker(working=[{"symbol": "SPY", "side": "sell", "id": "w1"}])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=130.0,
                      current_equity=25000.0)
run_tick(broker, state, now=EOD_WINDOW)
check("no EOD exit order was submitted while one was in flight",
      len(broker.submitted) == 0, f"submitted {len(broker.submitted)}")

print("\n== 3b. the EOD exit DOES fire when nothing is in flight (proof the case above is not vacuous) ==")
broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=130.0,
                      current_equity=25000.0)
run_tick(broker, state, now=EOD_WINDOW,
         bars=pd.Series([200.0 - i * 0.5 for i in range(60)]))
check("an EOD exit order IS submitted at 14:50 CT with nothing in flight",
      len(broker.submitted) == 1, f"submitted {len(broker.submitted)}")

print("\n== 3c. and the EOD exit does NOT fire mid-session (the exit is not unconditional) ==")
broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=130.0,
                      current_equity=25000.0)
run_tick(broker, state, now=MID_SESSION,
         bars=pd.Series([200.0 - i * 0.5 for i in range(60)]))
check("no EOD exit order is submitted at 11:00 CT",
      len(broker.submitted) == 0, f"submitted {len(broker.submitted)}")

print("\n== 3d. the mid-session case above is not passing because the REGULAR exit fired either ==")
# The runner has a second exit path: target, stop, and rsi_reverted_50. A
# long position with RSI >= 50 exits on that path at 11:00, which submits an
# order and would make "no order submitted" pass for entirely the wrong
# reason. Use a position that no regular exit can trigger (flat P&L, RSI
# below 50) so the only exit that could fire is the EOD one.
broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=130.0,
                      current_equity=25000.0)
run_tick(broker, state, now=MID_SESSION,
         bars=pd.Series([200.0 - i * 0.5 for i in range(60)]))
check("the mid-session position triggers no regular exit either",
      len(broker.submitted) == 0,
      "a regular exit here would make case 3c pass for the wrong reason")

print("\n== 3e. a position the REGULAR exit DOES close, mid-session ==")
# Proof that 3d is not vacuous: same clock, but RSI >= 50 on a long position,
# which the rsi_reverted_50 rule closes. An order IS submitted.
broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=130.0,
                      current_equity=25000.0)
run_tick(broker, state, now=MID_SESSION,
         bars=pd.Series([100.0 + i * 0.5 for i in range(60)]))
check("the regular RSI-revert exit does fire mid-session",
      len(broker.submitted) == 1, f"submitted {len(broker.submitted)}")

print("\n== 4. with NO working order, orders still flow ==")
broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, current_equity=25000.0)
run_tick(broker, state)
check("an entry is submitted when nothing is in flight", len(broker.submitted) == 1,
      f"submitted {len(broker.submitted)}")

broker = FakeBroker(working=[])
state = IntradayState(date=TODAY, side="long", qty=10.0, entry_price=200.0,
                      current_equity=25000.0)
run_tick(broker, state, bars=pd.Series([200.0 - i * 0.5 for i in range(60)]))
check("an exit is submitted when nothing is in flight", len(broker.submitted) == 1,
      f"submitted {len(broker.submitted)}")

print("\n== 5. the guard ignores orders for OTHER symbols ==")
broker = FakeBroker(working=[{"symbol": "AAPL", "side": "buy", "id": "w1"}])
state = IntradayState(date=TODAY, current_equity=25000.0)
run_tick(broker, state)
check("a non-SPY working order does not block a SPY entry",
      len(broker.submitted) == 1, f"submitted {len(broker.submitted)}")

print("\n== 6. the guard is in the shipped source ==")
src = open(os.path.join(V2_DIR, "spy_intraday_runner.py")).read()
check("the runner queries working orders", "working_orders" in src)
check("the EOD exit checks it", "EOD exit: a working order for SPY" in src)
check("the regular exit checks it", "a working order for SPY is already in flight" in src)
check("the entry checks it", "not stacking another" in src)
check("the guard is BEFORE the order submission",
      src.index("working = working_orders(broker)") < src.index("broker.submit_order"))

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
