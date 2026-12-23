#!/usr/bin/env python3
"""Refresh the "earnings" entries of trading/v2/skip_list.json.

Runs from cron at 07:45 CT on weekdays, before the 08:00 trader tick.
Blocks NEW entries in a single stock from `earnings_days_before` (3)
trading days before its earnings date through the end of the
`earnings_days_after`-th (1) trading day after it. Exits are never
affected: trader.py only checks the skip list in its entry loop.

Data: yfinance. Ticker.calendar gives the next earnings date(s);
Ticker.info gives the most recent report (earningsTimestamp) and the next
one (earningsTimestampStart/End), so a stock that reported yesterday is
still caught after the calendar has rolled to next quarter. The Nasdaq
earnings API timed out from this host and get_earnings_dates() needs lxml,
so neither is used.

Trading days come from the Alpaca /v2/calendar (holidays excluded). If the
broker calendar is unreachable, weekdays (Mon-Fri) are used instead.

Other sources in skip_list.json ("news", "manual") are preserved.
A ticker whose fetch fails keeps its previous earnings entry if that entry
is still active, so a transient Yahoo error does not unblock it.

Usage:
  python3 scripts/update_earnings_skip_list.py [--dry-run]
"""
import argparse
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import yaml

V2_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2_DIR))

from core.session import CENTRAL, EASTERN  # noqa: E402
from core.skip_list import (is_active, read_skip_list, resolve_skip_list_path,  # noqa: E402
                            update_skip_list)
from core.universe import load_universe  # noqa: E402

SOURCE = "earnings"
DEFAULT_DAYS_BEFORE = 3
DEFAULT_DAYS_AFTER = 1


def log(msg: str) -> None:
    print(f"[earnings_skip] {datetime.now(CENTRAL).strftime('%Y-%m-%d %H:%M:%S')} CT {msg}")


def single_stocks(config: dict) -> list:
    """universe.core + flattened universe.defensive, excluding universe.etfs."""
    u = load_universe(config)
    etfs = {s.upper() for s in u["etfs"]}
    out, seen = [], set()
    groups = [u["core"]] + list(u["defensive"].values())
    for group in groups:
        for s in group:
            s = str(s).upper()
            if s and s not in etfs and s not in seen:
                seen.add(s)
                out.append(s)
    return out


# ---------------------------------------------------------------- calendar

def weekday_calendar(start: date, end: date) -> list:
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def load_trading_days(start: date, end: date, broker=None) -> tuple:
    """(sorted trading days in [start, end], source_name)."""
    try:
        if broker is None:
            from core.broker import Broker
            cfg = yaml.safe_load((V2_DIR / "config.yaml").read_text()) or {}
            broker = Broker(paper=bool((cfg.get("broker") or {}).get("paper", True)))
        r = broker._req("GET", "/v2/calendar",
                        params={"start": start.isoformat(), "end": end.isoformat()})
        r.raise_for_status()
        rows = r.json() or []
        days = sorted({date.fromisoformat(row["date"][:10]) for row in rows if row.get("date")})
        if not days:
            raise RuntimeError("empty calendar")
        return days, "alpaca"
    except Exception as e:
        log(f"WARN: Alpaca calendar unavailable ({type(e).__name__}: {e}); using weekday fallback")
        return weekday_calendar(start, end), "weekdays"


def window_for(earnings: date, trading_days: list, days_before: int, days_after: int):
    """(first blocked day, last blocked day) for an earnings date.

    Blocked from the `days_before`-th trading day strictly before the
    earnings date through the `days_after`-th trading day strictly after it.
    Returns None if the calendar does not cover the window.
    """
    before = [d for d in trading_days if d < earnings]
    after = [d for d in trading_days if d > earnings]
    if days_before > 0:
        if len(before) < days_before:
            return None
        first = before[-days_before]
    else:
        first = earnings
    if days_after > 0:
        if len(after) < days_after:
            return None
        last = after[days_after - 1]
    else:
        on_or_before = [d for d in trading_days if d <= earnings]
        last = on_or_before[-1] if on_or_before else earnings
    return first, last


def end_of_day(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59), tzinfo=CENTRAL)


# ---------------------------------------------------------------- earnings data

def _to_date(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value.astimezone(EASTERN).date() if value.tzinfo else value.date())
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and value > 1e9:
        return datetime.fromtimestamp(value, EASTERN).date()
    return None


