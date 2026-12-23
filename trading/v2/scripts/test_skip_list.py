#!/usr/bin/env python3
"""Tests for the skip list (core/skip_list.py), its use in trader.py, and
the earnings window in scripts/update_earnings_skip_list.py.

Covers:
  1. active vs expired entries; missing / empty / malformed file fail-open
  2. update_skip_list replaces "earnings", preserves active "news"/"manual",
     prunes expired entries, writes atomically
  3. trader.main() blocks NEW entries for skipped symbols and NEVER blocks
     exits for skipped symbols (full tick against a fake broker)
  4. earnings window: 3 trading days before through 1 trading day after,
     with holidays from the broker calendar and a weekday fallback

Time-dependent rules: every clock is injected; date fixtures are anchored to
today. No broker orders are placed and no network is used.

Run:  python3 trading/v2/scripts/test_skip_list.py
Exit code 0 = pass, 1 = fail.
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


trader = _load("v2_trader", os.path.join(V2_DIR, "trader.py"))
earn = _load("v2_earnings_skip", os.path.join(V2_DIR, "scripts", "update_earnings_skip_list.py"))

from core.session import CENTRAL  # noqa: E402
from core.skip_list import (load_active_skip_list, resolve_skip_list_path,  # noqa: E402
                            update_skip_list)
from strategies.base import TradeProposal  # noqa: E402

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


TMP = Path(tempfile.mkdtemp(prefix="skip_list_test_"))
NOW = datetime.now(CENTRAL).replace(microsecond=0)
iso = lambda dt: dt.isoformat(timespec="seconds")


def write(name, content):
    p = TMP / name
    p.write_text(content if isinstance(content, str) else json.dumps(content))
    return p


# ---------------------------------------------------------------- 1. loading
print("== 1. active vs expired, fail-open ==")
p = write("basic.json", {"updated_at": iso(NOW), "entries": [
    {"symbol": "mu", "source": "earnings", "reason": "earnings soon",
     "expires_at": iso(NOW + timedelta(days=2))},
    {"symbol": "ORCL", "source": "news", "reason": "old",
     "expires_at": iso(NOW - timedelta(minutes=1))},
    {"symbol": "KO", "source": "manual", "reason": "no expiry"},
    {"symbol": "PEP", "source": "earnings", "reason": "expires exactly now",
     "expires_at": iso(NOW)},
]})
active = load_active_skip_list(p, now=NOW)
check("future expiry is active (symbol uppercased)", "MU" in active, f"got {sorted(active)}")
check("past expiry is not active", "ORCL" not in active, f"got {sorted(active)}")
check("entry without expires_at stays active", "KO" in active, f"got {sorted(active)}")
check("entry expiring exactly now is still active", "PEP" in active, f"got {sorted(active)}")
later = load_active_skip_list(p, now=NOW + timedelta(days=3))
check("later clock expires the earnings entries", "MU" not in later and "PEP" not in later,
      f"got {sorted(later)}")

# UTC 'Z' expiry compared correctly against a CT clock
p_utc = write("utc.json", {"entries": [{"symbol": "IBM", "source": "news",
              "expires_at": (NOW + timedelta(hours=1)).astimezone(__import__("datetime").timezone.utc)
              .strftime("%Y-%m-%dT%H:%M:%SZ")}]})
check("UTC expiry parsed with its zone", "IBM" in load_active_skip_list(p_utc, now=NOW))

check("missing file -> {}", load_active_skip_list(TMP / "does_not_exist.json", now=NOW) == {})
check("empty file -> {}", load_active_skip_list(write("empty.json", ""), now=NOW) == {})
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    bad = load_active_skip_list(write("bad.json", "{not json"), now=NOW)
check("malformed JSON -> {}", bad == {})
check("malformed JSON logs a warning", "skip_list" in buf.getvalue(), buf.getvalue())
check("wrong structure -> {}", load_active_skip_list(write("list.json", "[1, 2]"), now=NOW) == {})
check("default path is skip_list.json beside config.yaml",
      resolve_skip_list_path({}) == Path(V2_DIR) / "skip_list.json")
check("config path is honoured",
      resolve_skip_list_path({"skip_list": {"path": "/x/y.json"}}) == Path("/x/y.json"))

# ---------------------------------------------------------------- 2. updating
print("\n== 2. update_skip_list ==")
p2 = write("update.json", {"updated_at": iso(NOW - timedelta(days=1)), "entries": [
    {"symbol": "OLD", "source": "earnings", "reason": "previous run",
     "expires_at": iso(NOW + timedelta(days=1))},
    {"symbol": "NEWS", "source": "news", "reason": "guidance cut",
     "expires_at": iso(NOW + timedelta(days=1))},
    {"symbol": "MAN", "source": "manual", "reason": "halt risk",
     "expires_at": iso(NOW + timedelta(days=5))},
    {"symbol": "GONE", "source": "news", "reason": "expired news",
     "expires_at": iso(NOW - timedelta(days=1))},
    {"symbol": "DEADMAN", "source": "manual", "reason": "expired manual",
     "expires_at": iso(NOW - timedelta(hours=2))},
]})
doc = update_skip_list(p2, "earnings", [
    {"symbol": "new", "reason": "earnings soon", "expires_at": iso(NOW + timedelta(days=3)),
     "earnings_date": (NOW + timedelta(days=2)).date().isoformat()},
], now=NOW)
on_disk = json.loads(p2.read_text())
syms = {(e["symbol"], e["source"]) for e in on_disk["entries"]}
check("written file equals returned doc", on_disk == doc)
check("old earnings entry replaced", ("OLD", "earnings") not in syms, f"got {syms}")
check("new earnings entry added, uppercased, source stamped", ("NEW", "earnings") in syms, f"got {syms}")
check("active news entry preserved", ("NEWS", "news") in syms, f"got {syms}")
check("active manual entry preserved", ("MAN", "manual") in syms, f"got {syms}")
check("expired news entry pruned", ("GONE", "news") not in syms, f"got {syms}")
check("expired manual entry pruned", ("DEADMAN", "manual") not in syms, f"got {syms}")
check("updated_at refreshed", on_disk["updated_at"] == iso(NOW), on_disk["updated_at"])
new_e = next(e for e in on_disk["entries"] if e["symbol"] == "NEW")
check("added_at filled in", new_e.get("added_at") == iso(NOW), str(new_e))
check("no temp files left behind", not [f for f in TMP.iterdir() if f.name.endswith(".tmp")])

# clearing earnings (empty list) keeps other sources
update_skip_list(p2, "earnings", [], now=NOW)
syms = {(e["symbol"], e["source"]) for e in json.loads(p2.read_text())["entries"]}
check("empty earnings update clears earnings only",
      syms == {("NEWS", "news"), ("MAN", "manual")}, f"got {syms}")

# a corrupt existing file does not crash the writer
p3 = write("corrupt.json", "{broken")
with contextlib.redirect_stderr(io.StringIO()):
    update_skip_list(p3, "earnings", [{"symbol": "MU", "expires_at": iso(NOW + timedelta(days=1))}], now=NOW)
check("writer recovers from a corrupt file", "MU" in load_active_skip_list(p3, now=NOW))
# creating a brand new file
p4 = TMP / "fresh.json"
update_skip_list(p4, "earnings", [], now=NOW)
check("writer creates a missing file", json.loads(p4.read_text())["entries"] == [])

# ---------------------------------------------------------------- 3. trader
print("\n== 3. trader.py blocks entries, never exits ==")


class FakeBroker:
    def __init__(self, positions):
        self.positions = positions
        self.submitted = []

    def get_account(self):
        return {"equity": 24000.0, "cash": 24000.0, "buying_power": 96000.0,
                "portfolio_value": 24000.0}

    def get_positions(self):
        return list(self.positions)

    def get_orders(self, status="open"):
        return []

    def get_orders_paged(self, *a, **k):
        return []

    def get_order(self, oid):
        return {}

    def submit_order(self, order):
        self.submitted.append((order.symbol, order.side, order.qty))
        return {"id": f"order-{len(self.submitted)}", "status": "filled",
                "filled_avg_price": "100.0", "filled_qty": str(order.qty)}


class FakeStrategy:
    name = "rsi_stock"
    max_positions = 5

    def __init__(self, entries, exits):
        self.entries = entries
        self.exits = exits

    def manage(self, position, registry):
        if position.symbol in self.exits:
            return TradeProposal(position.symbol, abs(position.qty), "sell", "market",
                                 strategy=self.name, reason="stop_loss")
        return None

    def evaluate(self, registry):
        return [TradeProposal(s, 5, "buy", "market", strategy=self.name, notional=500.0)
                for s in self.entries]


def held(symbol, qty=10):
    return {"symbol": symbol, "qty": str(qty), "avg_entry_price": "100",
            "market_value": str(abs(qty) * 100), "unrealized_pl": "0",
            "cost_basis": str(abs(qty) * 100), "asset_class": "us_equity"}


def run_trader(skip_content, positions, entries, exits):
    """Run trader.main() once with fakes. skip_content None = file missing."""
    d = Path(tempfile.mkdtemp(prefix="skip_trader_", dir=TMP))
    cfg = yaml.safe_load((Path(V2_DIR) / "config.yaml").read_text())
    cfg["journal"]["path"] = str(d / "journal.json")
    skip_path = d / "skip_list.json"
    cfg["skip_list"] = {"path": str(skip_path)}
    if skip_content is not None:
        skip_path.write_text(skip_content if isinstance(skip_content, str) else json.dumps(skip_content))
    (d / "config.yaml").write_text(yaml.safe_dump(cfg))
    journal = {"trades": [dict(symbol=p["symbol"], strategy="rsi_stock", status="open",
                               qty=abs(int(float(p["qty"]))), tags={}) for p in positions]}
    (d / "journal.json").write_text(json.dumps(journal))

    broker = FakeBroker(positions)
    saved = {k: getattr(trader, k) for k in ("Broker", "load_strategies", "_session_allows_trading", "__file__")}
    trader.Broker = lambda paper=True: broker
    trader.load_strategies = lambda config, universe: [FakeStrategy(entries, exits)]
    trader._session_allows_trading = lambda broker, now: True
    trader.__file__ = str(d / "trader.py")
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            trader.main()
    finally:
        for k, v in saved.items():
            setattr(trader, k, v)
    return broker.submitted, out.getvalue()


future = iso(datetime.now(CENTRAL) + timedelta(days=2))
past = iso(datetime.now(CENTRAL) - timedelta(days=2))
skip_doc = {"updated_at": future, "entries": [
    {"symbol": "MU", "source": "earnings", "reason": "earnings 2 days out", "expires_at": future},
    {"symbol": "ORCL", "source": "earnings", "reason": "earnings tomorrow", "expires_at": future},
    {"symbol": "KO", "source": "news", "reason": "expired block", "expires_at": past},
]}

# MU is held and its stop fires; ORCL is proposed as a new entry; KO's block expired; AAPL is clean.
subs, log = run_trader(skip_doc, [held("MU")], ["orcl", "KO", "AAPL"], exits={"MU"})
check("exit for skipped MU is submitted", ("MU", "sell", 10) in subs, f"submitted {subs}; log:\n{log}")
check("exit for skipped MU is not logged as blocked", "SKIP_LIST: blocking new entry for MU" not in log, log)
check("new entry for skipped ORCL (lowercase proposal) is blocked",
      not any(s[0] == "orcl" for s in subs), f"submitted {subs}")
check("block is logged in the SKIP_LIST format",
      "[trader] SKIP_LIST: blocking new entry for orcl (earnings: earnings tomorrow, expires " in log, log)
check("expired skip entry does not block KO", ("KO", "buy", 5) in subs, f"submitted {subs}")
check("unlisted AAPL entry is submitted", ("AAPL", "buy", 5) in subs, f"submitted {subs}")

# Adding to a held skipped symbol is still a new entry -> blocked.
subs, log = run_trader(skip_doc, [held("MU")], ["MU"], exits=set())
check("adding to a held skipped symbol is blocked", not subs, f"submitted {subs}")

# A sell proposal against a held long in the entry loop is an exit -> not blocked.
class SellProposalStrategy(FakeStrategy):
    def evaluate(self, registry):
        return [TradeProposal("MU", 10, "sell", "market", strategy=self.name)]


_orig = FakeStrategy.evaluate
FakeStrategy.evaluate = SellProposalStrategy.evaluate
try:
    subs, log = run_trader(skip_doc, [held("MU")], [], exits=set())
finally:
    FakeStrategy.evaluate = _orig
check("sell proposal that closes a held skipped long is not blocked", ("MU", "sell", 10) in subs,
      f"submitted {subs}; log:\n{log}")

for label, content in (("missing", None), ("malformed", "{nope"), ("empty", "")):
    subs, log = run_trader(content, [], ["ORCL", "AAPL"], exits=set())
    check(f"{label} skip list fails open (both entries submitted)",
          ("ORCL", "buy", 5) in subs and ("AAPL", "buy", 5) in subs, f"submitted {subs}; log:\n{log}")

# ---------------------------------------------------------------- 4. window
print("\n== 4. earnings window (3 trading days before .. 1 trading day after) ==")
# Anchor on a Monday at least a week out, so fixtures never collide with "today".
base = date.today() + timedelta(days=14)
base -= timedelta(days=base.weekday())          # a Monday
MON, TUE, WED, THU, FRI = (base + timedelta(days=i) for i in range(5))
NEXT_MON, NEXT_TUE = base + timedelta(days=7), base + timedelta(days=8)
PREV_FRI = base - timedelta(days=3)

days = earn.weekday_calendar(base - timedelta(days=30), base + timedelta(days=30))
win = earn.window_for(THU, days, 3, 1)
check("Thursday earnings: blocked Mon .. Fri", win == (MON, FRI), f"got {win}")
win = earn.window_for(FRI, days, 3, 1)
check("Friday earnings: the 'after' day skips the weekend -> next Monday",
      win == (TUE, NEXT_MON), f"got {win}")
win = earn.window_for(MON, days, 3, 1)
check("Monday earnings: 3 trading days before is the previous Wednesday",
      win == (PREV_FRI - timedelta(days=2), TUE), f"got {win}")

# Broker calendar with a holiday on the Wednesday before a Thursday report.
holiday = WED


class CalBroker:
    def _req(self, method, path, params=None):
        start = date.fromisoformat(params["start"])
        end = date.fromisoformat(params["end"])
        rows = [{"date": d.isoformat(), "open": "09:30", "close": "16:00"}
                for d in earn.weekday_calendar(start, end) if d != holiday]

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return rows
        return R()


class DeadBroker:
    def _req(self, *a, **k):
        raise ConnectionError("calendar down")


cal, src = earn.load_trading_days(base - timedelta(days=30), base + timedelta(days=30), CalBroker())
check("Alpaca calendar used when reachable", src == "alpaca", src)
check("holiday is not a trading day", WED not in cal)
win = earn.window_for(THU, cal, 3, 1)
check("holiday counts: Thursday earnings blocked from the previous Friday",
      win == (PREV_FRI, FRI), f"got {win}")
with contextlib.redirect_stdout(io.StringIO()):
    fb, src = earn.load_trading_days(base - timedelta(days=7), base + timedelta(days=7), DeadBroker())
check("weekday fallback when the broker calendar fails",
      src == "weekdays" and fb == earn.weekday_calendar(base - timedelta(days=7), base + timedelta(days=7)),
      f"{src}")

# build_entries over simulated days around a Thursday report.
def blocked_on(today, dates):
    now = datetime.combine(today, datetime.min.time(), tzinfo=CENTRAL).replace(hour=7, minute=45)
    entries, *_ = earn.build_entries(["TEST"], lambda s: dates, days, today, 3, 1, {}, now)
    return entries


prev_fri_before = PREV_FRI
cases = [
    (PREV_FRI - timedelta(days=1), False, "4 trading days before"),
    (MON, True, "3 trading days before"),
    (WED, True, "1 trading day before"),
    (THU, True, "earnings day"),
    (FRI, True, "1 trading day after"),
    (NEXT_MON, False, "2 trading days after (weekend skipped)"),
]
for today, expect, label in cases:
    got = blocked_on(today, [THU])
    check(f"{label} ({today}): {'blocked' if expect else 'not blocked'}", bool(got) == expect, f"got {got}")

got = blocked_on(FRI, [THU])
check("expires_at is 23:59:59 CT on the trading day after earnings",
      got and got[0]["expires_at"] == f"{FRI.isoformat()}T23:59:59"
      + datetime.combine(FRI, datetime.min.time(), tzinfo=CENTRAL).strftime("%z")[:3] + ":00",
      f"got {got}")
check("entry carries source, earnings_date and reason",
      got and got[0]["source"] == "earnings" and got[0]["earnings_date"] == THU.isoformat()
      and "earnings" in got[0]["reason"], f"got {got}")

# The day after earnings, only the PAST date is known (calendar rolled forward).
got = blocked_on(FRI, [THU, THU + timedelta(days=91)])
check("past earnings date still blocks the day after", bool(got), f"got {got}")

# Friday report: still blocked the following Monday.
got = blocked_on(NEXT_MON, [FRI])
check("Friday earnings still blocked the next Monday", bool(got), f"got {got}")
got = blocked_on(NEXT_TUE, [FRI])
check("Friday earnings unblocked the next Tuesday", not got, f"got {got}")

# Fetch failure keeps the previous active block for that symbol.
prev = {"TEST": {"symbol": "TEST", "source": "earnings", "reason": "previous",
                 "expires_at": iso(NOW + timedelta(days=1))}}


def boom(s):
    raise RuntimeError("yahoo down")


with contextlib.redirect_stdout(io.StringIO()):
    entries, resolved, failed, retained = earn.build_entries(
        ["TEST", "OK"], boom if True else None, days, MON, 3, 1, prev, NOW)
check("per-ticker fetch failure does not crash and is reported",
      failed == ["TEST", "OK"] and resolved == [], f"{failed} {resolved}")
check("failed ticker keeps its previous active earnings block",
      [e["symbol"] for e in entries] == ["TEST"] and retained == ["TEST"], f"{entries}")

cfg = yaml.safe_load((Path(V2_DIR) / "config.yaml").read_text())
stocks = earn.single_stocks(cfg)
etfs = set(cfg["universe"]["etfs"])
check("universe: 42 single stocks, no ETFs", len(stocks) == 42 and not (set(stocks) & etfs),
      f"{len(stocks)}: {stocks}")
sl = cfg.get("skip_list") or {}
check("config has skip_list defaults 3 / 1",
      sl.get("earnings_days_before") == 3 and sl.get("earnings_days_after") == 1, str(sl))

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
