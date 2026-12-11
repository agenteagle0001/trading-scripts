#!/usr/bin/env python3
"""Regression test: the journal must record the BROKER's fill, not a guess.

Why this exists
---------------
A journal row mixed two price sources:

  entry: notional  = qty x the SCANNER's price
  exit:  exit_pnl = (mark price at tick time - avg_entry_price) x qty

Neither is what the broker did, so the rows could not be reconciled against
the account. MU leg 1 on 12/10 was booked at a \$739.08 scan price when the
broker filled it at \$754.58, and its exit was booked from a \$738.32 mark
when the fill was \$737.46.

Rows now carry the broker's fill: entry_price, entry_qty, entry_notional,
fill_source="broker", and the same on the exit side.

Run:  python3 trading/v2/scripts/test_journal_fill.py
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


print("== 1. the fill price is read from the order body ==")
filled = {"filled_avg_price": "754.5817", "filled_qty": "6"}
check("a filled order yields its price", trader._filled_price(filled) == 754.5817,
      f"got {trader._filled_price(filled)}")
check("a filled order yields its qty", trader._filled_qty(filled) == 6.0,
      f"got {trader._filled_qty(filled)}")

print("\n== 2. an unfilled order yields nothing ==")
for body in ({}, None, {"filled_avg_price": "", "filled_qty": "0"},
              {"filled_avg_price": "0"}, {"status": "accepted"}):
    check(f"no price from {body!r}", trader._filled_price(body) is None,
          f"got {trader._filled_price(body)}")
    check(f"no qty from {body!r}", trader._filled_qty(body) is None,
          f"got {trader._filled_qty(body)}")

print("\n== 3. the journal writes the broker's fill onto the row ==")
j = Journal(os.path.join(tempfile.mkdtemp(), "journal.json"))
j.record_open({"symbol": "MU", "qty": 6, "strategy": "rsi_stock",
               "tags": {"score": 106.1}, "notional": 4434.48,
               "order_id": "ord-1", "fill_source": "proposal"})
row = j.data["trades"][-1]
check("the row starts at the proposal's price",
      row.get("entry_price") is None, f"got {row.get('entry_price')}")
j.update_entry_fill("MU", "ord-1", 754.5817, 6.0)
check("the row now carries the broker's fill price", row.get("entry_price") == 754.5817,
      f"got {row.get('entry_price')}")
check("the row carries the filled qty", row.get("entry_qty") == 6.0, f"got {row.get('entry_qty')}")
check("the notional is the broker's notional", row.get("notional") == 4527.49,
      f"got {row.get('notional')}")
check("the source says broker", row.get("fill_source") == "broker", f"got {row.get('fill_source')}")

print("\n== 4. the exit side records its fill source ==")
j.record_close("MU", 737.46, -102.73, reason="EXIT", fill_source="broker",
                order_id="ord-2")
row = j.data["trades"][-1]
check("the exit price is recorded", row.get("exit_price") == 737.46)
check("the exit source says broker", row.get("exit_fill_source") == "broker")
check("the exit order id is recorded", row.get("exit_order_id") == "ord-2")
check("the P&L is negative", row.get("exit_pnl") < 0)

print("\n== 5. the realized-today query only counts today ==")
j2 = Journal(os.path.join(tempfile.mkdtemp(), "journal.json"))
now = datetime(2026, 12, 11, 15, 0, 0)
j2.data["trades"] = [
    {"symbol": "A", "strategy": "rsi_stock", "status": "closed", "exit_pnl": -100.0,
     "timestamp_close": now.isoformat()},
    {"symbol": "B", "strategy": "rsi_stock", "status": "closed", "exit_pnl": -50.0,
     "timestamp_close": (now - timedelta(days=1)).isoformat()},
    {"symbol": "C", "strategy": "rsi_stock", "status": "open", "exit_pnl": None,
     "timestamp_open": now.isoformat()},
]
check("only today's close counts", j2.realized_today("rsi_stock", now=now) == -100.0,
      f"got {j2.realized_today('rsi_stock', now=now)}")

print("\n== 6. the trader records fills on both sides ==")
src = open(os.path.join(V2_DIR, "trader.py")).read()
check("the entry path reads the fill", 'row["entry_price"] = fill_price' in src)
check("the entry path tags the source", 'row["fill_source"] = "broker"' in src)
check("the exit path uses the fill price", "exit_price = fill_price" in src)
check("the exit path tags the source", 'fill_source = "broker"' in src)

print("\n== 7. the reconciliation script exists and is report-only by default ==")
path = os.path.join(V2_DIR, "scripts", "reconcile_journal.py")
check("the script is there", os.path.exists(path))
src = open(path).read()
check("--fix is opt-in", 'fix = "--fix" in args' in src)
check("it does not save without --fix", "if fix and changed:" in src)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
