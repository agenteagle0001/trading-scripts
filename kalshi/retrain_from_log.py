#!/usr/bin/env python3
"""
Retrain ML model using ml_training_log.json.

Trains on ALL resolved signal entries (not just traded ones), including the
newly-backfilled kraken_ofi, kalshi_yes_spread, and kalshi_yes_depth_ratio
features from executor.py.

Uses market_history.json as a fallback for resolving unmatched tickers.
"""
import pickle
import json
import re
import numpy as np
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import cross_val_score
from datetime import datetime

MODEL_V2_PATH = "/home/colton/.openclaw/workspace/kalshi/model_v2.pkl"
TRAINING_LOG = "/home/colton/.openclaw/workspace/kalshi/ml_training_log.json"
HISTORY_LOG = "/home/colton/.openclaw/workspace/kalshi/market_history.json"


def resolve_from_history(ticker, history_cache):
    """Resolve a ticker from the market history cache."""
    return history_cache.get(ticker)


def load_training_data():
    """
    Load ALL resolved signals from ml_training_log.json.

    Features (V3):
      0. fair_prob        — model-derived fair probability
      1. kalshi_prob      — market-implied probability
      2. momentum_15min   — short-term BTC momentum
      3. momentum_45min   — medium-term BTC momentum
      4. tte_minutes/120  — normalized time to expiry
      5. kraken_ofi       — Kraken order flow imbalance (-1 to +1) [NEW]
      6. kalshi_yes_spread — Kalshi YES bid-ask spread [NEW]
      7. kalshi_yes_depth_ratio — Kalshi YES/NO depth ratio [NEW]
    """
    # Load ml_training_log
    try:
        with open(TRAINING_LOG) as f:
            log = json.load(f)
    except Exception as e:
        print(f"No training log found: {e}")
        return None, None, 0

    # Pre-load market history for fallback resolution
    try:
        with open(HISTORY_LOG) as f:
            history = json.load(f)
        history_cache = history.get("resolved", {})
    except:
        history_cache = {}

    signals = log.get("signals", [])
    resolved = [s for s in signals if "result" in s and s["result"] is not None]

    print(f"Total signals in log: {len(signals)}")
    print(f"Resolved signals: {len(resolved)}")

    if len(resolved) < 30:
        print(f"Not enough resolved signals: {len(resolved)} (need 30+)")
        return None, None, 0

    # Count feature availability
    has_ofi = sum(1 for s in resolved if s.get("kraken_ofi", 0) != 0)
    print(f"  Signals with kraken_ofi: {has_ofi}/{len(resolved)}")

    X = []
    y = []
    skipped_no_result = 0
    skipped_missing_features = 0

    # V4 features:
    #   kalshi_prob (entry price) — THE critical feature. Model MUST see price to learn
    #     that <$0.50 YES contracts have a fundamentally different win rate than >$0.50.
    #     Without this, the model has no way to distinguish cheap vs expensive YES.
    #   log_odds(kalshi_prob) — helps model reason nonlinearly about the probability scale
    #     (e.g. the difference between p=0.10 and p=0.20 is not the same as p=0.80 vs p=0.90)
    #
    # Feature order for scaler (must match get_all_signals() in executor.py):
    feat_names = [
        "fair_prob", "kalshi_prob", "log_odds_kalshi", "momentum_15m", "momentum_45m",
        "tte_norm", "kraken_ofi", "kalshi_yes_spread", "kalshi_depth_ratio"
    ]

    for s in resolved:
        try:
            fair = s.get("fair_prob", 0.5)
            kalshi = s.get("kalshi_prob", 0.5)
            mom15 = s.get("momentum_15min", 0)
            mom45 = s.get("momentum_45min", 0)
            tte = s.get("tte_minutes", 15)
            ofi = s.get("kraken_ofi", 0)
            kspread = s.get("kalshi_yes_spread", 0)
            kdepth = s.get("kalshi_yes_depth_ratio", 1.0)
            # Historical rows carry one-sided-book garbage (1e16). Clip so the
            # scaler is not fitted on outliers.
            try:
                kdepth = float(kdepth)
                if not np.isfinite(kdepth) or kdepth < 0:
                    kdepth = 1.0
                kdepth = min(kdepth, 100.0)
            except (TypeError, ValueError):
                kdepth = 1.0

            # log_odds with clipping to avoid infinities at 0 or 1
            p = max(0.001, min(0.999, kalshi))
            log_odds = np.log(p / (1.0 - p))

            X.append([
                fair,
                kalshi,
                log_odds,
                mom15,
                mom45,
                tte / 120.0,
                ofi,
                kspread,
                kdepth,
            ])
            y.append(1 if s.get("result") == "yes" else 0)
        except Exception as e:
            skipped_missing_features += 1
            continue

    if len(X) < 30:
        print(f"Not enough valid samples after parsing: {len(X)}")
        return None, None, 0

    print(f"Training samples: {len(X)}")
    print(f"Class distribution: {int(sum(y))} YES / {int(len(y) - sum(y))} NO")
    if skipped_missing_features:
        print(f"Skipped (missing features): {skipped_missing_features}")

    return np.array(X), np.array(y), len(X)


