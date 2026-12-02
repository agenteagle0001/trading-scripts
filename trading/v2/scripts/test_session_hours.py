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
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

from core import session as S
from core.session import CENTRAL, EASTERN, eod_exit_time, in_session, session_window

# The session cache lives in /tmp so the runner and trader share it. Point it
# at a temp file for this run, otherwise a cache left by a previous test (or a
# live trading day) decides the answers and the test stops being hermetic.
_TMP = tempfile.mkdtemp(prefix="session_test_")
S.CACHE_FILE = Path(_TMP) / "session_cache.json"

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
check("EOD exit is 15 min before close", eod_exit_time(close_dt).strftime("%H:%M") == "14:45",
      f"got {eod_exit_time(close_dt)}")
check("the EOD window spans 3 cron ticks (14:45/14:50/14:55)",
      (eod_exit_time(close_dt).strftime("%H:%M"), close_dt.strftime("%H:%M")) == ("14:45", "15:00"),
      "a single-slot window leaves no retry if the exit order fails")

print("\n== 2. half day (day after Thanksgiving): early close ==")
b = FakeBroker({"open": "09:30", "close": "13:00"})
now = datetime(2026, 11, 27, 10, 0, tzinfo=CENTRAL)
open_dt, close_dt = session_window(b, now)
check("open is 08:30 CT", open_dt.strftime("%H:%M") == "08:30", f"got {open_dt}")
check("close is 12:00 CT (13:00 ET)", close_dt.strftime("%H:%M") == "12:00", f"got {close_dt}")
check("11:30 CT is still in session", in_session(datetime(2026, 11, 27, 11, 30, tzinfo=CENTRAL), open_dt, close_dt))
check("12:30 CT is NOT in session", not in_session(datetime(2026, 11, 27, 12, 30, tzinfo=CENTRAL), open_dt, close_dt))
check("EOD exit is 11:45 CT", eod_exit_time(close_dt).strftime("%H:%M") == "11:45",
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
# Use a date that no earlier section cached, otherwise the cache answers
# first and the broken broker is never called.
b = FakeBroker(None, raises=True)
try:
    win = session_window(b, datetime(2026, 11, 25, 10, 0, tzinfo=CENTRAL))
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

print("\n== 9. the session cache is used, and the calendar is not refetched ==")


class CountingBroker:
    """Counts calendar fetches so the cache can be proven to work."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def get_session(self, date_str):
        self.calls += 1
        return self.rows


cache_date = "2026-12-08"
cb = CountingBroker({"open": "09:30", "close": "16:00"})
when = datetime(2026, 12, 8, 10, 0, tzinfo=CENTRAL)
w1 = session_window(cb, when)
check("first call fetches the calendar", cb.calls == 1, f"calls={cb.calls}")
check("first call returns a usable window", w1 is not None and w1[0].strftime("%H:%M") == "08:30")
w2 = session_window(cb, when)
check("second call does NOT refetch", cb.calls == 1, f"calls={cb.calls}")
check("cached call returns the same window",
      w2 is not None and w2[0] == w1[0] and w2[1] == w1[1])
check("the cache file was written", S.CACHE_FILE.exists())

print("\n== 10. a cached holiday stays closed, and a cached close is authoritative ==")
hb = CountingBroker(None)
holiday = datetime(2026, 12, 9, 10, 0, tzinfo=CENTRAL)
check("a holiday returns None", session_window(hb, holiday) is None)
check("the holiday was fetched once", hb.calls == 1, f"calls={hb.calls}")
hb2 = CountingBroker(None)
check("a cached holiday returns None without refetching",
      session_window(hb2, holiday) is None)
check("no refetch for the cached holiday", hb2.calls == 0, f"calls={hb2.calls}")

print("\n== 11. an unreachable calendar with no cache fails closed ==")


class BrokenBroker:
    def get_session(self, date_str):
        raise RuntimeError("simulated transport error")


try:
    session_window(BrokenBroker(), datetime(2026, 12, 10, 10, 0, tzinfo=CENTRAL))
    check("an unreachable calendar raises (caller must fail closed)", False,
          "expected an exception")
except RuntimeError:
    check("an unreachable calendar raises (caller must fail closed)", True)

print("\n== 12. the EOD window leaves room to retry ==")
check("EOD_BUFFER_MINUTES is 15, not 5", S.EOD_BUFFER_MINUTES == 15,
      f"got {S.EOD_BUFFER_MINUTES}")
check("a 5-minute window left exactly one tick and no retry",
      5 < S.EOD_BUFFER_MINUTES, "the exit order needs more than one chance")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
