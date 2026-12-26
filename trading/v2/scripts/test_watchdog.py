#!/usr/bin/env python3
"""Regression test: v2 watchdog crash detection.

Two bugs made the watchdog report `CRASHING: 0 exception(s)` for 24+ hours
after a single transient Alpaca 500 on 2026-12-24:

  * the crash COUNT used str.count() on regex sources (with escapes like
    ``\\(`` and ``\\.``), so it never matched and always returned 0;
  * crash detection scanned the last 100 log lines regardless of whether
    later runs succeeded, and skipped ticks only write 3 lines, so one old
    traceback stayed in the window for a day.

This test pins: regex counting, scoping to the most recent trader run
(run-start marker `[trader] universe:`), the no-marker fallback for
startup crashes, and alert-file clearing.

Run:  python3 trading/v2/scripts/test_watchdog.py
Exit code 0 = pass, 1 = fail.
"""
import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))

spec = importlib.util.spec_from_file_location("v2_watchdog", os.path.join(HERE, "watchdog.py"))
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


TMP = Path(tempfile.mkdtemp(prefix="watchdog_test_"))
REAL_LOG, REAL_ALERT = Path("/tmp/v2_trader.log"), Path("/tmp/v2_trader.alert")
real_before = {p: (p.exists(), p.stat().st_mtime if p.exists() else None) for p in (REAL_LOG, REAL_ALERT)}

# Thursday 2026-12-24 10:00 CT: a weekday inside the 08:00-14:59 window.
MARKET_NOW = datetime(2026, 12, 24, 10, 0, tzinfo=wd.CENTRAL)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return MARKET_NOW if tz is None else MARKET_NOW.astimezone(tz)


def run_watchdog(log_text, alert_text=None):
    """Run main() against temp log/alert files. Returns (stdout, alert_text_or_None)."""
    log = TMP / "v2_trader.log"
    alert = TMP / "v2_trader.alert"
    log.write_text(log_text)
    if alert_text is None:
        alert.unlink(missing_ok=True)
    else:
        alert.write_text(alert_text)
    saved = (wd.LOG, wd.ALERT, wd.datetime)
    wd.LOG, wd.ALERT, wd.datetime = log, alert, FrozenDatetime
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            wd.main()
    finally:
        wd.LOG, wd.ALERT, wd.datetime = saved
    return buf.getvalue(), (alert.read_text() if alert.exists() else None)


def tick(ts, kind="tick"):
    head = (f"[trader] universe: 48 symbols (core=30, defensive=12, etfs=6)\n"
            f"[trader] option liquidity filter: OI>=100, spread<=5%, vol>=10\n")
    if kind == "skip":
        return head + f"[trader] {ts} outside regular session (08:00 CT) — skipping tick\n"
    return (head + f"[trader] {ts} tick start\n"
            "[trader] account equity=$23,928 cash=$23,928 buying_power=$95,713\n"
            "[trader] risk base: equity $23,928 (buying power is NOT used for caps)\n"
            "[trader] caps: max exposure $14,357 | strategy budget $5,982 | sector cap $7,178\n"
            "[trader] 0 positions open, $0 exposure\n"
            "[trader] 2 strategies loaded: ['rsi_stock', 'spy_intraday_meanrev']\n"
            "[trader] tick complete\n\n")


# The real Dec 24 traceback, which landed after the previous run's output
# (it crashed in registry.sync_from_broker(), before printing anything).
TRACEBACK = """Traceback (most recent call last):
  File "/home/colton/.openclaw/workspace/trading/v2/trader.py", line 734, in <module>
    main()
  File "/home/colton/.openclaw/workspace/trading/v2/trader.py", line 625, in main
    registry.sync_from_broker(broker)
  File "/home/colton/.openclaw/workspace/trading/v2/core/positions.py", line 48, in sync_from_broker
    raw = broker.get_positions()
          ^^^^^^^^^^^^^^^^^^^^^^
  File "/home/colton/.openclaw/workspace/trading/v2/core/broker.py", line 79, in get_positions
    r.raise_for_status()
  File "/home/colton/.local/lib/python3.12/site-packages/requests/models.py", line 1167, in raise_for_status
    raise HTTPError(http_error_msg, response=self)
requests.exceptions.HTTPError: 500 Server Error: Internal Server Error for url: https://paper-api.alpaca.markets/v2/positions
"""
OLD_CRASH_ALERT = "CRASHING at 2026-12-24T08:45:00-06:00: 0 exceptions in last 100 log lines.\n"

