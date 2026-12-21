#!/usr/bin/env python3
"""Live trading - uses V2 ML model with BTC momentum signals"""
import argparse
import sys
import time

sys.path.insert(0, '/home/colton/.openclaw/workspace')
sys.path.insert(0, '/home/colton/.openclaw/workspace/kalshi')

from executor import (
    get_all_signals, get_ml_signal_v2, get_order_flow_signal,
    execute_trade, get_position, load_state, save_state, log_signal,
    get_fills, filled_order_ids, get_available_balance, compute_count,
    get_settlements, build_order_payload, _FILLS_COMPLETE, _SETTLE_COMPLETE,
    TARGET_DOLLAR
)
import json, re
from collections import defaultdict
import requests
from datetime import datetime
from zoneinfo import ZoneInfo

from trading.secret_config import get_kalshi_api_key, get_kalshi_key_path

API_KEY = get_kalshi_api_key()
KEY_PATH = get_kalshi_key_path()
STALE_ORDER_HOURS = 2  # a 15-min BTC market is dead well within this
LIVE_LOG = "/home/colton/.openclaw/workspace/kalshi/live_trades.json"
HISTORY_LOG = "/home/colton/.openclaw/workspace/kalshi/market_history.json"

# ─── Trading Hours Filter (revised 2026-11-13) ─────────────────────────────────
# Backtested over all 657 resolved trades (Mar-Nov 2026), timestamps read as
# naive system-local (CDT) — NOT re-converted from UTC.
#
# Per-hour P&L (all history) and the past-month verdict:
#   GOOD: 13h +$39.15 (97.1%) | 1h +$24.25 (97.0%) | 15h +$18.46 (92.6%)
#         14h +$17.11 (91.9%) | 2h +$16.20 (95.5%) | 4h +$13.56 (96.0%)
#         17h +$12.75 (94.1%) | 22h +$8.28 (87.5%) | 9h +$8.86 (79.7%)
#         20h +$1.29 (100%) | 12h +$4.58 (82.2%)
#   BAD:  18h -$15.75 (57.9%) | 23h -$5.15 (81.4%) | 10h -$4.42 (73.0%)
#         7h -$5.31 (71.4%) | 5h -$4.33 (78.6%) | 16h -$6.01 (75.0%)
#         3h -$0.56 (81.0%) | 6h -$0.22 (85.7%) | 0h +$1.49 (92.3%)
#
# Removed vs prior set: 3, 8, 10, 23. Hour 8 was marginal overall (+$5.98) but
# -$5.40 over the past month and 70% WR, so it goes too.
#
# Result on the trimmed set: 355 trades, 89.6% WR, +$164.49 total, +$0.463/trade,
# max drawdown -$14.45 (vs -$33.03 before). Past month: +$31.04 vs +$2.10.
GOOD_HOURS_CDT = {1, 2, 4, 9, 12, 13, 14, 15, 17, 20, 22}

# Good trading days (CDT) — revised 2026-11-13:
#   Mon=0, Tue=1, Wed=2, Thu=3, Fri=4. Sat=5 and Sun=6 remain excluded.
#   Wed was previously excluded but is profitable once the bad hours are gone
#   (all-history +$137.08 with Wed vs +$111.24 without, on the new hour set).
#   Monday is KEPT: its all-time damage came from hours 10/23, not Mondays
#   themselves — with the new hours Mon is +$21.56 all-history / +$3.49 past month.
GOOD_DAYS_CDT = {0, 1, 2, 3, 4}   # Mon=0, Tue=1, Wed=2, Thu=3, Fri=4

# ─── Entry Price Filter (Aug 2026) ─────────────────────────────────────────────
# The $0.90-$0.95 bucket is the ONLY negative-PnL bucket all-time (-$4.27 total).
# Hard cap: no YES entries above this price.
YES_ENTRY_CAP = 0.90

