#!/usr/bin/env python3
"""V2 trader watchdog — alerts if trader hasn't run recently OR is crashing.

Runs every 15 min during market hours (Mon-Fri 8am-3pm CT).
- Log missing or >45 min stale during market hours → STALE alert
- Log >24h old off-hours → CRITICAL (cron not firing at all)
- Recent tracebacks/ValueError in log → CRASHING alert (catches the bug
  that dashboard misses: trader writing to log then crashing)

The dashboard's v2trader panel reads /tmp/v2_trader.alert to surface this.
"""
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

LOG = Path("/tmp/v2_trader.log")
ALERT = Path("/tmp/v2_trader.alert")

# Real Central time, DST-aware. The old hardcoded -5 offset is Eastern time:
# in winter it is an hour ahead of Chicago, so this watchdog was watching
# 07:00-12:59 CT while the trader ran until 14:30 CT — blind for the last
# 90 minutes of every session.
CENTRAL = ZoneInfo("America/Chicago")

# The trader runs on cron `*/30 8-13` plus `*/15 14-15`, so its ticks
# land 08:00 through 15:00 CT (the close). Mirror that window here (through
# 14:59 so a missed 14:45 tick is still caught) rather than using an
# exchange-session window:
# the trader ticks on holidays too, so its liveness is a cron question,
# not a market-hours question.
#
# Deliberately NO broker/calendar dependency: the watchdog must keep
# working when the broker is down, which is exactly when it is needed.
TRADER_WINDOW_START_HOUR = 8
TRADER_WINDOW_END_HOUR = 15
STALE_THRESHOLD_MIN = 45

# Patterns that indicate the trader is crashing
CRASH_PATTERNS = [
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(r"ValueError:"),
    re.compile(r"KeyError:"),
    re.compile(r"\bImportError\b"),
    re.compile(r"\bAttributeError\b"),
    re.compile(r"\bConnectionError\b"),
    re.compile(r"requests\.exceptions\.HTTPError"),
    re.compile(r"401 Client Error|403 Client Error|404 Client Error|500 Server Error"),
]


def _heartbeat(status: str, detail: str, now: datetime) -> None:
    """One timestamped line per run on stdout (cron appends it to
    /tmp/v2_watchdog.log).

    Before 2026-12-21 the watchdog printed nothing when healthy, so its log
    had been empty since Dec 11 and "watchdog ran and found nothing wrong"
    could not be told apart from "watchdog never ran". Timestamps are
    Central time (the machine's local zone), written as naive local time.
    """
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} CT] {status}: {detail}", flush=True)


def main():
    now = datetime.now(CENTRAL)
    is_market_hours = (
        now.weekday() < 5
        and TRADER_WINDOW_START_HOUR <= now.hour < TRADER_WINDOW_END_HOUR
    )

    if not is_market_hours:
        # Off-hours: if log is >24h old, something is wrong (cron not firing).
        if LOG.exists():
            last_modified = datetime.fromtimestamp(LOG.stat().st_mtime, tz=CENTRAL)
            age_h = (now - last_modified).total_seconds() / 3600
            if age_h > 24:
                _write_alert(
                    f"CRITICAL (off-hours) at {now.isoformat()}: trader log is {age_h:.0f}h old. "
                    f"Cron is likely not firing. Check `crontab -l`."
                )
                _heartbeat("CRITICAL", f"off-hours, trader log is {age_h:.0f}h old", now)
                return
        # Off-hours but log is recent — clear any CRONTAB_DRIFT alert only
        if ALERT.exists():
            content = ALERT.read_text()
            if "CRONTAB DRIFT" in content or "off-hours" in content:
                ALERT.unlink(missing_ok=True)
        _heartbeat("OK", "off-hours, trader log recent" if LOG.exists()
                   else "off-hours, trader log missing", now)
        return

    # Market hours: check for crashes first (more urgent than staleness)
    if LOG.exists():
        try:
            with LOG.open() as f:
                # Check the last 100 lines for crash signatures
                recent_lines = f.readlines()[-100:]
            recent_text = "".join(recent_lines)
            crashes = [p.pattern for p in CRASH_PATTERNS if p.search(recent_text)]
            if crashes:
                # Count how many distinct crash events
                crash_count = sum(recent_text.count(p) for p in
                                 [r.pattern for r in CRASH_PATTERNS])
                last_modified = datetime.fromtimestamp(LOG.stat().st_mtime, tz=CENTRAL)
                age_min = (now - last_modified).total_seconds() / 60
                _write_alert(
                    f"CRASHING at {now.isoformat()}: {crash_count} exception{'s' if crash_count != 1 else ''} "
                    f"in last 100 log lines. Last log write {age_min:.0f}m ago. "
                    f"Sample patterns: {', '.join(p[:40] for p in crashes[:3])}"
                )
                _heartbeat("CRASHING", f"{crash_count} exception(s) in last 100 trader log lines", now)
                return
        except Exception as e:
            pass

    # Market hours: check freshness
    if not LOG.exists():
        _write_alert(
            f"CRITICAL at {now.isoformat()}: {LOG} does not exist — trader has never run?"
        )
        _heartbeat("CRITICAL", f"{LOG} does not exist", now)
        return

    last_modified = datetime.fromtimestamp(LOG.stat().st_mtime, tz=CENTRAL)
    age_min = (now - last_modified).total_seconds() / 60

    if age_min > STALE_THRESHOLD_MIN:
        _write_alert(
            f"STALE at {now.isoformat()}: trader last ran {age_min:.0f}m ago "
            f"(threshold {STALE_THRESHOLD_MIN}m). Expected every 30m during market hours."
        )
        _heartbeat("STALE", f"trader log last written {age_min:.0f}m ago "
                   f"(threshold {STALE_THRESHOLD_MIN}m)", now)
    else:
        # Healthy — clear any non-CRON-DRIFT alert
        if ALERT.exists():
            content = ALERT.read_text()
            if "CRONTAB DRIFT" not in content:
                ALERT.unlink(missing_ok=True)
        _heartbeat("OK", f"trader log written {age_min:.0f}m ago, no crash signatures", now)


def _write_alert(msg: str) -> None:
    ALERT.write_text(msg + "\n")


if __name__ == "__main__":
    main()
