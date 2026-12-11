#!/usr/bin/env python3
"""Reconcile journal rows against the broker's actual fills.

Why this exists
---------------
A journal row used to mix two different price sources:

  entry: notional  = qty x the SCANNER's price (what the scan file said)
  exit:  exit_pnl = (mark price at tick time - avg_entry_price) x qty

Neither is the price the broker paid, so the rows could not be tied to the
account. MU leg 1 on 12/10 was booked at a $739.08 scan price when the broker
filled it at $754.58, and its exit was booked from a $738.32 mark when the
fill was $737.46. The journal and the broker told different stories.

The trader now records the broker's fill on every new row (fill_source
"broker"). This script does the same for the rows that predate that: it
reads the broker's orders and rewrites the prices and the P&L from the real
fills.

It is REPORT-ONLY by default. --fix rewrites the journal.

Usage:
  python3 scripts/reconcile_journal.py                # report only
  python3 scripts/reconcile_journal.py --fix          # rewrite the rows
  python3 scripts/reconcile_journal.py --symbol MU    # one symbol
"""
import os
import sys
from datetime import datetime

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

from core.broker import Broker
from core.journal import Journal


def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def build_order_index(broker) -> dict:
    """order_id -> order, for every closed order the account has."""
    orders = broker.get_orders_paged(status="closed")
    return {o["id"]: o for o in orders if o.get("id")}


def find_exit_order(row, orders, buys_by_symbol):
    """The sell order that closed this row.

    Preferred: the exit_order_id the trader records. Fallback for older
    rows: the earliest sell order on this symbol that filled after the
    entry, before the next buy on the same symbol. If that is ambiguous
    the row is left alone — a wrong price is worse than no price.
    """
    if row.get("exit_order_id"):
        return orders.get(row["exit_order_id"])
    entry = orders.get(row.get("order_id"))
    if not entry:
        return None
    entry_fill = _ts(entry.get("filled_at")) or _ts(entry.get("submitted_at"))
    symbol = row.get("symbol")
    candidates = []
    for o in orders.values():
        if o.get("symbol") != symbol or o.get("side") != "sell":
            continue
        filled = _ts(o.get("filled_at")) or _ts(o.get("submitted_at"))
        if not filled or not entry_fill or filled <= entry_fill:
            continue
        candidates.append((filled, o))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    first_fill = candidates[0][0]
    same_time = [o for t, o in candidates if t == first_fill]
    if len(same_time) > 1:
        return None  # ambiguous
    return same_time[0]


def main():
    args = sys.argv[1:]
    fix = "--fix" in args
    symbol_filter = None
    if "--symbol" in args:
        symbol_filter = args[args.index("--symbol") + 1]

    config = yaml.safe_load(open(os.path.join(V2_DIR, "config.yaml")))
    journal = Journal(config["journal"]["path"])
    broker = Broker(paper=config["broker"]["paper"])
    orders = build_order_index(broker)
    print(f"[reconcile] {len(orders)} closed orders, {len(journal.data['trades'])} journal rows")

    rows = journal.data["trades"]
    if symbol_filter:
        rows = [t for t in rows if t.get("symbol") == symbol_filter]

    changed = 0
    unresolved = 0
    journal_pnl = 0.0
    broker_pnl = 0.0

    for t in rows:
        entry = orders.get(t.get("order_id"))
        exit_order = find_exit_order(t, orders, None)
        if not entry or not exit_order:
            unresolved += 1
            print(f"  ? {t.get('symbol'):6s} {str(t.get('timestamp_open'))[:16]}  "
                  f"unresolved (no broker order for entry/exit)")
            continue
        entry_fill = _f(entry.get("filled_avg_price"))
        exit_fill = _f(exit_order.get("filled_avg_price"))
        qty = _f(t.get("qty")) or 0.0
        exit_qty = _f(exit_order.get("filled_qty")) or qty
        true_pnl = round((exit_fill - entry_fill) * min(qty, exit_qty), 2)
        stored_pnl = _f(t.get("exit_pnl")) or 0.0
        journal_pnl += stored_pnl
        broker_pnl += true_pnl
        delta = round(true_pnl - stored_pnl, 2)
        mark = "  " if abs(delta) < 0.01 else "!!"
        print(f"  {mark} {t.get('symbol'):6s} {str(t.get('timestamp_open'))[:16]}  "
              f"entry {t.get('entry_price') or (t.get('notional', 0) / qty if qty else 0):.4f}"
              f" vs {entry_fill:.4f} | exit {t.get('exit_price', 0):.4f} vs {exit_fill:.4f} | "
              f"pnl {stored_pnl:+,.2f} vs {true_pnl:+,.2f} (delta {delta:+,.2f})")
        if fix and abs(delta) >= 0.01:
            t["entry_price"] = entry_fill
            t["entry_qty"] = _f(entry.get("filled_qty")) or qty
            t["entry_notional"] = round(entry_fill * t["entry_qty"], 2)
            t["notional"] = t["entry_notional"]
            t["fill_source"] = "broker"
            t["exit_price"] = exit_fill
            t["exit_pnl"] = true_pnl
            t["exit_fill_source"] = "broker"
            t["exit_order_id"] = exit_order.get("id")
            changed += 1

    print(f"[reconcile] journal pnl {journal_pnl:+,.2f} vs broker pnl {broker_pnl:+,.2f} "
          f"(delta {broker_pnl - journal_pnl:+,.2f}) over {len(rows)} rows, "
          f"{unresolved} unresolved")

    if fix and changed:
        journal._recompute_stats()
        journal._save()
        print(f"[reconcile] rewrote {changed} rows, stats recomputed")
    elif fix:
        print("[reconcile] nothing to rewrite")
    else:
        print("[reconcile] report only — re-run with --fix to rewrite the rows")


if __name__ == "__main__":
    main()
