#!/usr/bin/env python3
"""Shadow backtest for v2 RSI strategy.

Replays the strategy against 6 months of daily data using the new
sector-balanced universe and relaxed RSI thresholds. Compares against
the original 30-symbol baseline universe.
"""
import sys
import os
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import yfinance as yf

import yaml
from strategies.rsi_stock import RSIStockStrategy


BASELINE_UNIVERSE = [
    "SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMD", "META", "GOOGL",
    "AMZN", "TSLA", "JPM", "BAC", "WFC", "GS", "XOM", "CVX",
    "PFE", "JNJ", "UNH", "HD", "MCD", "NKE", "DIS", "KO", "PEP",
    "INTC", "CRM", "ORCL", "CSCO", "ADBE",
]

# Default period; override via env or flag
import os as _os
BACKTEST_PERIOD = _os.environ.get("BACKTEST_PERIOD", "2y")


def fetch_data(symbols: list, period: str = "6mo") -> dict:
    """Pull daily OHLCV for each symbol. Returns {symbol: DataFrame}."""
    out = {}
    for i, sym in enumerate(symbols, 1):
        try:
            df = yf.download(sym, period=period, progress=False, auto_adjust=True)
            if df.empty or len(df) < 30:
                print(f"  [{i}/{len(symbols)}] {sym:6} SKIP (insufficient data)")
                continue
            out[sym] = df
            print(f"  [{i}/{len(symbols)}] {sym:6} OK   {len(df)} rows")
        except Exception as e:
            print(f"  [{i}/{len(symbols)}] {sym:6} ERR  {e}")
    return out


def _to_1d_float_series(s):
    """Flatten any Series to 1D float, dropping NaNs. Robust to multi-level cols."""
    import numpy as np
    arr = np.asarray(s.values, dtype=float).ravel()
    # Preserve original index where possible
    if hasattr(s, "index"):
        idx = s.index
    else:
        idx = pd.RangeIndex(len(arr))
    return pd.Series(arr, index=idx)


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    s = _to_1d_float_series(series)
    delta = s.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


def scalar_at_or_before(series: pd.Series, date) -> float:
    """Get scalar value at or before `date`. Bulletproof against duplicate indices,
    multi-level columns, and tz-aware vs naive Timestamp mismatches.
    """
    import numpy as np
    if series is None or len(series) == 0:
        return float("nan")
    try:
        idx = series.index
        arr = np.asarray(series.values, dtype=float).ravel()
        if len(arr) == 0:
            return float("nan")
        # searchsorted on a DatetimeIndex works even with tz mismatch in most cases;
        # if it raises, fall back to boolean masking
        try:
            pos = idx.searchsorted(date, side="right") - 1
        except (TypeError, ValueError):
            mask = idx <= date
            if not mask.any():
                return float("nan")
            pos = np.where(mask)[0][-1]
        if pos < 0:
            return float("nan")
        v = arr[pos]
        if isinstance(v, (pd.Series, pd.DataFrame)):
            return float(v.iloc[0])
        return float(v)
    except Exception:
        return float("nan")


def price_at_or_before(df: pd.DataFrame, date, col: str = "Close") -> float:
    """Get scalar price at or before `date`. Robust to duplicates and multi-level columns."""
    if df is None or df.empty or col not in df.columns:
        return float("nan")
    s = df[col]
    # If multi-level columns, df[col] is still a Series — pass through
    return scalar_at_or_before(s, date)


