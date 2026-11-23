#!/usr/bin/env python3
"""Backtest a VIX-regime-based SPY spread matrix strategy.

Validates whether simple VIX thresholds + SPY direction produce a real edge
before we port it to v2 as a Strategy class.

Spread matrix (mirrors the original SPY ML trader's logic, but with VIX as
the vol-regime signal instead of an ML prediction):

  VIX > 20  +  SPY > 20d MA  →  SELL bull put spread  (collect rich premium)
  VIX > 20  +  SPY < 20d MA  →  SELL bear call spread (collect rich premium)
  VIX < 15  +  SPY > 20d MA  →  BUY  bull call spread (cheap upside)
  VIX < 15  +  SPY < 20d MA  →  BUY  bear put spread  (cheap downside)
  VIX 15-20                    →  no trade (ambiguous regime)

Spread construction (approximated, no option chain data):
  - 14 DTE
  - Width: $5 (one strike apart at typical SPY deltas)
  - Premium: ATM option value × vol_factor × spread_factor
  - ATM option ≈ VIX/100 × sqrt(14/365) × SPY × 0.4 (rough BS approximation)

Exits:
  - TP: 50% of max profit captured
  - SL: 2x credit loss (for credit spreads) or 50% debit loss (for debit spreads)
  - Time stop: 14 days (DTE-0)
"""
import os
import sys
from pathlib import Path
from datetime import timedelta

import numpy as np
import pandas as pd
import yfinance as yf


# ── Strategy constants ─────────────────────────────────────────────────────────
VIX_HIGH = 20.0
VIX_LOW = 15.0
SPREAD_WIDTH = 5.0      # $5 wide spreads
DTE = 14
TP_FRACTION = 0.50      # close at 50% of max profit
SL_CREDIT_MULT = 2.0    # credit spreads: stop at 2x credit loss
SL_DEBIT_FRACTION = 0.50  # debit spreads: stop at 50% of debit loss
RISK_PER_TRADE = 500.0  # notional per spread
CONTRACTS_PER_TRADE = 1


def fetch_data(period: str = "2y") -> tuple:
    """Pull SPY + ^VIX daily data. Return (spy_df, vix_series)."""
    spy = yf.download("SPY", period=period, progress=False, auto_adjust=True)
    vix = yf.download("^VIX", period=period, progress=False, auto_adjust=True)
    if isinstance(spy.columns, pd.MultiIndex):
        spy.columns = spy.columns.get_level_values(0)
    if isinstance(vix.columns, pd.MultiIndex):
        vix.columns = vix.columns.get_level_values(0)
    return spy, vix["Close"]


def atm_premium(spy_price: float, vix: float, dte: int = DTE) -> float:
    """Rough ATM option premium estimate (per share).

    Uses a vol-scaled approximation:
      ATM ≈ VIX/100 × sqrt(T_years) × spot × 0.4
    """
    t_years = dte / 365.0
    return (vix / 100.0) * np.sqrt(t_years) * spy_price * 0.4