try:
    print("== 1. regex counting (bug 1) ==")
    for label, text in [
        ("Traceback (most recent call last):", "Traceback (most recent call last):\n"),
        ("requests.exceptions.HTTPError", "requests.exceptions.HTTPError: boom\n"),
        ("500 Server Error", "HTTPError: 500 Server Error: Internal Server Error\n"),
    ]:
        matched, count = wd._detect_crashes([text])
        check(f"{label!r} is detected", bool(matched), f"matched={matched}")
        check(f"{label!r} count >= 1", count >= 1, f"count={count}")
    matched, count = wd._detect_crashes(TRACEBACK.splitlines(keepends=True))
    check("full Alpaca 500 traceback detected", len(matched) == 3, f"matched={matched}")
    check("full Alpaca 500 traceback count == 3 (one per signature line)", count == 3, f"count={count}")
    matched, count = wd._detect_crashes(tick("2026-12-24T09:00:04").splitlines(keepends=True))
    check("clean tick -> no crash, count 0", matched == [] and count == 0, f"{matched} {count}")

    print("\n== 2. latest-run scoping (bug 2) ==")
    lines = (tick("2026-12-24T08:30:05") + TRACEBACK + tick("2026-12-24T09:00:04")).splitlines(keepends=True)
    latest = "".join(wd._latest_run_lines(lines))
    check("latest run starts at last '[trader] universe:'", latest.startswith("[trader] universe:"))
    check("latest run excludes the earlier traceback", "Traceback" not in latest)
    check("earlier crash + later clean tick -> no crash", wd._detect_crashes(lines) == ([], 0),
          str(wd._detect_crashes(lines)))

    out, alert = run_watchdog(tick("2026-12-24T08:30:05") + TRACEBACK + tick("2026-12-24T09:00:04"),
                              alert_text=OLD_CRASH_ALERT)
    check("earlier crash + later clean tick -> heartbeat OK", " OK: " in out and "CRASHING" not in out, out)
    check("earlier crash + later clean tick -> stale CRASHING alert cleared", alert is None, repr(alert))

    skips = "".join(tick(f"2026-12-25T{h:02d}:{m:02d}:02", "skip") for h in range(8, 16) for m in (0, 30))
    out, alert = run_watchdog(tick("2026-12-24T08:30:05") + TRACEBACK + skips, alert_text=OLD_CRASH_ALERT)
    check("earlier crash + later skipped ticks -> heartbeat OK", " OK: " in out and "CRASHING" not in out, out)
    check("earlier crash + later skipped ticks -> stale CRASHING alert cleared", alert is None, repr(alert))

    drift = "CRONTAB DRIFT at 2026-12-24: baseline mismatch\n"
    out, alert = run_watchdog(tick("2026-12-24T08:30:05") + TRACEBACK + tick("2026-12-24T09:00:04"),
                              alert_text=drift)
    check("CRONTAB DRIFT alert is preserved when healthy", alert == drift, repr(alert))

    print("\n== 3. crash in the most recent run ==")
    # Crash mid-tick: stdout of the crashing run, then its traceback.
    mid = tick("2026-12-24T08:30:05") + tick("2026-12-24T09:00:04").replace("[trader] tick complete\n\n", "") + TRACEBACK
    matched, count = wd._detect_crashes(mid.splitlines(keepends=True))
    check("mid-tick crash in latest run detected, count 3", bool(matched) and count == 3, f"{matched} {count}")
    out, alert = run_watchdog(mid)
    check("mid-tick crash -> heartbeat CRASHING with count 3", "CRASHING: 3 exception(s)" in out, out)
    check("mid-tick crash -> alert file written", alert is not None and alert.startswith("CRASHING")
          and "3 exceptions" in alert, repr(alert))

    # Startup crash (sync_from_broker) is the latest thing in the log.
    startup = tick("2026-12-24T08:00:03", "skip") + tick("2026-12-24T08:30:05") + TRACEBACK
    out, alert = run_watchdog(startup)
    check("startup crash after previous run -> CRASHING with count 3", "CRASHING: 3 exception(s)" in out, out)
    check("startup crash -> alert file written", alert is not None and "CRASHING" in alert, repr(alert))

    # Latest run crashed, then... nothing. Earlier clean runs don't hide it.
    out, alert = run_watchdog(tick("2026-12-24T09:00:04") + tick("2026-12-24T09:30:03") + TRACEBACK,
                              alert_text=drift)
    check("latest crash overwrites nothing silently; alert written", alert is not None and "CRASHING" in alert,
          repr(alert))

    print("\n== 4. crash with no run-start marker ==")
    imp = ("Traceback (most recent call last):\n"
           "  File \"/home/colton/.openclaw/workspace/trading/v2/trader.py\", line 16, in <module>\n"
           "    from core.broker import Broker\n"
           "ImportError: cannot import name 'Broker'\n")
    check("no marker -> whole tail inspected", wd._latest_run_lines(imp.splitlines(keepends=True))
          == imp.splitlines(keepends=True))
    matched, count = wd._detect_crashes(imp.splitlines(keepends=True))
    check("import crash, no marker -> detected, count 2", bool(matched) and count == 2, f"{matched} {count}")
    out, alert = run_watchdog(imp)
    check("import crash, no marker -> heartbeat CRASHING: 2", "CRASHING: 2 exception(s)" in out, out)
    check("import crash, no marker -> alert file written", alert is not None and "CRASHING" in alert, repr(alert))

    print("\n== 5. unchanged behaviour ==")
    check("ZoneInfo America/Chicago kept", str(wd.CENTRAL) == "America/Chicago")
    check("window hours kept", (wd.TRADER_WINDOW_START_HOUR, wd.TRADER_WINDOW_END_HOUR) == (8, 15))
    check("run-start marker is '[trader] universe:'", wd.RUN_START_MARKER == "[trader] universe:")
    out, alert = run_watchdog(tick("2026-12-24T09:30:03"))
    check("healthy tick -> OK heartbeat format", "CT] OK: trader log written" in out
          and "no crash signatures" in out, out)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

real_after = {p: (p.exists(), p.stat().st_mtime if p.exists() else None) for p in (REAL_LOG, REAL_ALERT)}
check("real /tmp/v2_trader.log and .alert untouched", real_before == real_after, f"{real_before} vs {real_after}")
check("temp dir removed", not TMP.exists())

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
