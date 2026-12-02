"""Market session hours from the broker's calendar.

Why this exists
---------------
The intraday runner and the v2 trader used hardcoded clocks:
  * `timezone(timedelta(hours=-5))` — a fixed -5 offset. Chicago is -6 in
    winter, so after DST ends every gate shifted an hour early.
  * fixed 08:30 / 15:55 gates — the close was always assumed to be 4:00 PM ET.

Neither can know that Friday after Thanksgiving closes at 1:00 PM ET, or
that a holiday has no session at all. The broker's /v2/calendar is
authoritative for both.

Alpaca returns the regular session in Eastern time; `session_open` /
`session_close` are the extended-hours (4am-8pm ET) window, which is NOT
what a day-trading bot should trade. Regular hours are `open`/`close`.

Caching
-------
The calendar for a given date never changes, so it is fetched once per
day and reused. That matters for two reasons:

  * ~90 calls a day (runner every 5 min, trader every 30) is ~90 chances
    for a transient network timeout. A timeout during the EOD-exit tick
    would skip that tick's exit logic entirely.
  * The EOD exit has a narrow window (see EOD_BUFFER_MINUTES), so there
    is no later tick to retry on. Trading against a cached window makes
    the exit path independent of the network.

The cache is written atomically so a concurrent reader never sees a
partial file, and it lives in /tmp — if it is lost, the next tick simply
refetches.
"""
import json
import os
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")
EASTERN = ZoneInfo("America/New_York")

# Flatten this many minutes before the close. A market order needs a live
# market to fill into; submitting at the close bell is a coin flip.
#
# This also defines the exit WINDOW, and therefore how many chances the
# EOD exit has. With 5 minutes there was exactly one tick (14:55 CT on a
# normal close) and no retry — a failed submission rode the position
# overnight. 15 minutes gives three ticks (14:45, 14:50, 14:55).
EOD_BUFFER_MINUTES = 15

CACHE_FILE = Path("/tmp/v2_session_cache.json")
CACHE_MAX_ENTRIES = 10


def _parse_hhmm(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def _cache_load(date_str: str):
    """(found, session) for `date_str`.

    `session` is None when the date is cached as closed (a holiday).
    Returns (False, None) when the date is not cached at all.
    """
    try:
        data = json.loads(CACHE_FILE.read_text())
    except Exception:
        return False, None
    if not isinstance(data, dict) or date_str not in data:
        return False, None
    entry = data[date_str]
    if not isinstance(entry, dict):
        return False, None
    if entry.get("closed"):
        return True, None
    if not entry.get("open") or not entry.get("close"):
        return False, None
    return True, {"open": entry["open"], "close": entry["close"]}


def _cache_store(date_str: str, session) -> None:
    """Record the session for `date_str` (None means 'no session that day')."""
    try:
        data = {}
        if CACHE_FILE.exists():
            loaded = json.loads(CACHE_FILE.read_text())
            if isinstance(loaded, dict):
                data = loaded
    except Exception:
        data = {}
    data[date_str] = ({"closed": True} if not session
                      else {"open": session["open"], "close": session["close"]})
    if len(data) > CACHE_MAX_ENTRIES:
        for key in sorted(data)[:-CACHE_MAX_ENTRIES]:
            data.pop(key, None)
    try:
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, CACHE_FILE)   # atomic: readers never see a partial file
    except Exception:
        pass   # a cache write failure is not worth failing a tick over


def _window_from_session(session, now: datetime):
    if not session:
        return None
    day = now.date()
    open_dt = datetime.combine(day, _parse_hhmm(session["open"]), tzinfo=EASTERN).astimezone(CENTRAL)
    close_dt = datetime.combine(day, _parse_hhmm(session["close"]), tzinfo=EASTERN).astimezone(CENTRAL)
    return open_dt, close_dt


def session_window(broker, now: datetime) -> tuple:
    """(open_dt, close_dt) in Central time for the session on `now`'s date.

    Returns None when the market is closed that day (holiday). Callers must
    treat None as "do not trade" — failing open here means submitting
    orders into a closed market, which is exactly the bug this replaces.

    Raises when the calendar is unreachable AND the date is not already
    cached, so the caller can tell "we could not verify the session" from
    "the market is closed". Callers fail closed on that.
    """
    date_str = now.date().isoformat()

    found, cached = _cache_load(date_str)
    if found:
        return _window_from_session(cached, now)

    session = broker.get_session(date_str)
    _cache_store(date_str, session)
    return _window_from_session(session, now)


def in_session(now: datetime, open_dt: datetime, close_dt: datetime) -> bool:
    """True while the regular session is running."""
    return open_dt <= now <= close_dt


def eod_exit_time(close_dt: datetime) -> datetime:
    """When to flatten a position so it exits before the close."""
    return close_dt - timedelta(minutes=EOD_BUFFER_MINUTES)