def fetch_earnings_dates(symbol: str) -> list:
    """Sorted unique earnings dates known for a symbol (recent past + upcoming)."""
    import yfinance as yf
    t = yf.Ticker(symbol)
    found, errors = set(), []
    try:
        cal = t.calendar or {}
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        for v in (ed if isinstance(ed, (list, tuple)) else [ed]):
            d = _to_date(v)
            if d:
                found.add(d)
    except Exception as e:
        errors.append(f"calendar: {type(e).__name__}: {e}")
    try:
        info = t.info or {}
        for key in ("earningsTimestamp", "earningsTimestampStart", "earningsTimestampEnd"):
            d = _to_date(info.get(key))
            if d:
                found.add(d)
    except Exception as e:
        errors.append(f"info: {type(e).__name__}: {e}")
    if not found:
        raise RuntimeError("; ".join(errors) or "no earnings date returned")
    return sorted(found)


# ---------------------------------------------------------------- main

def build_entries(symbols, fetch, trading_days, today, days_before, days_after,
                  previous_active, now):
    entries, resolved, failed, retained = [], [], [], []
    for sym in symbols:
        try:
            dates = fetch(sym)
        except Exception as e:
            failed.append(sym)
            log(f"WARN: {sym}: earnings lookup failed ({type(e).__name__}: {e})")
            prev = previous_active.get(sym)
            if prev:
                retained.append(sym)
                entries.append(prev)
                log(f"  {sym}: keeping previous earnings block (expires {prev.get('expires_at')})")
            continue
        resolved.append(sym)
        hit = None
        for ed in dates:
            win = window_for(ed, trading_days, days_before, days_after)
            if win is None:
                continue
            first, last = win
            if first <= today <= last:
                # Several dates could match only in odd data; keep the latest expiry.
                if hit is None or last > hit[2]:
                    hit = (ed, first, last)
        if hit:
            ed, first, last = hit
            entries.append({
                "symbol": sym,
                "source": SOURCE,
                "reason": (f"earnings {ed.isoformat()}; blocked {first.isoformat()} to "
                           f"{last.isoformat()} ({days_before} trading days before, "
                           f"{days_after} after)"),
                "added_at": now.isoformat(timespec="seconds"),
                "expires_at": end_of_day(last).isoformat(),
                "earnings_date": ed.isoformat(),
            })
    return entries, resolved, failed, retained


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print the result, do not write")
    ap.add_argument("--config", default=str(V2_DIR / "config.yaml"))
    args = ap.parse_args(argv)

    config_path = Path(args.config)
    config = yaml.safe_load(config_path.read_text()) or {}
    sl_cfg = config.get("skip_list") or {}
    path = resolve_skip_list_path(config, config_path.parent)
    days_before = int(sl_cfg.get("earnings_days_before", DEFAULT_DAYS_BEFORE))
    days_after = int(sl_cfg.get("earnings_days_after", DEFAULT_DAYS_AFTER))

    now = datetime.now(CENTRAL)
    today = now.date()
    symbols = single_stocks(config)
    log(f"{len(symbols)} single stocks; window {days_before} trading days before to "
        f"{days_after} after; file {path}{' (dry run)' if args.dry_run else ''}")

    trading_days, cal_src = load_trading_days(today - timedelta(days=30),
                                              today + timedelta(days=60))
    log(f"trading calendar: {cal_src}, {len(trading_days)} sessions")

    existing = read_skip_list(path) or {}
    previous_active = {
        str(e.get("symbol", "")).upper(): e
        for e in existing.get("entries", []) or []
        if isinstance(e, dict) and e.get("source") == SOURCE and is_active(e, now)
    }

    entries, resolved, failed, retained = build_entries(
        symbols, fetch_earnings_dates, trading_days, today, days_before, days_after,
        previous_active, now)

    log(f"resolved {len(resolved)}/{len(symbols)} tickers; failed {len(failed)}"
        + (f" ({', '.join(failed)})" if failed else "")
        + (f"; retained previous block for {', '.join(retained)}" if retained else ""))
    if entries:
        for e in entries:
            log(f"BLOCK {e['symbol']}: {e['reason']}; expires {e['expires_at']}")
    else:
        log("no tickers in the earnings window today")

    if args.dry_run:
        log("dry run: skip_list.json not written")
        return 0 if resolved else 1
    if not resolved:
        log("ERROR: no ticker resolved; leaving skip_list.json unchanged")
        return 1
    doc = update_skip_list(path, SOURCE, entries, now=now)
    others = [e for e in doc["entries"] if e.get("source") != SOURCE]
    log(f"wrote {path}: {len(entries)} earnings entries, {len(others)} from other sources")
    return 0


if __name__ == "__main__":
    sys.exit(main())
