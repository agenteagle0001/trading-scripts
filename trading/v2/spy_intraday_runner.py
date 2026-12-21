#!/usr/bin/env python3
"""SPY intraday mean-reversion fast-tick runner.

Called by cron every 5 minutes during market hours (Mon-Fri 8:00-15:55 CT).
Fetches latest 5-min bars, computes RSI(14), enters/exits via the v2 broker.

State persists in /tmp/spy_intraday_state.json across cron invocations.
Logs to /tmp/spy_intraday.log (set by cron's >> redirect).
"""
import json
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.broker import Broker
from core.session import (
    CENTRAL, eod_exit_time, in_session, session_window,
)
from strategies.spy_intraday_meanrev import (
    IntradayState, SpyIntradayMeanRev, compute_rsi,
)

STATE_FILE = Path("/tmp/spy_intraday_state.json")
LOG_PREFIX = "[intraday]"

# Error deduplication: suppress repeated identical errors for 5 min
_ERROR_DEDUPE_SECONDS = 300
_last_error_key: str = ""
_last_error_time = datetime.min.replace(tzinfo=CENTRAL)


def log(msg: str) -> None:
    ts = datetime.now(CENTRAL).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{LOG_PREFIX} {ts} {msg}", flush=True)


def log_error_once(key: str, msg: str) -> None:
    """Log an error, but suppress duplicates with the same key for _ERROR_DEDUPE_SECONDS."""
    global _last_error_key, _last_error_time
    now = datetime.now(CENTRAL)
    if key == _last_error_key and (now - _last_error_time).total_seconds() < _ERROR_DEDUPE_SECONDS:
        return
    _last_error_key = key
    _last_error_time = now
    log(msg)


def load_state() -> IntradayState:
    if not STATE_FILE.exists():
        return IntradayState()
    try:
        return IntradayState.from_dict(json.loads(STATE_FILE.read_text()))
    except Exception as e:
        log(f"  WARN: could not load state, starting fresh: {e}")
        return IntradayState()


def save_state(state: IntradayState) -> None:
    STATE_FILE.write_text(json.dumps(state.to_dict(), indent=2, default=str))


def is_market_hours(now: datetime, open_dt: datetime, close_dt: datetime) -> bool:
    """True while the regular session is running.

    Hours come from the broker's calendar, not a hardcoded clock: the close is
    4pm ET on a normal day but 1pm ET the day after Thanksgiving.
    """
    return in_session(now, open_dt, close_dt)


def fetch_5min_bars(broker: Broker, symbol: str = "SPY", n_bars: int = 100) -> pd.Series:
    """Fetch the most recent n_bars 5-min closing prices for symbol.

    Alpaca's `limit` returns the OLDEST N bars of the available window, not
    the newest: with limit=100 the series starts at the session's first bar,
    so once the day has more than N bars the RSI window stops advancing and
    the signal freezes. Request a full day and keep the tail.
    """
    try:
        bars = broker.get_stock_bars(
            symbol=symbol,
            timeframe="5Min",
            limit=800,
        )
        if not bars:
            return pd.Series(dtype=float)
        df = pd.DataFrame(bars)
        df["t"] = pd.to_datetime(df["t"], utc=True)
        df = df.set_index("t").sort_index()
        return df["c"].astype(float).tail(n_bars)
    except Exception as e:
        log(f"  ERROR fetching bars: {e}")
        return pd.Series(dtype=float)


def fetch_current_price(broker: Broker, symbol: str = "SPY") -> Optional[float]:
    """Get latest trade price from Alpaca."""
    try:
        data = broker.get_latest_trade(symbol)
        trade = data.get("trade", {})
        return float(trade.get("p", 0)) or None
    except Exception as e:
        log(f"  ERROR fetching latest price: {e}")
        return None


def fetch_snapshot(broker: Broker, symbol: str = "SPY") -> Optional[dict]:
    """Get latest snapshot from data base."""
    try:
        return broker.get_stock_snapshot(symbol)
    except Exception as e:
        log(f"  ERROR fetching snapshot: {e}")
        return None