# ─── Position Sizing (display must match executor) ───────────────────────────
# SIZING SOURCE OF TRUTH: executor.TARGET_DOLLAR.
# execute_trade() computes count = max(1, round(TARGET_DOLLAR / price)), so the
# TRUE max loss per trade is price*count (~$4.00-$4.40 depending on rounding).
# This constant used to be 2.50 and was used ONLY for a display print — it did
# NOT size the actual order. Every log line therefore understated real
# per-trade risk by ~60%. Now imported from executor so display and real order
# can never disagree again.
MAX_LOSS_PER_TRADE = TARGET_DOLLAR  # keep in sync with executor (single source)
HIGH_CONF_THRESHOLD = 0.85   # V2 confidence >= this → price guard suspended
CONF_GATE = 0.68             # V2 confidence below this → no trade
PRICE_BAND_LOW  = 0.50       # Lower bound for moderate-confidence YES entries
NO_PRICE_MAX    = 0.50       # Upper bound for NO entries
MISPRICING_IGNORE = 0.40     # If |mispricing| > this → ignore price guard

# ─── Price-Aware Mispricing ───────────────────────────────────────────────────
# The market is MORE efficient at low prices (under $0.50), so we need a stronger
# mispricing signal to overcome it. We scale the required |mispricing| inversely
# with price: cheap contracts need bigger mispricings to overcome market efficiency.
#
# required |mispricing| = max(0.20, 0.20 / price)
#   $0.10 → 200%  (never fires, effectively enforces floor)
#   $0.20 → 100%  (strong override needed)
#   $0.40 →  50%  (moderate override needed)
#   $0.50 →  40%  (our minimum bar)
#   $0.80 →  25%  (moderate bar)
#   $1.00 →  20%  (our floor)
# ─────────────────────────────────────────────────────────────────────────────
def price_aware_mispricing_bar(price):
    """Return the minimum |mispricing| required at this price to override price guard."""
    return max(0.20, 0.20 / price)

PRICE_FLOOR = 0.50           # Hard floor: no entries below this price

# ─── Daily Loss Cap (2026-12-08) ─────────────────────────────────────────────
# Max realized loss for one Chicago day. Once the day's P&L (plus worst-case
# exposure on trades still settling) reaches this, no NEW entries that day.
#
# Backtest on the reconciled ledger (198 realized trades, 35 days):
#   uncapped   total -$67.67   maxDD -$76.74
#   cap $6     total -$44.13   maxDD -$53.21   <-- best on both
#   cap $4     total -$44.83   maxDD -$53.90
#   cap $8     total -$54.02   maxDD -$63.10
# The old TODO note ("probably skip") was computed against the phantom ledger
# that claimed +$144.66; on real settled data the cap helps on BOTH measures.
# $6 is chosen over $4: nearly the same edge, 15 fewer trades skipped.
DAILY_LOSS_CAP = 6.00


def daily_pnl_state():
    """Today's (Chicago) realized P&L and worst-case pending exposure.

    Ledger timestamps are naive system-local, and the container's local time is
    America/Chicago, so the leading date string IS the CT trading day. No
    timezone conversion is applied -- converting these would shift every
    trade across the day boundary (see the log-timestamp-timezone lesson).
    """
    log = load_log()
    today = datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d")
    realized = 0.0
    pending = 0.0
    for t in log["trades"]:
        if not str(t.get("timestamp", "")).startswith(today):
            continue
        pnl = t.get("pnl")
        if pnl is not None:
            realized += float(pnl)
        elif t.get("filled"):
            # Filled but not settled yet: assume the worst case, it is money
            # already committed.
            pending += float(t.get("position_cost") or t.get("max_loss") or 0.0)
    return realized, pending


def daily_loss_cap_hit():
    """True when today's loss has reached the cap. Returns (hit, realized, pending)."""
    realized, pending = daily_pnl_state()
    worst_case = realized - pending
    return worst_case <= -DAILY_LOSS_CAP, realized, pending
# ─────────────────────────────────────────────────────────────────────────────

def load_history():
    try:
        with open(HISTORY_LOG) as f:
            return json.load(f)
    except:
        return {"snapshots": [], "resolved": {}}

def save_history(h):
    with open(HISTORY_LOG, "w") as f:
        json.dump(h, f, indent=2)