def retrain():
    print(f"=== ML Model Retraining (V3 — ml_training_log) === {datetime.now().isoformat()}")

    X, y, n_samples = load_training_data()
    if X is None:
        return

    print(f"\nTraining samples: {n_samples}")
    print(f"Class distribution: {int(sum(y))} YES / {int(len(y)-sum(y))} NO")

    # Scale features
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    feat_names = [
        "fair_prob", "kalshi_prob", "log_odds_kalshi", "momentum_15m", "momentum_45m",
        "tte_norm", "kraken_ofi", "kalshi_yes_spread", "kalshi_depth_ratio"
    ]

    # Train Gradient Boosting
    model = GradientBoostingClassifier(
        n_estimators=100,
        max_depth=3,
        random_state=42,
        min_samples_split=max(5, int(n_samples * 0.1)),
        min_samples_leaf=max(2, int(n_samples * 0.05))
    )

    # Cross-validation
    n_cv = max(3, min(5, n_samples // 20))
    cv_scores = cross_val_score(model, X_scaled, y, cv=n_cv, scoring="accuracy")
    print(f"CV Accuracy: {cv_scores.mean():.3f} (+/- {cv_scores.std():.3f})")

    # Fit on full data
    model.fit(X_scaled, y)
    train_acc = (model.predict(X_scaled) == y).mean()
    print(f"Training accuracy: {train_acc:.3f}")

    # Feature importance
    print("\nFeature importances:")
    for name, imp in sorted(zip(feat_names, model.feature_importances_), key=lambda x: -x[1]):
        bar = "█" * int(imp * 50)
        print(f"  {name:25s}: {imp:.3f} {bar}")

    # Save model
    model_data = {
        "model": model,
        "scaler": scaler,
        "trained_at": datetime.now().isoformat(),
        "n_samples": n_samples,
        "cv_accuracy": float(cv_scores.mean()),
        "version": "v4 (kalshi_prob + log_odds as features)",
        "features": feat_names,
    }

    with open(MODEL_V2_PATH, "wb") as f:
        pickle.dump(model_data, f)

    print(f"\nModel saved to {MODEL_V2_PATH}")

    # Git commit + push
    try:
        import subprocess
        subprocess.run(["git", "add", MODEL_V2_PATH], check=True, cwd="/home/colton/.openclaw/workspace")
        result = subprocess.run(
            ["git", "commit", "-m",
             f"Retrain V3: {n_samples} samples, CV acc {cv_scores.mean():.3f}, features: OFI + depth"],
            capture_output=True, text=True, cwd="/home/colton/.openclaw/workspace"
        )
        if result.returncode == 0:
            print(f"Git commit successful")
            push = subprocess.run(["git", "push"], capture_output=True, text=True,
                                  cwd="/home/colton/.openclaw/workspace")
            if push.returncode == 0:
                print("Git push successful")
            else:
                print(f"Git push failed: {push.stderr}")
        else:
            print(f"Git commit: {result.stdout} {result.stderr}")
    except Exception as e:
        print(f"Git backup failed: {e}")

    print(f"\nV3 model ready. Restart live_trader to pick up new model.")


if __name__ == "__main__":
    retrain()
