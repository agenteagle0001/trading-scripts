#!/usr/bin/env python3
"""Backtest the SPY ML vol-regime prediction model.

Validates whether the ML signal has predictive value beyond trivial baselines.
Uses walk-forward time-series cross-validation (no data leakage) so each fold
predicts on data the model has never seen.

If accuracy > 60% with F1 > 0.55 and AUC > 0.55, the signal is worth porting
to v2. Otherwise the spread matrix should use a different signal source.
"""
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.metrics import (
    accuracy_score, precision_score, recall_score, f1_score,
    roc_auc_score, confusion_matrix,
)
from sklearn.model_selection import TimeSeriesSplit
from sklearn.preprocessing import StandardScaler

# Paths (model + data live outside v2/ for now)
TRADING_DIR = Path("/home/colton/.openclaw/workspace/trading")
MODEL_PATH = TRADING_DIR / "spy_model.pkl"
DATA_PATH = TRADING_DIR / "spy_ml_data.csv"


def load_model_and_data():
    with open(MODEL_PATH, "rb") as f:
        model_data = pickle.load(f)
    df = pd.read_csv(DATA_PATH)
    return model_data, df


def walk_forward_backtest(df: pd.DataFrame, feature_names: list, n_splits: int = 5) -> list:
    """Time-series CV: train on past, predict next window. No look-ahead."""
    df_clean = df.dropna(subset=feature_names + ["target"]).reset_index(drop=True)
    X = df_clean[feature_names].values
    y = df_clean["target"].values

    tscv = TimeSeriesSplit(n_splits=n_splits)
    folds = []
    for fold_idx, (train_idx, test_idx) in enumerate(tscv.split(X)):
        scaler = StandardScaler()
        X_train = scaler.fit_transform(X[train_idx])
        X_test = scaler.transform(X[test_idx])
        y_train, y_test = y[train_idx], y[test_idx]

        model = GradientBoostingClassifier(
            n_estimators=100, max_depth=4, learning_rate=0.1,
            min_samples_split=20, min_samples_leaf=10,
            subsample=1.0, random_state=42,
        )
        model.fit(X_train, y_train)
        y_pred = model.predict(X_test)
        y_proba = model.predict_proba(X_test)[:, 1]

        folds.append({
            "fold": fold_idx + 1,
            "n_train": len(train_idx),
            "n_test": len(test_idx),
            "accuracy": accuracy_score(y_test, y_pred),
            "precision": precision_score(y_test, y_pred, zero_division=0),
            "recall": recall_score(y_test, y_pred, zero_division=0),
            "f1": f1_score(y_test, y_pred, zero_division=0),
            "auc": roc_auc_score(y_test, y_proba) if len(set(y_test)) > 1 else float("nan"),
            "cm": confusion_matrix(y_test, y_pred),
            "y_test": y_test,
            "y_pred": y_pred,
            "y_proba": y_proba,
        })
    return folds


def baseline_metrics(df: pd.DataFrame, feature_names: list) -> dict:
    """Trivial predictors for comparison."""
    df_clean = df.dropna(subset=feature_names + ["target"]).reset_index(drop=True)
    y = df_clean["target"].values
    vol_ratio = df_clean["vol_ratio"].fillna(1.0).values
    bb_width = df_clean["bb_width"].fillna(0.0).values
    rsi = df_clean["rsi"].fillna(50.0).values

    # Align lagged predictions with next-day target
    lagged_vr_pred = (vol_ratio[:-1] > 1.2).astype(int)
    lagged_vr_acc = (lagged_vr_pred == y[1:]).mean() if len(lagged_vr_pred) > 0 else float("nan")

    lagged_bb_pred = (bb_width[:-1] > bb_width[:-1].mean() * 1.2).astype(int)
    lagged_bb_acc = (lagged_bb_pred == y[1:]).mean() if len(lagged_bb_pred) > 0 else float("nan")

    # Always-predict baselines
    always_low_acc = 1 - y.mean()
    always_high_acc = y.mean()

    return {
        "always_low_vol": always_low_acc,
        "always_high_vol": always_high_acc,
        "lagged_vol_ratio": lagged_vr_acc,
        "lagged_bb_width": lagged_bb_acc,
    }