def log_market_snapshot(ticker, signals, traded=False):
    """Log a market snapshot for training + history. Includes all orderbook features."""
    h = load_history()
    for s in h["snapshots"]:
        if s.get("ticker") == ticker:
            return  # One snapshot per ticker

    snapshot = {
        "timestamp": datetime.now().isoformat(),
        "ticker": ticker,
        "fair_prob": signals.get("fair", 0.5),
        "kalshi_prob": signals.get("kalshi", 0.5),
        "mispricing": signals.get("mispricing", 0),
        "momentum_15min": signals.get("momentum_15min", 0),
        "momentum_45min": signals.get("momentum_45min", 0),
        "ml_direction_v1": signals.get("ml_direction", None),
        "ml_confidence_v1": signals.get("ml_confidence", 0),
        "tte_minutes": signals.get("tte_minutes", 15),
        "traded": traded,
        # Orderbook features (enrichment for future ML retrain)
        "kraken_ofi": signals.get("kraken_ofi", 0),
        "kraken_depth_ratio": signals.get("kraken_depth_ratio", 1.0),
        "kalshi_yes_spread": signals.get("kalshi_yes_spread", 0),
        "kalshi_yes_depth_ratio": signals.get("kalshi_yes_depth_ratio", 1.0),
        "yes_bid": signals.get("yes_bid"),
        "yes_ask": signals.get("yes_ask"),
    }
    h["snapshots"].append(snapshot)
    save_history(h)

def check_market_resolutions():
    """Check ALL markets for settlement and update market history."""
    h = load_history()

    try:
        r = requests.get(
            "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC15M&limit=200",
            headers={"apikey": API_KEY}, timeout=10
        )
        markets = r.json().get("markets", [])
    except Exception as e:
        print(f"Error fetching markets for history: {e}")
        return

    finalized = {m['ticker']: m for m in markets if m['status'] == 'finalized'}

    updated = 0
    for ticker, m in finalized.items():
        result = m.get("result", "")
        if ticker in h["resolved"]:
            continue

        for s in h["snapshots"]:
            if s.get("ticker") == ticker and "result" not in s:
                s["result"] = result
                s["resolved_at"] = datetime.now().isoformat()
                updated += 1

        h["resolved"][ticker] = result
        save_history(h)
        updated += 1

    if updated:
        print(f"[Market History] Resolved {updated} snapshots")


def load_log():
    try:
        with open(LIVE_LOG) as f:
            return json.load(f)
    except:
        return {"trades": []}

def save_log(log):
    with open(LIVE_LOG, "w") as f:
        json.dump(log, f, indent=2)

def _order_id_of(trade):
    """Pull the Kalshi order_id back out of the stored order response."""
    resp = trade.get("response")
    if not resp:
        return None
    if not isinstance(resp, str):
        try:
            resp = json.dumps(resp)
        except Exception:
            return None
    try:
        data = json.loads(resp)
    except Exception:
        m = re.search(r'"order_id"\s*:\s*"([^"]+)"', resp)
        return m.group(1) if m else None
    return data.get("order_id")


def _market_expired(trade):
    """True when the trade's market can no longer fill.

    A GTC order can sit unfilled and fill minutes later. Concluding "no fill"
    while the market is still open would permanently erase a real position.
    A KXBTC15M market is a 15-minute contract, so anything older than
    STALE_ORDER_HOURS is long dead; newer trades stay unresolved until the
    market settles.
    """
    ts = trade.get("timestamp")
    if not ts:
        return True
    try:
        age = (datetime.now() - datetime.fromisoformat(ts)).total_seconds() / 3600.0
    except Exception:
        return True
    return age >= STALE_ORDER_HOURS