def simulate(spy: pd.DataFrame, vix: pd.Series, label: str = "vix_spreads") -> dict:
    """Walk daily SPY+VIX data, simulate spread matrix trades."""
    df = spy.copy()
    df["vix"] = vix.reindex(df.index).ffill()
    df["sma20"] = df["Close"].rolling(20).mean()
    df = df.dropna()

    trades = []
    open_positions = []

    for date, row in df.iterrows():
        spy_price = float(row["Close"])
        vix_val = float(row["vix"])
        above_ma = spy_price > float(row["sma20"])

        # ── Manage open positions (exits) ──
        for pos in list(open_positions):
            dte_remaining = pos["dte_remaining"] - 1
            pos["dte_remaining"] = dte_remaining

            # Track current value using a simple MTM proxy:
            # for credit spreads, value moves toward 0 if price stays above short strike,
            # toward full loss if below short strike. We don't have strike info in backtest,
            # so approximate by checking if SPY moved adversely.
            spy_change_pct = (spy_price - pos["entry_spy"]) / pos["entry_spy"]
            if pos["type"] == "bull_put_sell":
                # Bullish position. Loss if SPY falls.
                adverse = max(0, -spy_change_pct - 0.03)  # 3% buffer
                current_value = pos["max_loss"] * (adverse / 0.10) if adverse > 0 else pos["max_profit"] * (1 - pos["days_held"] / 7)
                current_value = min(current_value, pos["max_loss"])
            elif pos["type"] == "bear_call_sell":
                # Bearish position. Loss if SPY rises.
                adverse = max(0, spy_change_pct - 0.03)
                current_value = pos["max_loss"] * (adverse / 0.10) if adverse > 0 else pos["max_profit"] * (1 - pos["days_held"] / 7)
                current_value = min(current_value, pos["max_loss"])
            elif pos["type"] == "bull_call_buy":
                # Bullish long call spread. Value if SPY rises.
                favorable = max(0, spy_change_pct - 0.03)
                current_value = pos["max_profit"] * (favorable / 0.10) if favorable > 0 else pos["max_loss"] * (1 - pos["days_held"] / 7)
                current_value = max(min(current_value, pos["max_profit"]), pos["max_loss"])
            elif pos["type"] == "bear_put_buy":
                # Bearish long put spread. Value if SPY falls.
                favorable = max(0, -spy_change_pct - 0.03)
                current_value = pos["max_profit"] * (favorable / 0.10) if favorable > 0 else pos["max_loss"] * (1 - pos["days_held"] / 7)
                current_value = max(min(current_value, pos["max_profit"]), pos["max_loss"])

            pos["days_held"] += 1
            pos["current_value"] = current_value

            exit_reason = None
            if pos["type"] in ("bull_put_sell", "bear_call_sell"):
                # Credit spread: profit = entry_credit - current_cost_to_close
                # current_value = cost to close. Initial credit was the entry.
                pnl_per_share = pos["entry_credit"] - current_value
                # TP: 50% of max profit = when current_value = entry_credit * 0.5
                if current_value <= pos["entry_credit"] * 0.5:
                    exit_reason = "tp_50pct"
                # SL: 2x credit loss = when current_value = entry_credit * 3
                elif current_value >= pos["entry_credit"] * SL_CREDIT_MULT:
                    exit_reason = "sl_2x_credit"
            else:
                # Debit spread: profit = current_value - entry_debit
                pnl_per_share = current_value - pos["entry_debit"]
                # TP: 100% of debit (value doubles)
                if current_value >= pos["entry_debit"] * 2:
                    exit_reason = "tp_100pct"
                # SL: 50% of debit lost
                elif current_value <= pos["entry_debit"] * 0.5:
                    exit_reason = "sl_50pct_debit"

            if exit_reason or dte_remaining <= 0:
                pnl_total = pnl_per_share * 100 * CONTRACTS_PER_TRADE
                trades.append({
                    "type": pos["type"], "entry_date": pos["entry_date"], "exit_date": date,
                    "days_held": pos["days_held"], "pnl": pnl_total, "reason": exit_reason or "dte_expiry",
                    "vix_at_entry": pos["entry_vix"], "spy_at_entry": pos["entry_spy"],
                    "spy_at_exit": spy_price,
                })
                open_positions.remove(pos)

        # ── New entries: regime + direction → spread type ──
        if len(open_positions) >= 3:  # max 3 concurrent spreads
            continue

        spread_type = None
        if vix_val > VIX_HIGH and above_ma:
            spread_type = "bull_put_sell"
        elif vix_val > VIX_HIGH and not above_ma:
            spread_type = "bear_call_sell"
        elif vix_val < VIX_LOW and above_ma:
            spread_type = "bull_call_buy"
        elif vix_val < VIX_LOW and not above_ma:
            spread_type = "bear_put_buy"
        # else: VIX 15-20 → no trade

        if spread_type is None:
            continue

        # Construct spread
        atm = atm_premium(spy_price, vix_val, DTE)
        if spread_type in ("bull_put_sell", "bear_call_sell"):
            # Sell spread, collect credit
            # Credit ≈ 60% of ATM option value (the short strike collects most)
            entry_credit = atm * 0.6 * 100  # per contract
            max_profit = entry_credit
            max_loss = (SPREAD_WIDTH * 100) - entry_credit
            entry_debit = 0
        else:
            # Buy spread, pay debit
            entry_debit = atm * 0.5 * 100  # per contract
            max_profit = (SPREAD_WIDTH * 100) - entry_debit
            max_loss = entry_debit
            entry_credit = 0

        open_positions.append({
            "type": spread_type,
            "entry_date": date,
            "entry_spy": spy_price,
            "entry_vix": vix_val,
            "entry_credit": entry_credit,
            "entry_debit": entry_debit,
            "max_profit": max_profit,
            "max_loss": max_loss,
            "dte_remaining": DTE,
            "days_held": 0,
            "current_value": entry_credit if entry_credit > 0 else entry_debit,
        })

    # Force-close any remaining at last available price
    if open_positions:
        last_date = df.index[-1]
        last_spy = float(df.iloc[-1]["Close"])
        for pos in open_positions:
            if pos["type"] in ("bull_put_sell", "bear_call_sell"):
                pnl_per_share = pos["entry_credit"] - pos["max_loss"]
            else:
                pnl_per_share = pos["max_loss"] - pos["entry_debit"]
            pnl_total = pnl_per_share * 100 * CONTRACTS_PER_TRADE
            trades.append({
                "type": pos["type"], "entry_date": pos["entry_date"], "exit_date": last_date,
                "days_held": pos["days_held"], "pnl": pnl_total, "reason": "backtest_end",
                "vix_at_entry": pos["entry_vix"], "spy_at_entry": pos["entry_spy"],
                "spy_at_exit": last_spy,
            })

    # Metrics
    if not trades:
        return {"label": label, "error": "no trades"}

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    total_pnl = sum(t["pnl"] for t in trades)
    by_type = {}
    for t in trades:
        by_type.setdefault(t["type"], {"n": 0, "pnl": 0})
        by_type[t["type"]]["n"] += 1
        by_type[t["type"]]["pnl"] += t["pnl"]

    # Equity curve and max drawdown
    df_trades = pd.DataFrame(trades).sort_values("exit_date").reset_index(drop=True)
    df_trades["cum_pnl"] = df_trades["pnl"].cumsum()
    peak = df_trades["cum_pnl"].cummax()
    drawdown = df_trades["cum_pnl"] - peak
    max_dd = float(drawdown.min())

    return {
        "label": label,
        "n_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades),
        "total_pnl": total_pnl,
        "avg_win": float(np.mean([t["pnl"] for t in wins])) if wins else 0,
        "avg_loss": float(np.mean([t["pnl"] for t in losses])) if losses else 0,
        "max_drawdown": max_dd,
        "by_type": by_type,
    }


