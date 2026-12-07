#!/usr/bin/env python3
"""Repair live_trades.json against Kalshi API truth.

Two classes of corruption are fixed:
  1. Orders that never filled were assigned win/loss P&L (phantom gains/losses).
  2. Orders that DID fill were left without P&L (orphaned fills).

Ground truth:
  - fills API      -> did the order actually fill? (an order can report
                      fill_count 0.00 at placement and still fill minutes later)
  - settlements API -> the authoritative realized figure per market, including
                      the fee actually paid. Used to allocate P&L so duplicate
                      ledger rows for one market cannot double-count.

Usage: python3 reconcile_ledger.py [--dry-run]
"""
import json, os, re, shutil, sys, urllib.parse
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, '/home/colton/.openclaw/workspace/kalshi')
sys.path.insert(0, '/home/colton/.openclaw/workspace')
os.chdir('/home/colton/.openclaw/workspace/kalshi')

from executor import get_fills, get_settlements

LEDGER = "/home/colton/.openclaw/workspace/kalshi/live_trades.json"
DRY = "--dry-run" in sys.argv


def order_id_of(trade):
    resp = trade.get("response")
    if not resp:
        return None
    if not isinstance(resp, str):
        try:
            resp = json.dumps(resp)
        except Exception:
            return None
    try:
        return json.loads(resp).get("order_id")
    except Exception:
        m = re.search(r'"order_id"\s*:\s*"([^"]+)"', resp)
        return m.group(1) if m else None


def main():
    fills = get_fills(ttl=0)
    settlements = get_settlements(ttl=0)

    fills_by_order = defaultdict(list)
    fills_by_ticker = defaultdict(list)
    for f in fills:
        if f.get("order_id"):
            fills_by_order[f["order_id"]].append(f)
        fills_by_ticker[f["ticker"]].append(f)

    with open(LEDGER) as f:
        log = json.load(f)
    trades = log["trades"]

    stats = defaultdict(int)
    before = sum((t.get("pnl") or 0) for t in trades)

    # Pass 1: classify every row as filled / never-filled, and record the
    # fill-derived cost basis. Settlement P&L is allocated in pass 2 so that
    # multiple ledger rows for the same market cannot double-count.
    filled_rows = defaultdict(list)   # ticker -> [trade]
    for t in trades:
        oid = order_id_of(t)
        fl = fills_by_order.get(oid) if oid else None
        if fl is None:
            # No order_id parsed (truncated response) -> ticker-level evidence.
            fl = fills_by_ticker.get(t["ticker"]) or []
            if oid is None:
                stats["no_order_id"] += 1
        if not fl:
            if (t.get("pnl") or 0) != 0 or t.get("resolved"):
                stats["never_filled_zeroed"] += 1
            t["pnl"] = 0.0
            t["won"] = None
            t["result"] = "no_fill"
            t["filled"] = False
            t["resolved"] = True
            t.setdefault("resolved_at", datetime.now().isoformat())
            continue

        side = (fl[0].get("outcome_side") or "").lower()
        def leg_price(x):
            return float(x.get("no_price_dollars", 0) or 0) if side == "no" \
                   else float(x.get("yes_price_dollars", 0) or 0)
        count = sum(float(x.get("count_fp", 0) or 0) for x in fl)
        notional = sum(float(x.get("count_fp", 0) or 0) * leg_price(x) for x in fl)
        entry = notional / count if count else t.get("entry_price", 0)

        t["filled"] = True
        t["count"] = count
        t["entry_price"] = round(entry, 6)
        t["filled_notional"] = round(notional, 6)
        t["leg"] = side
        filled_rows[t["ticker"]].append(t)

    # Pass 2: allocate authoritative settlement P&L per market.
    for ticker, rows in filled_rows.items():
        st = settlements.get(ticker)
        if not st:
            # Market has not settled yet -> no realized P&L to assign.
            for t in rows:
                t["pnl"] = None
                t["won"] = None
                t["resolved"] = False
                stats["unsettled"] += 1
            continue

        result = st["result"]
        total_notional = sum((t.get("filled_notional") or 0) for t in rows)
        for t in rows:
            leg = t.get("leg")
            won = (leg == result)
            t["result"] = result
            t["won"] = won
            t["resolved"] = True
            t.setdefault("resolved_at", datetime.now().isoformat())

            # Settlement is authoritative on the realized figure (nets fees).
            if len(rows) == 1 or total_notional <= 0:
                pnl = st["pnl"]
            else:
                share = (t.get("filled_notional") or 0) / total_notional
                pnl = st["pnl"] * share
            if t.get("pnl") is None:
                stats["pnl_backfilled"] += 1
            elif abs((t.get("pnl") or 0) - pnl) > 0.005:
                stats["pnl_corrected"] += 1
            t["pnl"] = round(pnl, 6)

    after = sum((t.get("pnl") or 0) for t in trades)
    print(f"  never-filled zeroed:   {stats['never_filled_zeroed']}")
    print(f"  pnl backfilled:        {stats['pnl_backfilled']}")
    print(f"  pnl corrected:         {stats['pnl_corrected']}")
    print(f"  still unsettled:       {stats['unsettled']}")
    print(f"  no order_id (fallback):{stats['no_order_id']}")
    print(f"  ledger total: ${before:,.2f} -> ${after:,.2f}")

    if DRY:
        print("  (dry run - no write)")
        return
    shutil.copy(LEDGER, LEDGER + ".bak")
    with open(LEDGER, "w") as f:
        json.dump(log, f, indent=2)
    print(f"  wrote {LEDGER} (backup: {LEDGER}.bak)")


if __name__ == "__main__":
    main()
