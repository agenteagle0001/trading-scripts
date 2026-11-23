#!/usr/bin/env python3
"""Crontab integrity check — alerts if active crontab drifts from known-good baseline.

Why: the active crontab has been reverted twice in a week (10/1, 10/7) by an
unknown process. This script runs nightly, hashes `crontab -l`, and compares
against a stored baseline. If they differ, writes to /tmp/v2_trader.alert so
the dashboard surfaces it.

Usage:
  - First run: capture baseline by running with --init
  - Subsequent: runs from cron, alerts on drift
"""
import hashlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASELINE = Path("/home/colton/.openclaw/workspace/trading/v2/.crontab_baseline.sha256")
ALERT = Path("/tmp/v2_trader.alert")
ACTIVE_CRONTAB = "/tmp/.current_crontab_for_check"


def get_active_crontab() -> str:
    """Return the current active crontab text, or empty string on error."""
    try:
        result = subprocess.run(
            ["crontab", "-l"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return ""
        return result.stdout
    except Exception:
        return ""


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main():
    now = datetime.now()
    active = get_active_crontab()
    if not active:
        return  # can't read crontab, don't false-alarm

    active_hash = compute_hash(active)

    # --init mode: capture baseline and exit
    if "--init" in sys.argv:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(f"{active_hash}  {now.isoformat()}\n")
        print(f"Baseline captured: {active_hash}")
        # Also save the full crontab for human reference
        ref = BASELINE.with_suffix(".txt")
        ref.write_text(active)
        print(f"Reference crontab saved: {ref}")
        return

    if not BASELINE.exists():
        # No baseline yet — initialize one and exit silently
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(f"{active_hash}  {now.isoformat()}\n")
        ref = BASELINE.with_suffix(".txt")
        ref.write_text(active)
        return

    baseline_line = BASELINE.read_text().strip().split()[0]
    if active_hash != baseline_line:
        # Drift detected — write alert
        ALERT.write_text(
            f"CRONTAB DRIFT at {now.isoformat()}: active crontab hash {active_hash[:12]} "
            f"does not match baseline {baseline_line[:12]}. "
            f"Run `crontab -l` to inspect, restore from /tmp/crontab.new.* if needed.\n"
        )
    else:
        # Match — clear any previous crontab drift alert (don't touch other alerts)
        if ALERT.exists():
            content = ALERT.read_text()
            if "CRONTAB DRIFT" in content:
                ALERT.unlink(missing_ok=True)


if __name__ == "__main__":
    main()