def resolve_trades():
    """Resolve trades against Kalshi settlement records.

    A settlement is the authoritative realized record for a market: it holds
    the market result, the cost basis, and the fee actually paid. Two rules
    that were previously wrong:

      1. An order accepted by the API is NOT necessarily a trade. A GTC order
         can report fill_count 0.00 at placement and never fill. Assigning it
         win/loss P&L inflates the ledger with phantom results.
      2. Deriving P&L from the fill price alone misses fees. Settlement P&L
         is used directly, so the ledger ties to Kalshi exactly.
    """
    log = load_log()

    try:
        fills = get_fills()
        settlements = get_settlements()
    except Exception as e:
        print(f"Error fetching fills/settlements: {e}")
        return

    if not settlements:
        return

    # A TRUNCATED fetch (HTTP 429 mid-pagination) is not evidence that an
    # order never filled. Concluding "no fill" from a partial fills list
    # would wipe real P&L, so only settle rows when the fetch was complete.
    fills_complete = _FILLS_COMPLETE.get("v", True)
    if not fills_complete:
        print("[WARN] fills fetch incomplete; deferring no-fill conclusions")

    # Fill truth: an order with no fill is not a trade.
    fills_by_order = defaultdict(list)
    for f in fills:
        if f.get("order_id"):
            fills_by_order[f["order_id"]].append(f)

    # Per-fill leg economics. A NO fill is paid at no_price_dollars.
    def leg_of(fl):
        return (fl[0].get("outcome_side") or "").lower()

    def price_of(x, leg):
        return float(x.get("no_price_dollars", 0) or 0) if leg == "no" \
               else float(x.get("yes_price_dollars", 0) or 0)

    # Enrich rows with fill economics (kept on the row so allocation works).
    for trade in log["trades"]:
        oid = _order_id_of(trade)
        fl = fills_by_order.get(oid) if oid else None
        if not fl:
            continue
        leg = leg_of(fl)
        count = sum(float(x.get("count_fp", 0) or 0) for x in fl)
        notional = sum(float(x.get("count_fp", 0) or 0) * price_of(x, leg) for x in fl)
        trade["filled"] = True
        trade["leg"] = leg
        trade["count"] = count
        trade["filled_notional"] = round(notional, 6)
        if count:
            trade["entry_price"] = round(notional / count, 6)

    # Group filled rows per market so duplicate rows share one settlement.
    filled = defaultdict(list)
    for trade in log["trades"]:
        if trade.get("filled"):
            filled[trade["ticker"]].append(trade)

    updated = 0
    no_fill = 0
    for trade in log["trades"]:
        if trade.get("resolved"):
            continue

        ticker = trade["ticker"]
        oid = _order_id_of(trade)

        if not trade.get("filled"):
            # No fill evidence so far. If the market is still live the order
            # may still fill, so leave it unresolved rather than erasing it.
            if not _market_expired(trade) and ticker not in settlements:
                continue
            if not fills_complete and ticker not in settlements:
                # Cannot prove this never filled -- the fills list may be
                # truncated. Leave it alone rather than erase real P&L.
                continue
            trade["result"] = "no_fill"
            trade["won"] = None
            trade["pnl"] = 0.0
            trade["resolved"] = True
            trade["resolved_at"] = datetime.now().isoformat()
            no_fill += 1
            continue

        st = settlements.get(ticker)
        if not st:
            continue  # market has not settled yet

        rows = filled.get(ticker, [trade])
        total_notional = sum((t.get("filled_notional") or 0) for t in rows)
        if len(rows) > 1 and total_notional > 0:
            share = (trade.get("filled_notional") or 0) / total_notional
        else:
            share = 1.0
        pnl = st["pnl"] * share

        trade["result"] = st["result"]
        trade["won"] = (trade.get("leg") == st["result"])
        trade["pnl"] = round(pnl, 6)
        trade["resolved"] = True
        trade["resolved_at"] = datetime.now().isoformat()

        _update_training_log_outcome(ticker, st["result"], trade["won"])
        updated += 1

    if updated or no_fill:
        print(f"Resolved {updated} trades ({no_fill} marked no-fill)")
        save_log(log)


def _update_training_log_outcome(ticker, result, won):
    """Update ALL matching signal entries in ml_training_log.json with outcome."""
    try:
        with open("/home/colton/.openclaw/workspace/kalshi/ml_training_log.json") as f:
            log = json.load(f)

        matched = 0
        for entry in reversed(log.get("signals", [])):
            if entry.get("ticker") == ticker and "result" not in entry:
                entry["result"] = result
                entry["won"] = won
                entry["resolved_at"] = datetime.now().isoformat()
                matched += 1

        if matched:
            with open("/home/colton/.openclaw/workspace/kalshi/ml_training_log.json", "w") as f:
                json.dump(log, f, indent=2)
            print(f"[Training log] Updated {matched} entries for {ticker} → {result}")
    except Exception as e:
        print(f"Training log update error: {e}")


# ─── Entry Decision Logic (replaces hard 50-70¢ guard) ───────────────────────