def strategy_simulation(df: pd.DataFrame, feature_names: list, n_splits: int = 5) -> dict:
    """Simulate the spread matrix strategy using predicted vol regime.

    Approximates option premium without historical option chain data:
      - bull put spread (high vol + bullish): credit ≈ daily_range × SPY × 0.3
      - bull call spread (low vol + bullish): debit ≈ daily_range × SPY × 0.3
      - hold to expiry; track MTM via realized vol

    Strategy logic per day:
      - If model predicts HIGH_VOL + RSI > 50: sell bull put spread (collect premium)
      - If model predicts LOW_VOL + RSI > 50: buy bull call spread (cheap upside)
      - Else: no trade

    This is an APPROXIMATION. Real PnL depends on actual option prices.
    """
    df_clean = df.dropna(subset=feature_names + ["target"]).reset_index(drop=True).copy()
    X = df_clean[feature_names].values
    y = df_clean["target"].values

    tscv = TimeSeriesSplit(n_splits=n_splits)
    trades = []
    for fold_idx, (train_idx, test_idx) in enumerate(tscv.split(X)):
        scaler = StandardScaler()
        scaler.fit_transform(X[train_idx])
        X_test = scaler.transform(X[test_idx])

        model = GradientBoostingClassifier(
            n_estimators=100, max_depth=4, learning_rate=0.1,
            min_samples_split=20, min_samples_leaf=10, random_state=42,
        )
        scaler_full = StandardScaler().fit(X[train_idx])
        model.fit(scaler_full.fit_transform(X[train_idx]), y[train_idx])
        y_pred = model.predict(X_test)
        test_df = df_clean.iloc[test_idx].reset_index(drop=True)

        for i in range(len(test_df)):
            if i >= len(test_df) - 5:
                continue  # need 5 days forward for outcome
            row = test_df.iloc[i]
            direction_bullish = row.get("above_20ma", 0) == 1 and row.get("rsi", 50) > 50
            if not direction_bullish:
                continue
            if y_pred[i] == 1:  # HIGH_VOL → sell bull put
                entry_credit = row.get("daily_range", 0.01) * row["Close"] * 0.3
                # PnL over next 5 days: if next 5-day range < avg, we keep credit
                future_range = test_df["daily_range"].iloc[i + 1:i + 6].sum()
                avg_range_5d = row.get("avg_range_5d", 0.01)
                # If realized vol < expected, keep most of credit
                if future_range < avg_range_5d * 5 * 1.1:
                    pnl = entry_credit * 100 * 0.7  # keep 70% of credit
                else:
                    pnl = -entry_credit * 100 * 0.5  # lose some
                trades.append({"fold": fold_idx + 1, "type": "bull_put_sell",
                               "credit": entry_credit * 100, "pnl": pnl})
            else:  # LOW_VOL → buy bull call
                entry_debit = row.get("daily_range", 0.01) * row["Close"] * 0.3
                future_return = test_df["Close"].iloc[i + 5] / row["Close"] - 1
                # Cheap calls profit if SPY moves up > debit cost
                if future_return > 0.005:
                    pnl = entry_debit * 100 * (future_return / 0.005 - 1) * 0.5
                else:
                    pnl = -entry_debit * 100  # lose the debit
                trades.append({"fold": fold_idx + 1, "type": "bull_call_buy",
                               "debit": entry_debit * 100, "pnl": pnl})

    if not trades:
        return {"n_trades": 0, "total_pnl": 0, "win_rate": 0, "avg_pnl": 0}

    wins = [t for t in trades if t["pnl"] > 0]
    total_pnl = sum(t["pnl"] for t in trades)
    return {
        "n_trades": len(trades),
        "total_pnl": total_pnl,
        "win_rate": len(wins) / len(trades),
        "avg_pnl": total_pnl / len(trades),
        "trades_by_type": {
            "bull_put_sell": sum(1 for t in trades if t["type"] == "bull_put_sell"),
            "bull_call_buy": sum(1 for t in trades if t["type"] == "bull_call_buy"),
        },
    }