def buy_hold_spy(spy: pd.DataFrame) -> dict:
    """Buy 1 SPY share at start, hold to end. Simple baseline."""
    df = spy.dropna()
    entry = float(df.iloc[0]["Close"])
    exit_ = float(df.iloc[-1]["Close"])
    pnl_per_share = exit_ - entry
    return {
        "label": "buy_hold_spy_1share",
        "n_trades": 1,
        "total_pnl": pnl_per_share,
        "return_pct": (exit_ / entry - 1) * 100,
        "days": (df.index[-1] - df.index[0]).days,
    }


def main():
    print("=" * 76)
    print("VIX-Regime Spread Matrix Backtest")
    print("=" * 76)

    spy, vix = fetch_data("2y")
    print(f"\nSPY data: {len(spy)} rows, {spy.index[0].date()} → {spy.index[-1].date()}")
    print(f"^VIX data: {len(vix)} rows")
    print(f"VIX range: {vix.min():.2f} to {vix.max():.2f}, current {vix.iloc[-1]:.2f}")
    print(f"\nStrategy parameters:")
    print(f"  VIX > {VIX_HIGH}:  high-vol regime (sell premium)")
    print(f"  VIX < {VIX_LOW}:   low-vol regime (buy cheap options)")
    print(f"  VIX {VIX_LOW}-{VIX_HIGH}: skip (ambiguous)")
    print(f"  Spread width: ${SPREAD_WIDTH}, DTE: {DTE}")
    print(f"  TP: 50% of max profit (credit) / 100% (debit)")
    print(f"  SL: 2x credit (credit spreads) / 50% debit (debit spreads)")
    print(f"  Max concurrent positions: 3")

    # Run spread matrix
    print("\n" + "=" * 76)
    print("Running VIX spread matrix simulation...")
    print("=" * 76)
    spread_metrics = simulate(spy, vix)

    if "error" in spread_metrics:
        print(f"  ERROR: {spread_metrics['error']}")
        return

    print(f"\n{'Metric':<22} {'Value':>15}")
    print("-" * 40)
    print(f"{'Trades':<22} {spread_metrics['n_trades']:>15}")
    print(f"{'Wins':<22} {spread_metrics['wins']:>15}")
    print(f"{'Losses':<22} {spread_metrics['losses']:>15}")
    print(f"{'Win rate':<22} {spread_metrics['win_rate']:>14.1%}")
    print(f"{'Total PnL':<22} {'$' + format(spread_metrics['total_pnl'], ',.2f'):>15}")
    print(f"{'Avg win':<22} {'$' + format(spread_metrics['avg_win'], ',.2f'):>15}")
    print(f"{'Avg loss':<22} {'$' + format(spread_metrics['avg_loss'], ',.2f'):>15}")
    print(f"{'Max drawdown':<22} {'$' + format(spread_metrics['max_drawdown'], ',.2f'):>15}")

    print(f"\nBy spread type:")
    for stype, stats in spread_metrics["by_type"].items():
        print(f"  {stype:20} n={stats['n']:>3}  PnL=${stats['pnl']:>+8.2f}")

    # Buy-and-hold baseline
    print("\n" + "=" * 76)
    print("Baseline: Buy & Hold SPY (1 share)")
    print("=" * 76)
    bh = buy_hold_spy(spy)
    print(f"  Period: {bh['days']} days")
    print(f"  PnL: ${bh['total_pnl']:.2f}")
    print(f"  Return: {bh['return_pct']:.2f}%")

    # Compare
    print("\n" + "=" * 76)
    print("Comparison")
    print("=" * 76)
    print(f"  VIX spread matrix: ${spread_metrics['total_pnl']:+,.2f} over ~{bh['days']} days, "
          f"max DD ${spread_metrics['max_drawdown']:+,.2f}")
    print(f"  Buy & hold SPY:    ${bh['total_pnl']:+,.2f} ({bh['return_pct']:+.2f}%)")
    print()

    # Verdict
    if spread_metrics["total_pnl"] > 0 and spread_metrics["win_rate"] > 0.45:
        print("  → Spread matrix has positive PnL. Worth porting to v2.")
    elif spread_metrics["total_pnl"] > 0:
        print("  → Spread matrix is positive but win rate is low. Could be volatility harvesting.")
    else:
        print("  → Spread matrix is negative. Approximations may be too crude, or the idea doesn't work.")
        print("  → Try different parameters (VIX thresholds, DTE, TP/SL) before giving up.")


if __name__ == "__main__":
    main()