def get_entry_decision(signals, ml_direction, ml_confidence):
    """
    Returns (trade: bool, reason: str, direction: str or None)

    Changes Aug 2026:
    - Added trading hours filter (GOOD_HOURS_CDT): only trade 08-10, 12, 18, 20-23 CDT.
      Hours 00-07, 11, 13, 17 are blocked — all-time loss-making windows.
    - Added day-of-week filter (GOOD_DAYS_CDT): block Sunday (53.8% win, -$20 PnL all-time).
    - YES_ENTRY_CAP ($0.90) replaces old PRICE_BAND_HIGH=0.95.
      The $0.90-$0.95 bucket is the ONLY negative-PnL bucket across all history.
    - price_aware_mispricing_bar() and CONF_GATE unchanged from Jul 26.
    """
    price = signals['kalshi']
    mispricing = signals['mispricing']
    abs_mis = abs(mispricing)
    cdt_tz = ZoneInfo("America/Chicago")
    now = datetime.now(cdt_tz)
    cdt_hour = now.hour
    cdt_dow = now.weekday()          # Mon=0 ... Sun=6

    # ── Tier 0a: Time filter ─────────────────────────────────────────────────
    if cdt_hour not in GOOD_HOURS_CDT:
        return False, f"No trade: CDT hour {cdt_hour:02d} not in good hours {sorted(GOOD_HOURS_CDT)}", None

    # ── Tier 0b: Day-of-week filter ──────────────────────────────────────────
    if cdt_dow not in GOOD_DAYS_CDT:
        day_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
        return False, f"No trade: {day_names[cdt_dow]} not in good days {sorted(day_names[d] for d in GOOD_DAYS_CDT)}", None

    # ── Tier 0c: Price floor — no entries below $0.50 ────────────────────────
    if price < PRICE_FLOOR:
        return False, f"No trade: price ${price:.3f} below ${PRICE_FLOOR} floor", None

    # ── Tier 1: V2 gate — no signal below 68% confidence ─────────────────────
    if ml_direction is None or ml_confidence < CONF_GATE:
        return False, f"No trade: V2 conf {ml_confidence:.0%} below {CONF_GATE:.0%} gate", None

    # ── Tier 2: High confidence (>= 85%) — price guard mostly suspended ──────
    if ml_confidence >= HIGH_CONF_THRESHOLD:
        if ml_direction == "YES":
            # Reject $1.00 outright — invalid API price AND zero win potential
            if price >= 1.00:
                return False, f"No trade: price ${price:.3f} >= $1.00 (invalid/zero upside)", None
            # YES_ENTRY_CAP: $0.90 hard cap — $0.90-$0.95 bucket is the ONLY
            # negative-PnL bucket across all history.
            if price > YES_ENTRY_CAP:
                return False, f"No trade: YES price ${price:.3f} above ${YES_ENTRY_CAP} cap", None
            return True, f"TRADE YES (high conf {ml_confidence:.0%}, guard suspended)", "yes"
        else:  # NO
            if price > NO_PRICE_MAX:
                return False, f"No trade: NO price ${price:.3f} above ${NO_PRICE_MAX} cap", None
            return True, f"TRADE NO (high conf {ml_confidence:.0%}, guard suspended)", "no"

    # ── Tier 3: Moderate confidence (68-85%) — price band enforced ────────────
    required_mis = price_aware_mispricing_bar(price)

    if ml_direction == "YES":
        # $1.00 outright: winning pays $0.00 — zero upside, full downside.
        if price >= 1.00:
            return False, f"No trade: YES price ${price:.3f} >= $1.00 (invalid/zero upside)", None
        # YES_ENTRY_CAP is a HARD cap on every path, including the mispricing
        # override. Previously the override bypassed it, letting $0.95-$1.00
        # contracts in — 65 trades, 96.9% WR, still -$1.66 net. Enforcing the cap
        # here is worth +$7.34 all-history, avg/trade +$0.463 -> +$0.560.
        if price > YES_ENTRY_CAP:
            return False, f"No trade: YES price ${price:.3f} above ${YES_ENTRY_CAP} cap", None
        # Large mispricing override: bypasses price band check
        if abs_mis >= MISPRICING_IGNORE:
            return True, f"TRADE YES (|mispricing| {abs_mis:.0%} >= {MISPRICING_IGNORE:.0%}, override)", "yes"
        # Price-aware mispricing bar: at $0.50 need 40%+, at $0.80 need 25%+
        if abs_mis < required_mis:
            return False, f"No trade: |mispricing| {abs_mis:.1%} < required {required_mis:.1%} for price ${price:.3f}", None
        if not (PRICE_BAND_LOW < price < YES_ENTRY_CAP):
            return False, f"No trade: YES price ${price:.3f} outside ${PRICE_BAND_LOW}-${YES_ENTRY_CAP}", None
        return True, f"TRADE YES (conf {ml_confidence:.0%}, |mis| {abs_mis:.1%} >= {required_mis:.1%})", "yes"

    else:  # NO
        # Same hard cap on the override path — a $1.00 NO pays $0.00 if right.
        if price > NO_PRICE_MAX:
            return False, f"No trade: NO price ${price:.3f} above ${NO_PRICE_MAX} cap", None
        if abs_mis >= MISPRICING_IGNORE:
            return True, f"TRADE NO (|mispricing| {abs_mis:.0%} >= {MISPRICING_IGNORE:.0%}, override)", "no"
        return True, f"TRADE NO (conf {ml_confidence:.0%}, price OK)", "no"


