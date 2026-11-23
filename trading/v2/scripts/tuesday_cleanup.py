#!/usr/bin/env python3
"""Tuesday 2026-09-29 open cleanup. One-shot.

Closes all remaining naked longs, unprotected shorts, and SYM spread legs
that couldn't close last night due to Alpaca paper option market-hours restrictions.
Guard file at /tmp/tuesday_cleanup.done prevents re-runs.
"""
import os
import sys
from pathlib import Path

import requests

sys.path.insert(0, "/home/colton/.openclaw/workspace/trading")
from secret_config import get_alpaca_headers  # noqa: E402

BASE = "https://paper-api.alpaca.markets/v2"
HDR = get_alpaca_headers()
GUARD = Path("/tmp/tuesday_cleanup.done")
LOG = Path("/tmp/tuesday_cleanup.log")


def log(msg: str) -> None:
    ts = os.popen("date -Iseconds").read().strip()
    line = f"[{ts}] {msg}"
    print(line)
    with LOG.open("a") as f:
        f.write(line + "\n")


def main():
    if GUARD.exists():
        log(f"Already done. Guard exists: {GUARD}")
        return

    log("=== Tuesday cleanup starting ===")

    # 9/28 774C unprotected short: moot (contract expired today, ~$0.01).
    # 9/28 779C longs: already expired, do not appear in active positions.
    CLOSES = [
        # Naked longs we couldn't close last night (sell to close)
        ("SPY260930C00771000", 1, "sell", "9/30 711C naked long"),
        ("SPY261001C00772000", 1, "sell", "10/01 722C naked long"),
        ("SPY261001C00775000", 1, "sell", "10/01 755C naked long"),
        # Unprotected shorts (buy to close)
        ("SPY260929C00769000", 1, "buy",  "9/29 769C unprotected short"),
        ("SPY260930C00764000", 1, "buy",  "9/30 764C unprotected short (was ITM)"),
        ("SPY261001C00767000", 1, "buy",  "10/01 767C unprotected short (was ATM)"),
        # SYM spread (alpaca_paper_trader's last open position)
        ("SYM261002P00033000", 1, "sell", "SYM 33P long"),
        ("SYM261002P00038000", 1, "buy",  "SYM 38P short"),
    ]

    results = []
    for sym, qty, side, label in CLOSES:
        payload = {"symbol": sym, "qty": qty, "side": side, "type": "market", "time_in_force": "day"}
        try:
            r = requests.post(f"{BASE}/orders", headers=HDR, json=payload, timeout=15)
            d = r.json() if r.content else {}
            ok = r.status_code in (200, 201) and "id" in d
            results.append((label, "OK" if ok else "FAIL", d.get("id") or d.get("code"), d.get("message", "")))
        except Exception as e:
            results.append((label, "ERR", "?", str(e)))

    for label, status, info, msg in results:
        log(f"  {status:4} {label}: {info} {msg}".rstrip())

    try:
        positions = requests.get(f"{BASE}/positions", headers=HDR, timeout=15).json()
        log(f"\n[verify] {len(positions)} positions still open:")
        for p in positions:
            log(f"  {p['symbol']:25} qty={p['qty']:>4} mv=${p.get('market_value', '?')} uPL=${p.get('unrealized_pl', '?')}")
    except Exception as e:
        log(f"[verify] Could not fetch positions: {e}")

    GUARD.write_text(f"completed {os.popen('date -Iseconds').read().strip()}\n")
    log(f"=== Done. Guard: {GUARD} ===\n")


if __name__ == "__main__":
    main()