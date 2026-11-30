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
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")
EASTERN = ZoneInfo("America/New_York")

# Flatten this many minutes before the close. A market order needs a live
# market to fill into; submitting at the close bell is a coin flip.
EOD_BUFFER_MINUTES = 5


def _parse_hhmm(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def session_window(broker, now: datetime) -> tuple:
    """(open_dt, close_dt) in Central time for the session on `now`'s date.

    Returns None when the market is closed that day (holiday) or the
    calendar could not be reached. Callers must treat None as "do not
    trade" — failing open here means submitting orders into a closed
    market, which is exactly the bug this replaces.
    """
    sess = broker.get_session(now.date().isoformat())
    if not sess:
        return None
    day = now.date()
    open_dt = datetime.combine(day, _parse_hhmm(sess["open"]), tzinfo=EASTERN).astimezone(CENTRAL)
    close_dt = datetime.combine(day, _parse_hhmm(sess["close"]), tzinfo=EASTERN).astimezone(CENTRAL)
    return open_dt, close_dt


def in_session(now: datetime, open_dt: datetime, close_dt: datetime) -> bool:
    """True while the regular session is running."""
    return open_dt <= now <= close_dt


def eod_exit_time(close_dt: datetime) -> datetime:
    """When to flatten a position so it exits before the close."""
    return close_dt - timedelta(minutes=EOD_BUFFER_MINUTES)
