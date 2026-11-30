#!/usr/bin/env python3
"""Regression test: market session hours come from the broker's calendar.

Why this exists
---------------
The v2 trading stack hardcoded its clock:

  * `timezone(timedelta(hours=-5))` — a fixed -5 offset. Chicago is -6 in
    winter, so after DST ends every gate shifted an hour early: the runner
    evaluated before the open, and its EOD exit fired 3 hours after a
    half-day close.
  * fixed 08:30 / 15:55 gates — the close was always assumed to be 4:00 PM
    ET. Friday after Thanksgiving closes at 1:00 PM ET, and Thanksgiving
    has no session at all.

Both bugs let the bot submit orders into a closed market. 2026-11-26:
Thanksgiving, and the trader put a DIS buy in on a market that never
opened; it sat unfilled until the next morning and filled at a different
price than the signal implied.

This test pins the calendar-driven behaviour, including the fail-closed
rule: when the calendar cannot be reached, do NOT trade.

Run:  python3 trading/v2/scripts/test_session_hours.py
Exit code 0 = pass, 1 = fail.
"""
import os
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

from core import session as S
from core.session import CENTRAL, EASTERN, eod_exit_time, in_session, session_window

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


class FakeBroker:
    """Minimal stand-in for Broker.get_session."""

    def __init__(self, rows, raises=False):
        self.rows = rows
        self.raises = raises

    def get_session(self, date_str):
        if self.raises:
            raise RuntimeError("simulated transport error")
        return self.rows


print("== 1. a normal full session ==")
# 2026-11-27 was a half day; use a normal day for this case.
b = FakeBroker({"open": "09:30", "close": "16:00"})
now = datetime(2026, 11, 24, 10, 0, tzinfo=CENTRAL)
win = session_window(b, now)
check("session_window returns a window", win is not None)
open_dt, close_dt = win
check("open is 08:30 CT (09:30 ET)", open_dt.strftime("%H:%M") == "08:30", f"got {open_dt}")
check("close is 15:00 CT (16:00 ET)", close_dt.strftime("%H:%M") == "15:00", f"got {close_dt}")
check("09:30 CT is in session", in_session(datetime(2026, 11, 24, 9, 30, tzinfo=CENTRAL), open_dt, close_dt))
check("08:00 CT is NOT in session", not in_session(datetime(2026, 11, 24, 8, 0, tzinfo=CENTRAL), open_dt, close_dt))
check("EOD exit is 5 min before close", eod_exit_time(close_dt).strftime("%H:%M") == "14:55",
      f"got {eod_exit_time(close_dt)}")

print("\n== 2. half day (day after Thanksgiving): early close ==")
b = FakeBroker({"open": "09:30", "close": "13:00"})
now = datetime(2026, 11, 27, 10, 0, tzinfo=CENTRAL)
open_dt, close_dt = session_window(b, now)
check("open is 08:30 CT", open_dt.strftime("%H:%M") == "08:30", f"got {open_dt}")
check("close is 12:00 CT (13:00 ET)", close_dt.strftime("%H:%M") == "12:00", f"got {close_dt}")
check("11:30 CT is still in session", in_session(datetime(2026, 11, 27, 11, 30, tzinfo=CENTRAL), open_dt, close_dt))
check("12:30 CT is NOT in session", not in_session(datetime(2026, 11, 27, 12, 30, tzinfo=CENTRAL), open_dt, close_dt))
check("EOD exit is 11:55 CT", eod_exit_time(close_dt).strftime("%H:%M") == "11:55",
      f"got {eod_exit_time(close_dt)}")

print("\n== 3. holiday: no calendar row -> None -> do not trade ==")
b = FakeBroker(None)
now = datetime(2026, 11, 26, 10, 0, tzinfo=CENTRAL)
check("session_window returns None on a holiday", session_window(b, now) is None)

print("\n== 4. DST: the clock is Central and follows DST ==")
check("CENTRAL is America/Chicago", str(CENTRAL) == "America/Chicago", str(CENTRAL))
check("EASTERN is America/New_York", str(EASTERN) == "America/New_York", str(EASTERN))
# In November (CST, -6) a fixed -5 offset reads one hour ahead of Chicago.
winter = datetime(2026, 11, 24, 12, 0, tzinfo=ZoneInfo("America/Chicago"))
check("a fixed -5 offset would misread winter noon as 13:00",
      winter.astimezone(ZoneInfo("Etc/GMT+5")).hour == 13)
check("ZoneInfo Central reads winter noon as 12:00", winter.hour == 12)
# In July (CDT, -5) the two agree, which is why the bug hid all summer.
summer = datetime(2026, 7, 15, 12, 0, tzinfo=ZoneInfo("America/Chicago"))
check("summer noon is 12:00 in both frames (bug was invisible in summer)", summer.hour == 12)

print("\n== 5. fail closed when the calendar cannot be reached ==")
b = FakeBroker(None, raises=True)
try:
    win = session_window(b, datetime(2026, 11, 24, 10, 0, tzinfo=CENTRAL))
    check("transport error surfaces to the caller", False, "expected an exception")
except RuntimeError:
    check("transport error surfaces to the caller", True)

print("\n== 6. the runner consumes the calendar ==")
runner = open(os.path.join(V2_DIR, "spy_intraday_runner.py")).read()
check("runner imports core.session", "from core.session import" in runner)
check("runner no longer hardcodes a -5 offset", "timedelta(hours=-5)" not in runner)
check("runner uses the calendar for session hours", "session_window(broker" in runner)
check("runner flattens before the calendar close", "eod_exit_time(close_dt)" in runner)

print("\n== 7. the watchdog uses real Central time and covers the trader's ticks ==")
# The watchdog deliberately does NOT use the broker/calendar. Its job is to
# report that the trader stopped running, which is most needed exactly when
# the broker is unreachable — a watchdog that needs the broker to decide
# whether to check the broker is useless. It mirrors the trader's own cron
# window instead (crontab: `*/30 8-14 * * 1-5` -> ticks 08:00-14:30 CT).
watchdog = open(os.path.join(V2_DIR, "scripts", "watchdog.py")).read()
check("watchdog no longer hardcodes a -5 offset", "timedelta(hours=-5)" not in watchdog)
check("watchdog uses ZoneInfo Central", "ZoneInfo(\"America/Chicago\")" in watchdog)
check("watchdog does not depend on the broker/calendar", "session_window(" not in watchdog
      and "import core" not in watchdog)
check("watchdog window covers the trader's 08:00-14:30 CT ticks",
      "TRADER_WINDOW_START_HOUR = 8" in watchdog and "TRADER_WINDOW_END_HOUR = 15" in watchdog,
      "watchdog must span 08:00-14:59 CT to catch a missed 14:30 tick")

print("\n== 8. the trader refuses to trade a closed market ==")
trader_src = open(os.path.join(V2_DIR, "trader.py")).read()
check("trader imports core.session", "from core.session import" in trader_src)
check("trader no longer hardcodes a -5 offset", "timedelta(hours=-5)" not in trader_src)
check("trader gates trading on the session", "_session_allows_trading(" in trader_src)
check("trader skips the tick when the session is closed/holiday",
      "outside regular session" in trader_src)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