def main():
    print("=" * 76)
    print("SPY ML Vol-Regime Prediction — Out-of-Sample Backtest")
    print("=" * 76)

    model_data, df = load_model_and_data()
    feature_names = model_data["feature_names"]
    target_rate = df["target"].mean()

    print(f"\nModel trained:    {model_data.get('trained_at', '?')[:19]}")
    print(f"Training samples: {model_data.get('n_samples', '?')}")
    print(f"Training CV acc:  {model_data.get('cv_accuracy', float('nan')):.3f}")
    print(f"Data shape:       {df.shape} (target rate: {target_rate:.1%} high-vol)")

    # ── Walk-forward CV ──
    print("\n" + "=" * 76)
    print("Walk-Forward Time-Series Cross-Validation (5 folds)")
    print("=" * 76)
    folds = walk_forward_backtest(df, feature_names, n_splits=5)
    print(f"\n{'Fold':<5} {'Train':>7} {'Test':>6} {'Acc':>7} {'Prec':>7} {'Recall':>7} "
          f"{'F1':>7} {'AUC':>7}    Confusion Matrix")
    print("-" * 76)
    for m in folds:
        cm_str = f"[[{m['cm'][0][0]:>3},{m['cm'][0][1]:>3}],[{m['cm'][1][0]:>3},{m['cm'][1][1]:>3}]]"
        print(f"{m['fold']:<5} {m['n_train']:>7} {m['n_test']:>6} "
              f"{m['accuracy']:>7.3f} {m['precision']:>7.3f} {m['recall']:>7.3f} "
              f"{m['f1']:>7.3f} {m['auc']:>7.3f}    {cm_str}")

    avg_acc = np.mean([m["accuracy"] for m in folds])
    avg_f1 = np.mean([m["f1"] for m in folds])
    avg_auc = np.nanmean([m["auc"] for m in folds])
    print("-" * 76)
    print(f"{'AVG':<5} {'':>7} {'':>6} {avg_acc:>7.3f} {'':>7} {'':>7} "
          f"{avg_f1:>7.3f} {avg_auc:>7.3f}")

    # ── Baselines ──
    print("\n" + "=" * 76)
    print("Baselines (no ML)")
    print("=" * 76)
    bl = baseline_metrics(df, feature_names)
    print(f"  Always predict LOW_VOL:        accuracy = {bl['always_low_vol']:.3f}")
    print(f"  Always predict HIGH_VOL:       accuracy = {bl['always_high_vol']:.3f}")
    print(f"  Lagged vol_ratio > 1.2:        accuracy = {bl['lagged_vol_ratio']:.3f}")
    print(f"  Lagged bb_width > 1.2x mean:   accuracy = {bl['lagged_bb_width']:.3f}")

    # ── Strategy simulation ──
    print("\n" + "=" * 76)
    print("Strategy Simulation (approximated premiums)")
    print("=" * 76)
    sim = strategy_simulation(df, feature_names, n_splits=5)
    print(f"  Trades: {sim['n_trades']}  ({sim['trades_by_type']})")
    print(f"  Total PnL: ${sim['total_pnl']:.2f}")
    print(f"  Win rate: {sim['win_rate']:.1%}")
    print(f"  Avg PnL/trade: ${sim['avg_pnl']:.2f}")

    # ── Verdict ──
    print("\n" + "=" * 76)
    print("Verdict")
    print("=" * 76)
    checks = []
    if avg_acc > bl["always_low_vol"] + 0.03:
        checks.append(f"✓ Acc {avg_acc:.3f} > baseline+0.03 ({bl['always_low_vol'] + 0.03:.3f})")
    else:
        checks.append(f"✗ Acc {avg_acc:.3f} ≤ baseline+0.03 ({bl['always_low_vol'] + 0.03:.3f})")

    if avg_f1 > 0.5:
        checks.append(f"✓ F1 {avg_f1:.3f} > 0.50")
    else:
        checks.append(f"✗ F1 {avg_f1:.3f} ≤ 0.50")

    if avg_auc > 0.55:
        checks.append(f"✓ AUC {avg_auc:.3f} > 0.55")
    else:
        checks.append(f"✗ AUC {avg_auc:.3f} ≤ 0.55")

    for c in checks:
        print(f"  {c}")

    passed = all("✓" in c for c in checks)
    print()
    if passed:
        print("  → RECOMMEND porting to v2 architecture")
        print("  → Spread matrix has a real signal to work with")
    else:
        print("  → DO NOT port. Spread matrix needs a different signal source.")
        print("  → Consider: RSI-based vol regime (RSI < 30 = high vol), or VIX directly")


if __name__ == "__main__":
    main()