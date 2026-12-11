#!/usr/bin/env python3
"""Regression test: a symbol that just failed must not be re-bought.

Why this exists
---------------
2026-12-10: MU lost money twice in one morning.

  08:30  buy 6 @ $754.58   -> 10:00 stop-out      = -$102.72
  10:30  buy 6 @ $747.11   -> still open, -$297.66 marked

The 10:30 entry was 30 MINUTES after the stop-out, on the identical scanner
signal. The journal stores the entry score in tags.score, and every MU scan
from 14:30 to 20:30 CT carried the identical score of 106.1. So the re-entry
was not a fresh signal — it was the same signal that had just failed, and
the scanner's freshness guard (MAX_SCAN_AGE_HOURS = 2.0) could not see that:
the file was new, the signal was old.

Two rules, both enforced in trader._post_loss_guard:
  1. loss cooldown     - no re-entry to a symbol closed at a loss within N hours
  2. unchanged signal  - no re-entry whose score matches the losing entry's

Run:  python3 trading/v2/scripts/test_post_loss_guard.py
Exit code 0 = pass, 1 = fail.
"""
import importlib.util
import os
import sys
import tempfile
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

_spec = importlib.util.spec_from_file_location("v2_trader", os.path.join(V2_DIR, "trader.py"))
trader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trader)

from core.journal import Journal

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


NOW = datetime(2026, 12, 11, 10, 30, 0)


class FakeProp:
    def __init__(self, symbol, score=None):
        self.symbol = symbol
        self.tags = {"score": score} if score is not None else {}


class FakeStrategy:
    name = "rsi_stock"
    loss_cooldown_hours = 24.0
    signal_change_epsilon = 0.5
    signal_change_lookback_days = 30.0


class NoGuardStrategy:
    name = "spy_intraday_meanrev"


def make_journal(rows):
    path = os.path.join(tempfile.mkdtemp(), "journal.json")
    j = Journal(path)
    j.data["trades"] = rows
    return j


def loss_row(symbol, pnl, closed_at, score=None):
    return {
        "symbol": symbol,
        "qty": 6,
        "strategy": "rsi_stock",
        "tags": {"score": score} if score is not None else {},
        "status": "closed",
        "exit_pnl": pnl,
        "exit_price": 700.0,
        "timestamp_open": (closed_at - timedelta(hours=2)).isoformat(),
        "timestamp_close": closed_at.isoformat(),
    }


print("== 1. the MU case: same score, re-entry minutes after the stop-out ==")
j = make_journal([loss_row("MU", -102.72, NOW - timedelta(minutes=30), score=106.1)])
reason = trader._post_loss_guard(j, FakeProp("MU", 106.1), FakeStrategy(), now=NOW)
check("the re-entry is denied", reason is not None, f"got {reason!r}")
check("the reason names the cooldown", reason is not None and "cooldown" in reason, f"got {reason!r}")

print("\n== 2. a different signal still cannot be bought inside the cooldown ==")
reason = trader._post_loss_guard(j, FakeProp("MU", 140.0), FakeStrategy(), now=NOW)
check("the cooldown blocks even a changed score", reason is not None and "cooldown" in reason,
      f"got {reason!r}")

print("\n== 3. once the cooldown expires, an unchanged signal is still blocked ==")
reason = trader._post_loss_guard(j, FakeProp("MU", 106.1), FakeStrategy(),
                                 now=NOW + timedelta(days=3))
check("the unchanged signal is denied", reason is not None, f"got {reason!r}")
check("the reason names the unchanged signal",
      reason is not None and "signal unchanged" in reason, f"got {reason!r}")

print("\n== 4. after the cooldown, a materially different signal is allowed ==")
reason = trader._post_loss_guard(j, FakeProp("MU", 140.0), FakeStrategy(),
                                 now=NOW + timedelta(days=3))
check("a changed signal is allowed", reason is None, f"got {reason!r}")

print("\n== 5. a symbol that never lost is allowed ==")
reason = trader._post_loss_guard(j, FakeProp("NVDA", 106.1), FakeStrategy(), now=NOW)
check("no loss means no block", reason is None, f"got {reason!r}")

print("\n== 6. a WIN is not a loss ==")
j2 = make_journal([{
    "symbol": "AAPL", "qty": 10, "strategy": "rsi_stock", "tags": {"score": 100.0},
    "status": "closed", "exit_pnl": 250.0, "exit_price": 200.0,
    "timestamp_open": NOW.isoformat(), "timestamp_close": NOW.isoformat(),
}])
reason = trader._post_loss_guard(j2, FakeProp("AAPL", 100.0), FakeStrategy(), now=NOW)
check("a winning close does not block", reason is None, f"got {reason!r}")

print("\n== 7. a strategy with no cooldown configured is not affected ==")
reason = trader._post_loss_guard(j, FakeProp("MU", 106.1), NoGuardStrategy(), now=NOW)
check("the guard is opt-in", reason is None, f"got {reason!r}")

print("\n== 8. the trader calls the guard before submitting an entry ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("the guard is in the entry loop", "_post_loss_guard(journal, prop, strat)" in src)
check("the guard denies and continues",
      "if blocked:\n                print(" in src and "continue" in src)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