def simulate(universe: list, params: dict, data: dict, label: str) -> dict:
    """Run the RSI strategy simulation. Return metrics dict."""
    strategy = RSIStockStrategy(**params, universe=universe)
    position_size = params.get("position_size_dollars", 5000)

    # state: {sym: entry_price}
    positions = {}
    trades = []
    equity_curve = []
    starting_cash = 100_000.0
    cash = starting_cash

    all_dates = sorted(set().union(*(df.index for df in data.values())))
    if not all_dates:
        return {"label": label, "error": "no data"}

    for date in all_dates:
        # Mark-to-market existing positions
        mtm_value = cash
        for sym, info in list(positions.items()):
            if sym not in data:
                continue
            df = data[sym]
            price = price_at_or_before(df, date)
            if pd.isna(price):
                continue
            qty = info["qty"]
            entry_price = info["entry_price"]
            mtm_value += qty * price

            # Update peak price (for trailing stop)
            peak = max(info.get("peak_price", entry_price), price)
            info["peak_price"] = peak

            pl_pct = (price / entry_price) - 1
            trail_loss = (price / peak) - 1 if peak > 0 else 0
            rsi_series = compute_rsi(df["Close"], strategy.rsi_period)
            rsi_now = scalar_at_or_before(rsi_series, date)
            if pd.isna(rsi_now):
                rsi_now = 50.0

            exit_reason = None
            if pl_pct <= -strategy.stop_loss:
                exit_reason = "stop_loss"
            elif pl_pct >= strategy.take_profit:
                exit_reason = "take_profit"
            elif trail_loss <= -strategy.trail_pct:
                exit_reason = "trailing_stop"
            elif rsi_now >= strategy.overbought:
                exit_reason = "rsi_overbought"

            if exit_reason:
                proceeds = qty * price
                pnl = proceeds - (qty * entry_price)
                cash += proceeds
                trades.append({"sym": sym, "entry": entry_price, "exit": price,
                               "qty": qty, "pnl": pnl, "reason": exit_reason,
                               "date": date.date().isoformat()})
                del positions[sym]

        # Entries: scan universe for oversold
        if len(positions) < strategy.max_positions:
            for sym in universe:
                if sym in positions or sym not in data:
                    continue
                df = data[sym]
                price = price_at_or_before(df, date)
                if pd.isna(price) or price <= 0:
                    continue
                rsi_series = compute_rsi(df["Close"], strategy.rsi_period)
                rsi_now = scalar_at_or_before(rsi_series, date)
                if pd.isna(rsi_now) or rsi_now >= strategy.oversold:
                    continue
                qty = max(1, int(position_size // price))
                cost = qty * price
                if cost > cash:
                    continue
                cash -= cost
                positions[sym] = {"qty": qty, "entry_price": price, "entry_date": date, "peak_price": price}

        equity_curve.append({"date": date.date().isoformat(), "equity": mtm_value})

    # Force-close any open positions at last close
    if positions:
        last_date = max(d.index[-1] for d in data.values() if not d.empty)
        for sym, info in list(positions.items()):
            if sym in data and not data[sym].empty:
                df = data[sym]
                price = price_at_or_before(df, last_date)
                if pd.isna(price):
                    continue
                proceeds = info["qty"] * price
                pnl = proceeds - (info["qty"] * info["entry_price"])
                cash += proceeds
                trades.append({"sym": sym, "entry": info["entry_price"], "exit": price,
                               "qty": info["qty"], "pnl": pnl, "reason": "end_of_test",
                               "date": last_date.date().isoformat()})

    # Compute metrics
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    total_pnl = sum(t["pnl"] for t in trades)
    equity_df = pd.DataFrame(equity_curve)
    if not equity_df.empty:
        peak = equity_df["equity"].cummax()
        drawdown = (equity_df["equity"] - peak)
        max_dd = float(drawdown.min())
        max_dd_pct = float((drawdown / peak).min())
    else:
        max_dd = 0.0
        max_dd_pct = 0.0

    return {
        "label": label,
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades) if trades else 0,
        "total_pnl": total_pnl,
        "avg_win": float(sum(t["pnl"] for t in wins) / len(wins)) if wins else 0,
        "avg_loss": float(sum(t["pnl"] for t in losses) / len(losses)) if losses else 0,
        "max_drawdown": max_dd,
        "max_drawdown_pct": max_dd_pct,
        "final_equity": equity_df["equity"].iloc[-1] if not equity_df.empty else starting_cash,
        "starting_cash": starting_cash,
        "return_pct": ((equity_df["equity"].iloc[-1] / starting_cash) - 1) if not equity_df.empty else 0,
    }


def main():
    config_path = Path(__file__).parent.parent / "config.yaml"
    config = yaml.safe_load(config_path.read_text())

    # New universe from config (consolidated)
    from core.universe import load_universe
    universe_data = load_universe(config)
    new_universe = universe_data["all"]
    new_params = dict(config["strategies"]["rsi_stock"]["params"])

    # Allow per-run override via env (e.g., BACKTEST_SL=0.03)
    for key in ["stop_loss", "take_profit", "trail_pct", "oversold", "overbought",
                "max_positions", "position_size_dollars", "rsi_period"]:
        env_key = f"BACKTEST_{key.upper()}"
        if env_key in os.environ:
            old = new_params.get(key)
            new_params[key] = float(os.environ[env_key]) if key != "rsi_period" else int(float(os.environ[env_key]))
            print(f"[override] {key}: {old} -> {new_params[key]} (from ${env_key})")

    # Baseline (original 30)
    baseline_params = {
        "rsi_period": 14,
        "oversold": 30.0,
        "overbought": 70.0,
        "stop_loss": 0.03,
        "take_profit": 0.10,
        "max_positions": 5,
        "position_size_dollars": 5000.0,
    }

    print(f"=== Fetching baseline universe ({len(BASELINE_UNIVERSE)} symbols, {BACKTEST_PERIOD}) ===")
    baseline_data = fetch_data(BASELINE_UNIVERSE, BACKTEST_PERIOD)
    print()
    print(f"=== Fetching new universe ({len(new_universe)} symbols, {BACKTEST_PERIOD}) ===")
    new_data = fetch_data(new_universe, BACKTEST_PERIOD)

    print()
    print("=== Running simulations ===")
    base_metrics = simulate(BASELINE_UNIVERSE, baseline_params, baseline_data, "baseline (30 sym, orig params)")
    new_metrics  = simulate(new_universe,    new_params,      new_data,      "new (consolidated, relaxed)")

    print()
    print("=" * 70)
    print(f"{'Metric':<22} {'Baseline':>18} {'New':>18} {'Delta':>10}")
    print("-" * 70)
    for key in ["trades", "wins", "losses", "win_rate", "total_pnl", "avg_win",
                "avg_loss", "max_drawdown", "max_drawdown_pct", "return_pct"]:
        b = base_metrics.get(key, 0)
        n = new_metrics.get(key, 0)
        if isinstance(b, float) and abs(b) < 1:
            bs, ns = f"{b:.2%}", f"{n:.2%}"
            delta = f"{(n - b):+.2%}"
        elif isinstance(b, float):
            bs, ns = f"${b:.2f}", f"${n:.2f}"
            delta = f"${(n - b):+.2f}"
        else:
            bs, ns = f"{b}", f"{n}"
            delta = f"{(n - b):+}"
        print(f"  {key:<22} {bs:>18} {ns:>18} {delta:>10}")
    print("=" * 70)


if __name__ == "__main__":
    main()