def working_orders(broker: Broker, symbol: str = "SPY") -> list:
    """Working (open) orders at the broker for `symbol`.

    A pending order is not a position, so the state file cannot see it. The
    runner has no other record of it, which means an exit that is ACCEPTED
    but not yet filled is invisible: the state is cleared, the next tick's
    reconcile re-adopts the position from the broker, and the exit fires a
    second time. If the first order then fills, the position is sold twice
    and the account goes SHORT.

    The EOD exit is the sharpest case. It sits in a narrow window right
    before the close, where a market order is most likely to sit unfilled,
    and the window is walked by several ticks.

    The trader has had this guard since 2026-11-26 (a DIS order sat
    'accepted' unfilled and the next tick bought the symbol a second
    time); the intraday runner never got one.
    """
    try:
        return [o for o in broker.get_orders(status="open") if o.get("symbol") == symbol]
    except Exception as e:
        log(f"  WARN: could not fetch open orders ({e}) — pending-order check skipped")
        return []


def reconcile_state_with_broker(broker: Broker, state: IntradayState) -> IntradayState:
    """Sync local state with the actual broker position.

    The intraday runner's state file can drift from the broker: quantity
    rounding on entries, partial fills, or a missed exit. Without this
    reconciliation an orphaned broker position gets NO exit logic at all
    — no target, no stop, no EOD close. It just sits there.

    If the broker holds SPY but local state says flat, adopt the position
    so normal exit management resumes. If the broker is flat but local
    state says open, clear the stale state.
    """
    try:
        positions = broker.get_positions()
    except Exception as e:
        log(f"  WARN: broker reconciliation failed: {e}")
        return state

    spy_pos = next((p for p in positions if p.get("symbol") == "SPY"), None)
    broker_qty = float(spy_pos["qty"]) if spy_pos else 0.0
    broker_entry = float(spy_pos.get("avg_entry_price", 0) or 0) if spy_pos else 0.0

    # Broker is flat
    if abs(broker_qty) < 0.01:
        if state.side is not None:
            log(f"  RECONCILE: broker flat but state says {state.side} qty={state.qty} — clearing")
            state.side = None
            state.qty = 0.0
            state.entry_price = 0.0
            state.peak_price = 0.0
            state.trough_price = 0.0
        return state

    # Broker holds SPY — adopt if local state doesn't know about it
    if state.side is None or abs(state.qty - abs(broker_qty)) > 0.005:
        log(f"  RECONCILE: adopting broker SPY qty={broker_qty} entry=${broker_entry:.2f} "
            f"(state was side={state.side} qty={state.qty})")
        state.side = "long" if broker_qty > 0 else "short"
        state.qty = abs(broker_qty)
        state.entry_price = broker_entry
        state.entry_time = state.entry_time or datetime.now(CENTRAL).isoformat()
        if state.peak_price <= 0:
            state.peak_price = broker_entry
        if state.trough_price <= 0:
            state.trough_price = broker_entry
    return state