def compute_contract_count(price, max_loss=MAX_LOSS_PER_TRADE):
    """Size contracts so max loss per trade <= max_loss, regardless of entry price."""
    return max(1, round(max_loss / price))


# ─── Order-Submission Safety Boundary ─────────────────────────────────────────
_LOG_ONLY_ACTIVE = False


def _submit_order_guarded(ticker, direction, price, price_ranges=None,
                          yes_bid=None, yes_ask=None, payload=None,
                          log_only=False):
    """Hard safety guard at the order-submission boundary.

    In --log-only mode, this refuses to call execute_trade under any
    circumstance, even if every upstream filter passed.
    """
    if log_only or _LOG_ONLY_ACTIVE:
        raise RuntimeError(
            "Safety guard blocked order submission: live_trader is running in --log-only mode"
        )
    return execute_trade(
        ticker, direction, price, price_ranges, yes_bid, yes_ask, payload=payload
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Kalshi KXBTC15M trader (supports --log-only to collect signals without trading)"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle and exit (default behavior; kept for cron compatibility)",
    )
    parser.add_argument(
        "--log-only",
        action="store_true",
        help="Fetch markets/orderbook and log signals + history, but NEVER submit orders",
    )
    return parser.parse_args(argv)


# ─── Main Trading Loop ────────────────────────────────────────────────────────

