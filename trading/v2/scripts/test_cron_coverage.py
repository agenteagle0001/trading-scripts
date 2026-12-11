#!/usr/bin/env python3
"""Regression test: the trader must tick through the close.

Why this exists
---------------
The trader's cron stopped at 14:30 CT while the market closes at 15:00 CT.
On 2026-12-10 MU's trailing stop was \$717.23 (entry \$747.11 x 0.96) and
it crossed that level inside the 14:30 -> 15:00 window (\$725.39 ->
\$710.92) and stayed below through 17:25. No tick existed that could see
it, so the position rode the loss.

The fix gives the trader ticks at 14:00, 14:15, 14:30, 14:45 and 15:00.
Ticks after 15:00 no-op safely: trader._session_allows_trading returns
early outside the regular session.

The watchdog has to cover the same window, or the 15:00 tick runs
unmonitored. And the crontab integrity baseline has to match the live
crontab, or the nightly check alerts on an intentional change.

Run:  python3 trading/v2/scripts/test_cron_coverage.py
Exit code 0 = pass, 1 = fail.
"""
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
BASELINE = Path(V2_DIR) / ".crontab_baseline.sha256"

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


def cron_lines():
    out = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if l.strip() and not l.startswith("#")]


def fields(line):
    return line.split()[0:5]


def hour_set(spec):
    """The hours a cron hour field covers."""
    hours = set()
    for part in spec.split(","):
        if "-" in part:
            lo, hi = part.split("-")
            hours.update(range(int(lo), int(hi) + 1))
        elif part == "*":
            hours.update(range(0, 24))
        else:
            hours.add(int(part))
    return hours


def minute_step(spec):
    if spec.startswith("*/"):
        return int(spec[2:])
    return 0


lines = cron_lines()
trader_lines = [l for l in lines if "trader.py" in l and "spy_intraday" not in l]
watchdog_lines = [l for l in lines if "watchdog.py" in l]

print("== 1. the trader ticks through the close ==")
check("there is a trader cron", len(trader_lines) >= 1, f"got {trader_lines}")
covered = {}
for line in trader_lines:
    mins, hours = fields(line)[0], fields(line)[1]
    for h in hour_set(hours):
        covered.setdefault(h, set()).update(
            range(0, 60, minute_step(mins)) if minute_step(mins) else {0})
for h in (14, 15):
    check(f"hour {h} is covered", h in covered, f"covered hours: {sorted(covered)}")
check("the 14:00-15:00 window has 15-minute ticks",
      {0, 15, 30, 45}.issubset(covered.get(14, set()) | covered.get(15, set())),
      f"got {sorted(covered.get(14, set()) | covered.get(15, set()))}")

print("\n== 2. the morning ticks are unchanged ==")
morning = [l for l in trader_lines if "8-13" in fields(l)[1]]
check("a 30-minute line covers 08:00-13:30", len(morning) == 1, f"got {trader_lines}")

print("\n== 3. the watchdog covers the same window ==")
check("there is a watchdog cron", len(watchdog_lines) == 1, f"got {watchdog_lines}")
if watchdog_lines:
    hours = hour_set(fields(watchdog_lines[0])[1])
    check("the watchdog runs at 15:00 too", 15 in hours, f"got {sorted(hours)}")

print("\n== 4. the integrity baseline matches the live crontab ==")
if BASELINE.exists():
    baseline = BASELINE.read_text().strip().split()[0]
    active = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    active_hash = hashlib.sha256(active.encode("utf-8")).hexdigest()
    check("the baseline matches", baseline == active_hash,
          f"baseline {baseline[:12]} vs active {active_hash[:12]}")
else:
    check("the baseline exists", False, "no baseline file")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