def run_tick(broker: Broker, strategy: SpyIntradayMeanRev, now: datetime = None) -> None:
    """Single tick: decide whether to enter, exit, or hold.

    `now` is injectable so tests can pin the clock. The EOD exit only fires
    after close minus EOD_BUFFER_MINUTES, so a test that reads the wall clock
    exercises that path for only part of the day and passes vacuously the
    rest of the time — a green test that is not testing anything.
    """
    now = now if now is not None else datetime.now(CENTRAL)
    today = now.date().isoformat()

    state = load_state()

    # Roll state on new day
    if state.date != today:
        if state.side is not None:
            log(f"  WARN: rolled day with open {state.side} position; will force close")
        state = IntradayState(date=today)

    # Sync with broker so orphaned positions always have exit logic
    state = reconcile_state_with_broker(broker, state)

    # Session hours come from the broker's calendar, so half days (1pm ET the
    # day after Thanksgiving) and holidays are handled correctly. A fixed
    # clock cannot know the close moved.
    try:
        window = session_window(broker, now)
    except Exception as e:
        # Calendar unreachable: fail closed. Not trading is the safe direction,
        # and an order into a market whose hours we cannot verify is exactly
        # the failure this gate exists to prevent.
        log(f"  ERROR: could not read market calendar ({e}) — skipping tick")
        save_state(state)
        return
    if window is None:
        log("  market closed today (calendar), skipping")
        save_state(state)
        return
    open_dt, close_dt = window

    if not is_market_hours(now, open_dt, close_dt):
        # Off-hours: silent (saves log volume)
        save_state(state)
        return

    # Fetch market data
    bars = fetch_5min_bars(broker, "SPY", n_bars=100)
    if bars.empty or len(bars) < strategy.rsi_period + 2:
        log_error_once("not_enough_bars", f"not enough bars yet ({len(bars)}), skipping")
        save_state(state)
        return

    rsi_series = compute_rsi(bars, strategy.rsi_period)
    last_rsi = float(rsi_series.iloc[-1])
    last_close = float(bars.iloc[-1])
    if pd.isna(last_rsi) or last_rsi != last_rsi:  # NaN check
        log("  RSI not yet valid, skipping")
        save_state(state)
        return

    # Update equity
    try:
        acct = broker.get_account()
        state.current_equity = float(acct.get("equity", 0) or 0)
    except Exception as e:
        log(f"  WARN: could not fetch account: {e}")

    # Any working order for SPY blocks a NEW order for the same symbol.
    # Fetched once per tick, after the cheap gates, before any order decision.
    working = working_orders(broker)

    # ── EOD exit ──
    # Flatten before the close, using the calendar's close time.
    if state.side and now >= eod_exit_time(close_dt):
        if working:
            log(f"  EOD exit: a working order for SPY is already in flight "
                f"({len(working)}) — waiting for it to fill")
            save_state(state)
            return
        log(f"  EOD exit: closing {state.side} {state.qty} @ ~{last_close}")
        try:
            order = broker.submit_order(__import__("core.broker", fromlist=["Order"]).Order(
                symbol="SPY", qty=state.qty,
                side="sell" if state.side == "long" else "buy",
                type="market", time_in_force="day",
            ))
            log(f"  EOD order result: {order}")
            if "id" not in order or order.get("error"):
                # The exit did not go through. Keep the position so the next
                # tick retries instead of pretending we are flat.
                log(f"  EOD exit FAILED: {order}")
                save_state(state)
                return
        except Exception as e:
            log(f"  ERROR submitting EOD order: {e}")
            save_state(state)
            return
        # Book the realized P&L so the 1% daily loss cap sees EOD exits.
        # Before this, the EOD path cleared the position without touching
        # realized_pnl_today, so a losing close at the bell never counted
        # against the cap. The price is the last 5-min close (a mark, the
        # same basis the regular exits use); the fill is not known yet.
        if state.entry_price > 0 and state.qty:
            direction = 1 if state.side == "long" else -1
            eod_pnl = (last_close - state.entry_price) * state.qty * direction
            state.realized_pnl_today += eod_pnl
            log(f"  EOD realized P&L {eod_pnl:+.2f} "
                f"(today {state.realized_pnl_today:+.2f})")
        state.side = None
        state.qty = 0.0
        state.entry_price = 0.0
        state.peak_price = 0.0
        state.trough_price = 0.0
        save_state(state)
        return

    # ── Manage open position ──
    if state.side:
        # Use snapshot for current price (more reliable + gives daily bar)
        snap = fetch_snapshot(broker, "SPY") or {}
        latest_trade = snap.get("latestTrade", {}) or {}
        current_price = float(latest_trade.get("p", 0)) or last_close
        pl_pct = (current_price / state.entry_price - 1) * (1 if state.side == "long" else -1)
        # Track peak / trough for monitoring
        if state.side == "long":
            state.peak_price = max(state.peak_price, current_price)
        else:
            state.trough_price = min(state.trough_price, current_price)

        exit_reason = None
        if pl_pct >= strategy.target_pct:
            exit_reason = f"target_{strategy.target_pct:.2%}"
        elif pl_pct <= -strategy.stop_pct:
            exit_reason = f"stop_{strategy.stop_pct:.2%}"
        elif state.side == "long" and last_rsi >= 50:
            exit_reason = "rsi_reverted_50"
        elif state.side == "short" and last_rsi <= 50:
            exit_reason = "rsi_reverted_50"

        if exit_reason:
            if working:
                log(f"  EXIT {state.side} qty={state.qty} reason={exit_reason}: a working "
                    f"order for SPY is already in flight ({len(working)}) — waiting for it to fill")
                save_state(state)
                return
            log(f"  EXIT {state.side} qty={state.qty} entry={state.entry_price:.2f} "
                f"now={current_price:.2f} pl={pl_pct:+.2%} reason={exit_reason}")
            try:
                from core.broker import Order
                order = broker.submit_order(Order(
                    symbol="SPY", qty=state.qty,
                    side="sell" if state.side == "long" else "buy",
                    type="market", time_in_force="day",
                ))
                log(f"  exit order: {order}")
            except Exception as e:
                log(f"  ERROR submitting exit order: {e}")
            else:
                if "id" not in order or order.get("error"):
                    # Exit rejected. Keep the position so the next tick retries
                    # instead of tracking a position the broker never closed.
                    log(f"  exit FAILED: {order}")
                    save_state(state)
                    return
                state.realized_pnl_today += pl_pct * state.entry_price * state.qty
            state.side = None
            state.qty = 0.0
            state.entry_price = 0.0
            state.peak_price = 0.0
            state.trough_price = 0.0
        # Silent when holding (no log on no-action ticks)
        save_state(state)
        return

    # ── Look for new entry ──
    # Skip first 15 min of the session (calendar open, not a fixed clock)
    if (now - open_dt).total_seconds() < strategy.no_entry_first_min * 60:
        # Skip first 15 min (silent)
        save_state(state)
        return

    # Daily loss cap
    if state.current_equity > 0 and state.realized_pnl_today <= -state.current_equity * strategy.max_daily_loss_pct:
        log_error_once("daily_loss_cap", f"daily loss cap hit ({state.realized_pnl_today:.2f}), no entry")
        save_state(state)
        return

    entry_side = None
    if last_rsi < strategy.oversold:
        entry_side = "long"
    elif last_rsi > strategy.overbought:
        entry_side = "short"
    else:
        # No signal: silent (saves log volume)
        save_state(state)
        return

    # Position size
    snap = fetch_snapshot(broker, "SPY") or {}
    latest_trade = snap.get("latestTrade", {}) or {}
    current_price = float(latest_trade.get("p", 0)) or last_close
    if state.current_equity <= 0 or current_price <= 0:
        log("  no equity or price, skipping entry")
        save_state(state)
        return

    notional = state.current_equity * strategy.position_pct
    # Shorts must be whole shares: Alpaca rejects fractional short sales
    # (HTTP 422), which is why 59 short entries were refused and retried
    # every 5 minutes. Floor, so the order never exceeds the sized notional.
    # Longs stay fractional (Alpaca accepts fractional buys; the open long
    # on 2026-12-21 is 1.66 shares), so long sizing is unchanged.
    if entry_side == "short":
        qty = int(notional // current_price)
        if qty < 1:
            log(f"  short size rounds to {qty} whole shares "
                f"(notional {notional:.2f} @ {current_price:.2f}) - skipping")
            save_state(state)
            return
    else:
        qty = round(notional / current_price, 2)
        if qty < 0.01:
            log("  position size too small, skipping")
            save_state(state)
            return

    if working:
        log(f"  ENTRY {entry_side}: a working order for SPY is already in flight "
            f"({len(working)}) — not stacking another")
        save_state(state)
        return

    log(f"  ENTRY {entry_side} qty={qty} @ ~{current_price:.2f} rsi={last_rsi:.1f}")
    try:
        from core.broker import Order
        order = broker.submit_order(Order(
            symbol="SPY", qty=qty,
            side="buy" if entry_side == "long" else "sell",
            type="market", time_in_force="day",
        ))
        log(f"  entry order: {order}")
        if "id" not in order or order.get("error"):
            # The order was rejected — do NOT record a position the broker
            # never took. Alpaca refuses fractional short sales (422), and
            # submit_order returns the error as a dict rather than raising, so
            # without this check a rejected order wrote side=short/qty=1.69
            # into the state file. The next tick's reconcile would clear it,
            # but in between the runner believed it held a position it did
            # not, and trades_today counted a trade that never happened.
            log(f"  entry FAILED: {order}")
            save_state(state)
            return
        state.side = entry_side
        state.qty = qty
        state.entry_price = current_price
        state.entry_time = now.isoformat()
        state.peak_price = current_price
        state.trough_price = current_price
        state.trades_today += 1
    except Exception as e:
        log(f"  ERROR submitting entry order: {e}")

    save_state(state)


def main():
    config = {
        "rsi_period": 14,
        "oversold": 25,
        "overbought": 75,
        "target_pct": 0.003,
        "stop_pct": 0.005,
        "position_pct": 0.05,
        "max_daily_loss_pct": 0.01,
        "eod_exit_hour": 15,
        "eod_exit_minute": 55,
        "no_entry_first_min": 15,
    }
    strategy = SpyIntradayMeanRev(universe=["SPY"], **config)
    broker = Broker(paper=True)
    # Log startup once per process lifetime
    log(f"intraday runner started (RSI={config["rsi_period"]} oversold={config["oversold"]} overbought={config["overbought"]})")
    run_tick(broker, strategy)
    # No "tick complete" log on silent ticks


if __name__ == "__main__":
    main()