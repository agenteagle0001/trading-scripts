#!/usr/bin/env python3
"""Sweep trail_pct values to find the optimal trailing stop.

Reuses fetch_data() and simulate() from backtest.py so the universe data
is downloaded only once.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

from core.universe import load_universe
from scripts.backtest import fetch_data, simulate


def main():
    config_path = Path(__file__).parent.parent / "config.yaml"
    config = yaml.safe_load(config_path.read_text())

    universe_data = load_universe(config)
    new_universe = universe_data["all"]
    base_params = dict(config["strategies"]["rsi_stock"]["params"])

    period = os.environ.get("BACKTEST_PERIOD", "2y")

    print(f"=== Fetching new universe ({len(new_universe)} symbols, {period}) ===")
    data = fetch_data(new_universe, period)

    trail_values = [0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.10, 0.15]

    print()
    print("=== Running trail_pct sweep ===")
    results = []
    for trail in trail_values:
        params = {**base_params, "trail_pct": trail}
        label = f"{trail:.0%}"
        m = simulate(new_universe, params, data, label)
        results.append(m)
        print(f"  trail={label:>4}  trades={m['trades']:>4}  win%={m['win_rate']:>6.2%}  "
              f"PnL=${m['total_pnl']:>8.2f}  maxDD={m['max_drawdown_pct']:>7.2%}  "
              f"return={m['return_pct']:>6.2%}")

    print()
    print("=" * 96)
    hdr = f"{'trail':>6} {'trades':>7} {'wins':>5} {'win%':>7} {'PnL':>10} {'avgWin':>8} {'avgLoss':>9} {'maxDD%':>8} {'return%':>8} {'ret/DD':>7}"
    print(hdr)
    print("-" * 96)
    for m in results:
        ret_dd = (m['return_pct'] / abs(m['max_drawdown_pct'])) if m['max_drawdown_pct'] else 0
        print(f"{m['label']:>6} {m['trades']:>7} {m['wins']:>5} {m['win_rate']:>7.2%} "
              f"${m['total_pnl']:>9.2f} ${m['avg_win']:>7.2f} ${m['avg_loss']:>8.2f} "
              f"{m['max_drawdown_pct']:>8.2%} {m['return_pct']:>8.2%} {ret_dd:>7.2f}")
    print("=" * 96)

    # Picks
    best_return = max(results, key=lambda x: x['return_pct'])
    best_risk_adj = max(results, key=lambda x: (x['return_pct'] / abs(x['max_drawdown_pct'])) if x['max_drawdown_pct'] else 0)
    best_winrate = max(results, key=lambda x: x['win_rate'])
    lowest_dd = max(results, key=lambda x: x['max_drawdown_pct'])  # least negative

    print()
    print("Picks:")
    print(f"  Highest return         : {best_return['label']} -> {best_return['return_pct']:.2%} (PnL ${best_return['total_pnl']:.2f})")
    print(f"  Best return / drawdown : {best_risk_adj['label']} -> ratio {best_risk_adj['return_pct']/abs(best_risk_adj['max_drawdown_pct']):.2f}")
    print(f"  Highest win rate       : {best_winrate['label']} -> {best_winrate['win_rate']:.2%}")
    print(f"  Lowest drawdown        : {lowest_dd['label']} -> {lowest_dd['max_drawdown_pct']:.2%}")


if __name__ == "__main__":
    main()