#!/usr/bin/env python3
"""Regression tests for the 2026-12-21 Alpaca v2 bug fixes.

Covers:
  1. SPY intraday shorts are sized in WHOLE shares (Alpaca rejects fractional
     shorts); longs keep fractional sizing.
  2. The SPY intraday EOD exit books its realized P&L into realized_pnl_today,
     so the 1% daily loss cap sees it.
  3. The trader backfills the broker's entry fill onto OPEN journal rows that
     were booked at the proposal price, and leaves closed rows alone.
  4. Exits are journaled with the specific reason (stop_loss, take_profit,
     trailing_stop) instead of a generic "EXIT".
  5. The watchdog prints a timestamped heartbeat line on every run.
  6. vix_spread_matrix asks for expiration_date as YYYY-MM-DD, logs API
     errors, and stays disabled in config.yaml.

Time-dependent rules followed: every clock is injected or pinned, and date
fixtures are anchored to today rather than hardcoded.

No broker orders are placed: every broker is a fake, and the watchdog and
vix tests never touch the network.

Run:  python3 trading/v2/scripts/test_alpaca_bugfixes.py
Exit code 0 = pass, 1 = fail.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
sys.path.insert(0, V2_DIR)

import pandas as pd

from core.journal import Journal
from core.positions import Position
from strategies.spy_intraday_meanrev import IntradayState, SpyIntradayMeanRev


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


runner = _load("v2_intraday", os.path.join(V2_DIR, "spy_intraday_runner.py"))
trader = _load("v2_trader", os.path.join(V2_DIR, "trader.py"))
watchdog = _load("v2_watchdog", os.path.join(V2_DIR, "scripts", "watchdog.py"))
from strategies import vix_spread_matrix as vix
from strategies.rsi_stock import RSIStockStrategy

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


CENTRAL = ZoneInfo("America/Chicago")
_TODAY = datetime.now(CENTRAL).date()
TODAY = _TODAY.isoformat()


def at(hour, minute=0, day_offset=0):
    d = _TODAY + timedelta(days=day_offset)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=CENTRAL)


MID_SESSION = at(11, 0)
EOD_WINDOW = at(14, 50)

RISING = pd.Series([100.0 + i * 0.5 for i in range(60)])    # RSI high -> short entry signal
FALLING = pd.Series([200.0 - i * 0.5 for i in range(60)])   # RSI low -> long entry signal


class FakeBroker:
    def __init__(self, positions=None, equity=24000.0, reject=False):
        self.positions = positions or []
        self.equity = equity
        self.reject = reject
        self.submitted = []

    def get_orders(self, status="open"):
        return []

    def get_positions(self):
        return self.positions

    def get_account(self):
        return {"equity": self.equity}

    def submit_order(self, order):
        self.submitted.append(order)
        if self.reject:
            return {"error": True, "status": 422, "message": "rejected"}
        return {"id": f"order-{len(self.submitted)}", "status": "accepted"}


def run_tick(broker, state, bars, now, price):
    saved = {}
    monkey = {
        "load_state": lambda: state,
        "save_state": lambda st: saved.__setitem__("state", st),
        "fetch_5min_bars": lambda *a, **k: bars,
        "fetch_snapshot": lambda *a, **k: {"latestTrade": {"p": price}},
        "reconcile_state_with_broker": lambda b, s: s,
        "session_window": lambda b, n: (n.replace(hour=8, minute=30),
                                        n.replace(hour=15, minute=0)),
        "is_market_hours": lambda *a, **k: True,
    }
    originals = {k: getattr(runner, k) for k in monkey}
    for k, v in monkey.items():
        setattr(runner, k, v)
    try:
        strategy = SpyIntradayMeanRev(universe=["SPY"], rsi_period=14, oversold=25,
                                      overbought=75, target_pct=0.003, stop_pct=0.005,
                                      position_pct=0.05, max_daily_loss_pct=0.01,
                                      eod_exit_hour=15, eod_exit_minute=55,
                                      no_entry_first_min=0)
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run_tick(broker, strategy, now=now)
    finally:
        for k, v in originals.items():
            setattr(runner, k, v)
    return saved.get("state", state)


# Sanity: the fixture series really do produce the signals we assume.
from strategies.spy_intraday_meanrev import compute_rsi
rsi_rising = float(compute_rsi(RISING, 14).iloc[-1])
rsi_falling = float(compute_rsi(FALLING, 14).iloc[-1])

print("== 1. short entries are whole shares; longs stay fractional ==")
check("rising fixture is an overbought (short) signal", rsi_rising > 75, f"rsi {rsi_rising}")
check("falling fixture is an oversold (long) signal", rsi_falling < 25, f"rsi {rsi_falling}")

# equity 24,000 x 5% = $1,200 notional; SPY at 700 -> 1.71 shares fractional.
broker = FakeBroker(equity=24000.0)
state = IntradayState(date=TODAY, current_equity=24000.0)
run_tick(broker, state, RISING, MID_SESSION, price=700.0)
check("a short entry is submitted", len(broker.submitted) == 1, f"{len(broker.submitted)}")
if broker.submitted:
    o = broker.submitted[0]
    check("the short order is a sell", o.side == "sell", o.side)
    check("the short qty is a whole number of shares",
          float(o.qty) == int(o.qty), f"qty {o.qty}")
    check("the short qty is floored, not rounded (1200/700 = 1.71 -> 1)",
          int(o.qty) == 1, f"qty {o.qty}")

broker = FakeBroker(equity=24000.0)
state = IntradayState(date=TODAY, current_equity=24000.0)
run_tick(broker, state, FALLING, MID_SESSION, price=700.0)
check("a long entry is submitted", len(broker.submitted) == 1, f"{len(broker.submitted)}")
if broker.submitted:
    o = broker.submitted[0]
    check("the long order is a buy", o.side == "buy", o.side)
    check("the long qty stays fractional (1200/700 = 1.71)",
          abs(float(o.qty) - 1.71) < 1e-9, f"qty {o.qty}")

print("\n== 1b. a short that sizes below 1 whole share is skipped, not sent ==")
# equity 10,000 x 5% = $500 < one $700 share.
broker = FakeBroker(equity=10000.0)
state = IntradayState(date=TODAY, current_equity=10000.0)
st = run_tick(broker, state, RISING, MID_SESSION, price=700.0)
check("no short order is submitted when it would be < 1 share",
      len(broker.submitted) == 0, f"{len(broker.submitted)}")
check("state stays flat", st.side is None, f"side {st.side}")

# Control: the same small account CAN still go long fractionally.
broker = FakeBroker(equity=10000.0)
state = IntradayState(date=TODAY, current_equity=10000.0)
run_tick(broker, state, FALLING, MID_SESSION, price=700.0)
check("a fractional long under 1 share is still allowed (control)",
      len(broker.submitted) == 1 and abs(float(broker.submitted[0].qty) - 0.71) < 1e-9,
      f"{[o.qty for o in broker.submitted]}")

print("\n== 2. the EOD exit books realized P&L into realized_pnl_today ==")
# Long 2 shares from 700; last bar close is 129.5 -> loss (129.5-700)*2.
last_falling = float(FALLING.iloc[-1])
broker = FakeBroker()
state = IntradayState(date=TODAY, side="long", qty=2.0, entry_price=700.0,
                      current_equity=24000.0, realized_pnl_today=-5.0)
st = run_tick(broker, state, FALLING, EOD_WINDOW, price=700.0)
check("the EOD exit order is submitted", len(broker.submitted) == 1, f"{len(broker.submitted)}")
expected = -5.0 + (last_falling - 700.0) * 2.0
check("a losing long EOD exit is added to realized_pnl_today",
      abs(st.realized_pnl_today - expected) < 1e-6,
      f"got {st.realized_pnl_today}, expected {expected}")
check("the position is cleared after the EOD exit", st.side is None)

# Short 2 shares from 100; last close 129.5 -> loss (129.5-100)*2 on the short.
last_rising = float(RISING.iloc[-1])
broker = FakeBroker()
state = IntradayState(date=TODAY, side="short", qty=2.0, entry_price=100.0,
                      current_equity=24000.0)
st = run_tick(broker, state, RISING, EOD_WINDOW, price=100.0)
expected = -(last_rising - 100.0) * 2.0
check("a losing short EOD exit is booked with the short sign",
      len(broker.submitted) == 1 and abs(st.realized_pnl_today - expected) < 1e-6,
      f"got {st.realized_pnl_today}, expected {expected}")

# Winning long EOD exit.
broker = FakeBroker()
state = IntradayState(date=TODAY, side="long", qty=2.0, entry_price=100.0,
                      current_equity=24000.0)
st = run_tick(broker, state, FALLING, EOD_WINDOW, price=100.0)
expected = (last_falling - 100.0) * 2.0
check("a winning long EOD exit is booked as a gain",
      abs(st.realized_pnl_today - expected) < 1e-6,
      f"got {st.realized_pnl_today}, expected {expected}")

# Rejected EOD order: nothing booked, position kept for retry.
broker = FakeBroker(reject=True)
state = IntradayState(date=TODAY, side="long", qty=2.0, entry_price=700.0,
                      current_equity=24000.0, realized_pnl_today=-5.0)
st = run_tick(broker, state, FALLING, EOD_WINDOW, price=700.0)
check("a rejected EOD exit books no P&L", st.realized_pnl_today == -5.0,
      f"got {st.realized_pnl_today}")
check("a rejected EOD exit keeps the position", st.side == "long", f"side {st.side}")

# The booked EOD loss feeds the daily loss cap: after it, no new entry.
broker = FakeBroker(equity=24000.0)
state = IntradayState(date=TODAY, current_equity=24000.0, realized_pnl_today=-300.0)
run_tick(broker, state, FALLING, MID_SESSION, price=700.0)
check("realized_pnl_today beyond 1% of equity blocks a new entry (cap reads it)",
      len(broker.submitted) == 0, f"{len(broker.submitted)}")

print("\n== 3. open journal rows get the broker's entry fill ==")


class FakeOrderBroker:
    def __init__(self, orders):
        self.orders = orders
        self.lookups = []

    def get_order(self, order_id):
        self.lookups.append(order_id)
        if order_id not in self.orders:
            raise RuntimeError("404 order not found")
        return self.orders[order_id]


jpath = os.path.join(tempfile.mkdtemp(), "journal.json")
j = Journal(jpath)
j.data["trades"] = [
    {"symbol": "ORCL", "status": "open", "qty": 26, "notional": 2922.92,
     "fill_source": "proposal", "order_id": "ord-orcl", "strategy": "rsi_stock"},
    {"symbol": "MU", "status": "open", "qty": 3, "notional": 2579.43,
     "fill_source": "proposal", "order_id": "ord-mu", "strategy": "rsi_stock"},
    {"symbol": "IBM", "status": "open", "qty": 5, "notional": 1000.0,
     "fill_source": "proposal", "order_id": "ord-ibm", "strategy": "rsi_stock"},
    {"symbol": "DIS", "status": "closed", "qty": 39, "entry_price": None,
     "fill_source": None, "order_id": "ord-dis", "exit_pnl": -13.07,
     "exit_reason": "EXIT", "strategy": "rsi_stock"},
    {"symbol": "PEP", "status": "open", "qty": 4, "entry_price": 140.0,
     "fill_source": "broker", "order_id": "ord-pep", "strategy": "rsi_stock"},
]
j._save()
fb = FakeOrderBroker({
    "ord-orcl": {"symbol": "ORCL", "status": "filled", "filled_avg_price": "113.02", "filled_qty": "26"},
    "ord-mu": {"symbol": "MU", "status": "filled", "filled_avg_price": "861.25", "filled_qty": "3"},
    "ord-ibm": {"symbol": "IBM", "status": "accepted", "filled_avg_price": None, "filled_qty": "0"},
    "ord-dis": {"symbol": "DIS", "status": "filled", "filled_avg_price": "110.00", "filled_qty": "39"},
    "ord-pep": {"symbol": "PEP", "status": "filled", "filled_avg_price": "999.0", "filled_qty": "4"},
})
with contextlib.redirect_stdout(io.StringIO()):
    n = trader._sync_entry_fills(j, fb)
rows = {t["symbol"]: t for t in json.loads(Path(jpath).read_text())["trades"]}
check("two open proposal rows were updated", n == 2, f"updated {n}")
check("ORCL carries the broker fill", rows["ORCL"].get("entry_price") == 113.02
      and rows["ORCL"].get("fill_source") == "broker", f"{rows['ORCL']}")
check("ORCL notional is recomputed from the fill",
      rows["ORCL"].get("notional") == round(113.02 * 26, 2), f"{rows['ORCL'].get('notional')}")
check("MU carries the broker fill", rows["MU"].get("entry_price") == 861.25
      and rows["MU"].get("entry_qty") == 3.0, f"{rows['MU']}")
check("an unfilled entry stays at proposal for the next tick",
      rows["IBM"].get("fill_source") == "proposal" and rows["IBM"].get("entry_price") is None)
check("a CLOSED historical row is not touched",
      rows["DIS"].get("entry_price") is None and rows["DIS"].get("fill_source") is None
      and "ord-dis" not in fb.lookups)
check("a row already booked at the broker fill is not re-fetched",
      rows["PEP"].get("entry_price") == 140.0 and "ord-pep" not in fb.lookups)

# Second pass is idempotent, and a broker error does not raise.
with contextlib.redirect_stdout(io.StringIO()):
    n2 = trader._sync_entry_fills(j, fb)
check("a second pass updates nothing", n2 == 0, f"updated {n2}")
j.data["trades"].append({"symbol": "XYZ", "status": "open", "qty": 1,
                         "fill_source": "proposal", "order_id": "missing"})
try:
    with contextlib.redirect_stdout(io.StringIO()):
        trader._sync_entry_fills(j, fb)
    check("a broker lookup error is tolerated", True)
except Exception as e:
    check("a broker lookup error is tolerated", False, repr(e))

src = open(os.path.join(V2_DIR, "trader.py")).read()
check("main() calls the fill sync", chr(10) + "    _sync_entry_fills(journal, broker)" + chr(10) in src)

print("\n== 4. exits are journaled with the specific reason ==")


def pos(price, avg, peak):
    return Position(symbol="TEST", qty=10, avg_entry_price=avg,
                    market_value=price * 10, unrealized_pl=(price - avg) * 10,
                    cost_basis=avg * 10, asset_class="us_equity",
                    strategy="rsi_stock", peak_price=peak)


strat = RSIStockStrategy(universe=["TEST"])
a = strat.manage(pos(95.0, 100.0, 100.0), None)
check("a -5% move is a stop_loss exit", a is not None and a.reason == "stop_loss",
      f"{getattr(a, 'reason', None)}")
a = strat.manage(pos(109.0, 100.0, 109.0), None)
check("a +9% move is a take_profit exit", a is not None and a.reason == "take_profit",
      f"{getattr(a, 'reason', None)}")
a = strat.manage(pos(99.0, 100.0, 105.0), None)
check("a 5.7% drop from the peak is a trailing_stop exit",
      a is not None and a.reason == "trailing_stop", f"{getattr(a, 'reason', None)}")
a = strat.manage(pos(101.0, 100.0, 101.0), None)
check("a quiet position is held", a is None)

check("the trader no longer journals a generic EXIT", 'reason="EXIT"' not in src)
check("the trader journals the action's reason",
      'exit_reason = getattr(action, "reason", "") or "exit"' in src
      and "reason=exit_reason" in src)

j2 = Journal(os.path.join(tempfile.mkdtemp(), "journal.json"))
j2.record_open({"symbol": "TEST", "qty": 10, "strategy": "rsi_stock"})
j2.record_close("TEST", 95.0, -50.0, reason="stop_loss")
check("record_close persists the specific reason",
      j2.data["trades"][-1].get("exit_reason") == "stop_loss")
from strategies.base import TradeProposal
check("an exit proposal's reason is not sent to the broker",
      "reason" not in TradeProposal("TEST", 1, "sell", reason="stop_loss").to_order().to_payload())

print("\n== 5. the watchdog prints a heartbeat on every run ==")


def run_watchdog(now, log_age_min=None, log_text="tick complete\n"):
    d = Path(tempfile.mkdtemp())
    log = d / "v2_trader.log"
    if log_age_min is not None:
        log.write_text(log_text)
        ts = (now - timedelta(minutes=log_age_min)).timestamp()
        os.utime(log, (ts, ts))
    saved = (watchdog.LOG, watchdog.ALERT, watchdog.datetime)

    class PinnedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    watchdog.LOG, watchdog.ALERT, watchdog.datetime = log, d / "alert", PinnedDT
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            watchdog.main()
    finally:
        watchdog.LOG, watchdog.ALERT, watchdog.datetime = saved
    return buf.getvalue(), (d / "alert").exists()


HB = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} CT\] (\w+): ")
# Weekday anchored to this week: Monday of the current week, at 11:00 CT.
monday = at(11, 0, day_offset=-_TODAY.weekday())
saturday = monday + timedelta(days=5)

out, alert = run_watchdog(monday, log_age_min=5)
check("healthy market-hours run prints one heartbeat",
      len(out.strip().splitlines()) == 1 and HB.match(out) and " OK: " in out, repr(out))
check("healthy run writes no alert", not alert)
check("heartbeat carries the pinned clock", monday.strftime("%Y-%m-%d %H:%M:%S") in out, repr(out))

out, alert = run_watchdog(monday, log_age_min=90)
check("a stale trader log prints STALE and alerts", " STALE: " in out and alert, repr(out))

out, alert = run_watchdog(monday, log_age_min=5, log_text="Traceback (most recent call last):\n")
check("a crashing trader prints CRASHING and alerts", " CRASHING: " in out and alert, repr(out))

out, alert = run_watchdog(monday, log_age_min=None)
check("a missing trader log prints CRITICAL", " CRITICAL: " in out and alert, repr(out))

out, alert = run_watchdog(saturday, log_age_min=60)
check("off-hours run still prints a heartbeat", HB.match(out) is not None and " OK: " in out, repr(out))

out, alert = run_watchdog(saturday, log_age_min=60 * 30)
check("off-hours dead trader prints CRITICAL", " CRITICAL: " in out and alert, repr(out))

print("\n== 6. vix_spread_matrix: date format, error logging, disabled ==")
calls = []


def fake_get(path):
    calls.append(path)
    if "/v2/options/contracts" in path:
        return {"option_contracts": [
            {"symbol": "A", "strike_price": 700.0},
            {"symbol": "B", "strike_price": 690.0},
            {"symbol": "C", "strike_price": 680.0},
        ]}
    return {}


snaps = {"A": {"greeks": {"delta": -0.30}}, "B": {"greeks": {"delta": -0.20}},
         "C": {"greeks": {"delta": -0.15}}}
orig_get, orig_snaps = vix._alpaca_get, vix._alpaca_get_snapshots
vix._alpaca_get = fake_get
vix._alpaca_get_snapshots = lambda syms: snaps
try:
    res = vix._pick_strikes(700.0, 22.0, True)
    q = [c for c in calls if "expiration_date=" in c]
    m = re.search(r"expiration_date=([^&]+)", q[0]) if q else None
    check("expiration_date is sent as YYYY-MM-DD",
          m is not None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", m.group(1)) is not None,
          f"{q}")
    if m:
        exp = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        check("the expiry is a Friday about 2 weeks out (anchored to today)",
              exp.weekday() == 4 and 13 <= (exp - _TODAY).days <= 21, f"{exp}")
    check("the contracts response dict is unwrapped and strikes are picked",
          res is not None and "short_strike" in res, f"{res}")
    calls.clear()
    vix._pick_strikes(700.0, 22.0, True, expiry_str="270115")
    check("a YYMMDD expiry passed in is converted to YYYY-MM-DD",
          any("expiration_date=2027-01-15" in c for c in calls), f"{calls}")
finally:
    vix._alpaca_get, vix._alpaca_get_snapshots = orig_get, orig_snaps


class Resp:
    def __init__(self, code, text):
        self.status_code, self.text = code, text

    def json(self):
        return {}


orig_requests_get = vix.requests.get
vix.requests.get = lambda *a, **k: Resp(422, '{"message":"invalid expiration_date"}')
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        out = vix._alpaca_get("/v2/options/contracts?expiration_date=bad")
finally:
    vix.requests.get = orig_requests_get
check("an API error returns None", out is None)
check("an API error is logged with its HTTP status", "HTTP 422" in buf.getvalue(), repr(buf.getvalue()))

cfg = yaml.safe_load(open(os.path.join(V2_DIR, "config.yaml")))
check("vix_spread_matrix is disabled in config",
      cfg["strategies"]["vix_spread_matrix"]["enabled"] is False)
from core.universe import load_universe
loaded = trader.load_strategies(cfg, load_universe(cfg))
names = [s.name for s in loaded]
check("the trader does not load vix_spread_matrix", "vix_spread_matrix" not in names, f"{names}")
check("rsi_stock is still loaded", "rsi_stock" in names, f"{names}")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)