def main(argv=None, log_only=None):
    global _LOG_ONLY_ACTIVE
    if log_only is None:
        args = parse_args(argv)
        log_only = bool(args.log_only)
    else:
        log_only = bool(log_only)

    _LOG_ONLY_ACTIVE = log_only
    mode_banner = "LOG-ONLY (NO ORDERS)" if log_only else "LIVE TRADING"
    print(f"=== {mode_banner} === {datetime.now().strftime('%H:%M')}")

    resolve_trades()
    check_market_resolutions()

    if not log_only:
        # ── Daily loss cap ──────────────────────────────────────────────────
        hit, realized, pending = daily_loss_cap_hit()
        if hit:
            print(f"[CAP] Daily loss cap hit: realized ${realized:+.2f}, pending ${pending:.2f} "
                  f"-> no new entries today (cap -${DAILY_LOSS_CAP:.2f})")
            return

        # Check for stale position cleanup
        position = get_position()
        if position and position.get("ticker"):
            stored_ticker = position['ticker']
            import re
            m = re.search(r'-(\d{2})(\w{3})(\d{2})', stored_ticker)
            if m:
                yy, mon, dd = m.group(1), m.group(2), m.group(3)
                months = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
                try:
                    stored_dt = datetime(int("20"+yy), months[mon.upper()], int(dd))
                    if stored_dt.date() < datetime.now().date():
                        print(f"Stale position from {stored_ticker} ({stored_dt.date()}), clearing")
                        save_state({"last_market": None, "entry_price": None, "position": None, "entry_time": None})
                        position = None
                    else:
                        print(f"Already in position: {stored_ticker}")
                        return
                except:
                    pass
            if position and position.get("ticker"):
                return

    # Get all signals
    signals = get_all_signals()
    ml_direction, ml_confidence = get_ml_signal_v2(signals)

    # Display
    print(f"Ticker: {signals['ticker']}")
    print(f"Fair: {signals['fair']:.1%} | Kalshi: {signals['kalshi']:.1%} | Mispricing: {signals['mispricing']:+.1%}")
    print(f"V1 ML: {signals['ml_direction']} {signals['ml_confidence']:.0%}")
    print(f"V2 ML: {ml_direction} {ml_confidence:.0%}" if ml_direction else "V2: No signal")
    print(f"Momentum: 15min={signals['momentum_15min']:+.3f}, 45min={signals['momentum_45min']:+.3f}")

    # OFI display
    ofi = signals.get("kraken_ofi", 0)
    depth = signals.get("kalshi_yes_depth_ratio", 1.0)
    spread = signals.get("kalshi_yes_spread", 0.0)
    print(f"Order book: Kraken OFI={ofi:+.2f}, Kalshi depth ratio={depth:.2f}, YES spread=${spread:.4f}")

    # Log snapshot (always — for training data)
    log_market_snapshot(signals['ticker'], signals, traded=False)

    # Entry decision
    trade, reason, direction = get_entry_decision(signals, ml_direction, ml_confidence)
    print(f"Decision: {reason}")

    if log_only:
        print(f"[LOG-ONLY] Signal & orderbook logged for {signals['ticker']} "
              f"(yes_bid=${signals.get('yes_bid', 0):.4f}, yes_ask=${signals.get('yes_ask', 0):.4f}, "
              f"spread=${spread:.4f}); order placement skipped.")
        return

    if not trade or direction is None:
        return

    # Build the order payload ONCE and use it for both the display and the
    # order. The old code computed count for the display with round() against
    # the $4.00 target, then execute_trade recomputed it with floor() against
    # the shard balance -- so the log showed more contracts than were sent.
    price = signals['kalshi']
    payload, count, exec_price = build_order_payload(
        signals['ticker'], direction, price,
        signals.get('price_ranges'), signals.get('yes_bid'), signals.get('yes_ask'))
    if payload is None:
        print(f"[SKIP] cannot size a trade at ${price:.3f} within the available budget")
        return
    max_loss_actual = exec_price * count
    win_potential = (1.0 - exec_price) * count

    print(f"=== TRADE SIGNAL ===")
    print(f"Direction: {direction.upper()} | Signal mid ${price:.3f} -> order ${exec_price:.4f}")
    print(f"Contracts: {count} | Max loss: ${max_loss_actual:.2f} | Win potential: ${win_potential:.2f}")
    print(f"Confidence: {ml_confidence:.0%} | Fair: {signals['fair']:.1%}")

    # Execute (via hard safety guard)
    status, resp, count = _submit_order_guarded(
        signals['ticker'], direction, price,
        signals.get('price_ranges'),
        signals.get('yes_bid'), signals.get('yes_ask'),
        payload=payload, log_only=log_only)
    position_cost = exec_price * count

    print(f"Status: {status}")
    print(f"Cost: {count} @ ${price:.3f} = ${position_cost:.2f}")
    print(f"Response: {resp[:200] if resp else 'None'}")

    if status == 201:
        log_market_snapshot(signals['ticker'], signals, traded=True)

        log = load_log()
        log["trades"].append({
            "timestamp": datetime.now().isoformat(),
            "ticker": signals['ticker'],
            "direction": ml_direction,
            # entry_price is the price we actually paid (crossing price),
            # not the mid the signal was computed from.
            "entry_price": exec_price,
            "signal_mid": price,
            "count": count,
            "position_cost": position_cost,
            "max_loss": max_loss_actual,
            "fair_prob": signals['fair'],
            "kalshi_prob": signals['kalshi'],
            "mispricing": signals['mispricing'],
            "momentum_15min": signals['momentum_15min'],
            "momentum_45min": signals['momentum_45min'],
            "ml_confidence_v2": ml_confidence,
            "kraken_ofi": signals.get("kraken_ofi", 0),
            "kalshi_yes_depth_ratio": signals.get("kalshi_yes_depth_ratio", 1.0),
            "status": status,
            "response": resp[:200] if resp else None
        })
        save_log(log)

        save_state({
            "last_market": signals['ticker'],
            "entry_price": price,
            "position": direction,
            "entry_time": time.time()
        })

        print(f"Trade logged: {ml_direction} at ${price:.3f}, {count} contracts")
    else:
        print("Trade FAILED - check response")


if __name__ == "__main__":
    main()
