#!/usr/bin/env python3
"""
Retrain + walk-forward validation for the Kalshi BTC 15m model (V5, 2026-12-21).

What changed vs V3/V4:
  * Labels come from market_history.json (every observed market's settlement),
    NOT from ml_training_log rows that only got a "result" when we traded them.
    That removes the traded-only selection bias (old set: 90 rows, 84% YES).
  * Exactly ONE row per market: the EARLIEST snapshot (first time the bot saw
    the market, ~70 min before the time in the ticker). One row per market means
    a market can never appear in both train and test folds.
  * Rows evicted from ml_training_log by the 10,000-row cap are read back from
    ml_training_archive.jsonl (executor.py now archives instead of dropping).
  * Chronological walk-forward validation (TimeSeriesSplit) with StandardScaler
    inside an sklearn Pipeline, so scaling is fit on each training fold only.
  * Regularized candidates (logistic regression, shallow GBDT, shallow
    HistGradientBoosting), each also Platt-calibrated with a time-ordered
    calibration split.
  * Reports ROC-AUC, Brier, log-loss and accuracy for every candidate next to
    the market-price baseline (kalshi_prob) and the always-YES base-rate
    baseline, plus the currently deployed model_v2.pkl.
  * SAFE BY DEFAULT: nothing is written to model_v2.pkl and nothing is
    committed/pushed unless --deploy is passed AND the chosen candidate beats
    the market price on BOTH Brier score and ROC-AUC out of sample.
    --push is additionally required to commit/push. --no-push / --dry-run are
    accepted explicitly (they are the default behaviour).

Usage:
  python3 retrain_from_log.py                 # evaluate only (default)
  python3 retrain_from_log.py --dry-run       # same, explicit
  python3 retrain_from_log.py --deploy        # replace model_v2.pkl only if gate passes
  python3 retrain_from_log.py --deploy --push # also git commit + push if deployed
"""
import argparse
import json
import os
import pickle
import sys
from datetime import datetime

import numpy as np

KALSHI_DIR = "/home/colton/.openclaw/workspace/kalshi"
WORKSPACE = "/home/colton/.openclaw/workspace"
MODEL_V2_PATH = os.path.join(KALSHI_DIR, "model_v2.pkl")
CANDIDATE_PATH = os.path.join(KALSHI_DIR, "model_v2_candidate.pkl")
TRAINING_LOG = os.path.join(KALSHI_DIR, "ml_training_log.json")
TRAINING_ARCHIVE = os.path.join(KALSHI_DIR, "ml_training_archive.jsonl")
HISTORY_LOG = os.path.join(KALSHI_DIR, "market_history.json")
REPORT_PATH = os.path.join(KALSHI_DIR, "retrain_eval_report.json")

# Feature order MUST match get_all_signals() in executor.py.
FEAT_NAMES = [
    "fair_prob", "kalshi_prob", "log_odds_kalshi", "momentum_15m", "momentum_45m",
    "tte_norm", "kraken_ofi", "kalshi_yes_spread", "kalshi_depth_ratio",
]
KALSHI_PROB_IDX = FEAT_NAMES.index("kalshi_prob")
VALID_RESULTS = ("yes", "no")
N_SPLITS = 5


# ───────────────────────────── data loading ─────────────────────────────────

def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def load_archive(path=TRAINING_ARCHIVE):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    return rows


def resolve_from_history(ticker, history_cache):
    """Settlement result ('yes'/'no') for a ticker from market_history, else None."""
    r = history_cache.get(ticker)
    return r if r in VALID_RESULTS else None


def _clean_depth(v):
    try:
        v = float(v)
        if not np.isfinite(v) or v < 0:
            return 1.0
        return min(v, 100.0)
    except (TypeError, ValueError):
        return 1.0


def featurize(s):
    kalshi = float(s.get("kalshi_prob", 0.5) if s.get("kalshi_prob") is not None else 0.5)
    p = max(0.001, min(0.999, kalshi))
    return [
        float(s.get("fair_prob", 0.5) if s.get("fair_prob") is not None else 0.5),
        kalshi,
        float(np.log(p / (1.0 - p))),
        float(s.get("momentum_15min", 0) or 0),
        float(s.get("momentum_45min", 0) or 0),
        float(s.get("tte_minutes", 15) or 15) / 120.0,
        float(s.get("kraken_ofi", 0) or 0),
        float(s.get("kalshi_yes_spread", 0) or 0),
        _clean_depth(s.get("kalshi_yes_depth_ratio", 1.0)),
    ]


def build_dataset(history, training_rows=(), snapshot="earliest", require_orderbook=True):
    """Build one labeled row per market.

    history: parsed market_history.json ({"snapshots": [...], "resolved": {...}})
    training_rows: rows from ml_training_log.json (+ archive). Used only to fill
        markets that have no market_history snapshot.
    snapshot: "earliest" (default) or "latest" observation per market.

    Why earliest: market_history.json keeps exactly one snapshot per market, the
    first time live_trader saw it (verified identical prices to the first
    ml_training_log row for all 3,336 overlapping markets). It is the only
    snapshot available consistently across the full history (Apr-Dec 2026), it
    is taken while the market is open, and using one fixed observation point
    keeps rows comparable.

    Returns dict with X, y, market_prob, timestamps, tickers, and counters.
    """
    resolved = history.get("resolved", {}) or {}
    by_ticker = {}
    stats = {"history_snapshots": 0, "training_rows_used_as_fill": 0,
             "skipped_no_orderbook_features": 0, "skipped_unresolved": 0,
             "skipped_bad_row": 0, "duplicate_snapshots_collapsed": 0}

    def consider(row, source):
        t = row.get("ticker")
        ts = row.get("timestamp")
        if not t or not ts:
            stats["skipped_bad_row"] += 1
            return
        if require_orderbook and "kraken_ofi" not in row:
            # Order-book features were only logged from 2026-07-09; earlier rows
            # would carry fake zeros.
            stats["skipped_no_orderbook_features"] += 1
            return
        lst = by_ticker.setdefault(t, [])
        if lst:
            stats["duplicate_snapshots_collapsed"] += 1
        lst.append((ts, row, source))

    for s in history.get("snapshots", []) or []:
        stats["history_snapshots"] += 1
        consider(s, "history")

    # Training-log rows (live log + archive):
    #  * snapshot="earliest": only fill markets missing from market_history.
    #  * snapshot="latest": also add later observations of known markets, so the
    #    latest pre-settlement observation per market can be chosen.
    hist_tickers = set(by_ticker)
    for s in training_rows or ():
        known = s.get("ticker") in hist_tickers
        if known and snapshot == "earliest":
            continue
        if known and any(r[0] == s.get("timestamp") for r in by_ticker.get(s.get("ticker"), [])):
            continue  # same observation already present
        before = len(by_ticker)
        consider(s, "training_log")
        if not known and len(by_ticker) > before:
            stats["training_rows_used_as_fill"] += 1

    X, y, mp, tss, tick = [], [], [], [], []
    for t, lst in by_ticker.items():
        lst.sort(key=lambda r: r[0])
        ts, row, source = lst[0] if snapshot == "earliest" else lst[-1]
        result = resolve_from_history(t, resolved)
        if result is None and row.get("result") in VALID_RESULTS:
            result = row.get("result")
        if result is None:
            stats["skipped_unresolved"] += 1
            continue
        try:
            feats = featurize(row)
        except Exception:
            stats["skipped_bad_row"] += 1
            continue
        X.append(feats)
        y.append(1 if result == "yes" else 0)
        mp.append(feats[KALSHI_PROB_IDX])
        tss.append(ts)
        tick.append(t)

    order = np.argsort(np.array(tss, dtype="datetime64[us]"), kind="stable") if tss else np.array([], dtype=int)
    X = np.array(X, dtype=float)[order] if X else np.empty((0, len(FEAT_NAMES)))
    y = np.array(y, dtype=int)[order]
    mp = np.array(mp, dtype=float)[order]
    tss = [tss[i] for i in order]
    tick = [tick[i] for i in order]
    assert len(set(tick)) == len(tick), "dataset must have one row per market"
    return {"X": X, "y": y, "market_prob": mp, "timestamps": tss, "tickers": tick, "stats": stats}


def load_training_rows():
    log = _load_json(TRAINING_LOG, {"signals": []})
    rows = list(log.get("signals", []) or [])
    arch = load_archive()
    return rows, arch


# ───────────────────────────── models ───────────────────────────────────────

def make_candidates():
    from sklearn.ensemble import GradientBoostingClassifier, HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    def pipe(clf):
        return Pipeline([("scaler", StandardScaler()), ("clf", clf)])

    return {
        "logreg_C0.1": lambda: pipe(LogisticRegression(C=0.1, max_iter=2000)),
        "gbdt_shallow": lambda: pipe(GradientBoostingClassifier(
            n_estimators=150, max_depth=2, learning_rate=0.03, subsample=0.8,
            min_samples_leaf=100, random_state=42)),
        "hgb_shallow": lambda: pipe(HistGradientBoostingClassifier(
            max_iter=200, max_depth=2, learning_rate=0.03, min_samples_leaf=100,
            l2_regularization=1.0, early_stopping=False, random_state=42)),
        "old_gbdt_100x3": lambda: pipe(GradientBoostingClassifier(
            n_estimators=100, max_depth=3, random_state=42,
            min_samples_split=20, min_samples_leaf=10)),
    }


def fit_calibrated(make_pipe, X, y, calib_frac=0.2):
    """Platt (sigmoid) calibration with a time-ordered split.

    Fit the base pipeline on the earlier (1-calib_frac) of the rows, then fit
    the sigmoid calibrator on the later calib_frac. Keeps calibration
    leakage-free (no shuffled K-fold).
    """
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.frozen import FrozenEstimator

    n = len(y)
    cut = int(n * (1.0 - calib_frac))
    base = make_pipe()
    if cut < 50 or len(np.unique(y[cut:])) < 2 or len(np.unique(y[:cut])) < 2:
        base.fit(X, y)
        return base
    base.fit(X[:cut], y[:cut])
    cal = CalibratedClassifierCV(FrozenEstimator(base), method="sigmoid")
    cal.fit(X[cut:], y[cut:])
    return cal


# ───────────────────────────── metrics ──────────────────────────────────────

def metrics(y, p, pred=None):
    from sklearn.metrics import accuracy_score, brier_score_loss, log_loss, roc_auc_score
    p = np.clip(np.asarray(p, dtype=float), 1e-6, 1 - 1e-6)
    if pred is None:
        pred = (p >= 0.5).astype(int)
    auc = float(roc_auc_score(y, p)) if len(np.unique(y)) == 2 else float("nan")
    return {
        "auc": auc,
        "brier": float(brier_score_loss(y, p)),
        "logloss": float(log_loss(y, p, labels=[0, 1])),
        "accuracy": float(accuracy_score(y, pred)),
    }


def walk_forward(ds, n_splits=N_SPLITS, deployed_path=MODEL_V2_PATH):
    from sklearn.model_selection import TimeSeriesSplit

    X, y, mp = ds["X"], ds["y"], ds["market_prob"]
    n = len(y)
    cands = make_candidates()
    names = list(cands) + [k + "+platt" for k in cands]
    oof = {k: np.full(n, np.nan) for k in names}
    oof["market_price"] = np.full(n, np.nan)
    oof["always_yes_baserate"] = np.full(n, np.nan)
    oof["deployed_model_v2"] = np.full(n, np.nan)
    fold_of = np.full(n, -1)

    deployed = None
    try:
        with open(deployed_path, "rb") as f:
            deployed = pickle.load(f)
    except Exception:
        deployed = None

    folds = []
    for k, (tr, te) in enumerate(TimeSeriesSplit(n_splits=n_splits).split(X)):
        fold_of[te] = k
        folds.append({"fold": k, "train_n": int(len(tr)), "test_n": int(len(te)),
                      "test_start": ds["timestamps"][te[0]], "test_end": ds["timestamps"][te[-1]]})
        for name, mk in cands.items():
            m = mk()
            m.fit(X[tr], y[tr])
            oof[name][te] = m.predict_proba(X[te])[:, 1]
            c = fit_calibrated(mk, X[tr], y[tr])
            oof[name + "+platt"][te] = c.predict_proba(X[te])[:, 1]
        oof["market_price"][te] = np.clip(mp[te], 1e-6, 1 - 1e-6)
        oof["always_yes_baserate"][te] = float(y[tr].mean())
        if deployed is not None:
            try:
                Xs = deployed["scaler"].transform(X[te])
                oof["deployed_model_v2"][te] = deployed["model"].predict_proba(Xs)[:, 1]
            except Exception as e:
                print(f"[WARN] deployed model scoring failed: {e}")
                deployed = None

    mask = fold_of >= 0
    results = {}
    for name, p in oof.items():
        if np.isnan(p[mask]).any():
            continue
        if name == "always_yes_baserate":
            results[name] = metrics(y[mask], p[mask], pred=np.ones(mask.sum(), dtype=int))
        else:
            results[name] = metrics(y[mask], p[mask])
        results[name]["n_oos"] = int(mask.sum())
    return results, folds, oof, mask


# ───────────────────────────── main ─────────────────────────────────────────

def print_table(results, n_total, y):
    order = ["market_price", "always_yes_baserate", "deployed_model_v2"]
    order += [k for k in results if k not in order]
    print(f"\nWalk-forward out-of-sample results (markets={n_total}, YES={int(y.sum())} "
          f"/ NO={int(len(y) - y.sum())}, YES rate={y.mean():.3f})")
    print(f"{'model':28s} {'n_oos':>6s} {'AUC':>7s} {'Brier':>8s} {'LogLoss':>8s} {'Acc':>7s}")
    for k in order:
        if k not in results:
            continue
        r = results[k]
        print(f"{k:28s} {r['n_oos']:6d} {r['auc']:7.4f} {r['brier']:8.4f} {r['logloss']:8.4f} {r['accuracy']:7.4f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="evaluate only (default)")
    ap.add_argument("--no-push", action="store_true", help="never git commit/push (default)")
    ap.add_argument("--deploy", action="store_true",
                    help="replace model_v2.pkl with the best candidate ONLY if it beats the market price")
    ap.add_argument("--push", action="store_true", help="allow git commit + push after a successful --deploy")
    ap.add_argument("--snapshot", choices=["earliest", "latest"], default="earliest")
    ap.add_argument("--splits", type=int, default=N_SPLITS)
    args = ap.parse_args(argv)

    print(f"=== ML Model Retrain + Walk-Forward Validation (V5) === {datetime.now().isoformat()}")
    history = _load_json(HISTORY_LOG, {"snapshots": [], "resolved": {}})
    live_rows, arch_rows = load_training_rows()
    print(f"market_history snapshots: {len(history.get('snapshots', []))}, "
          f"resolved markets: {len(history.get('resolved', {}))}")
    print(f"ml_training_log rows: {len(live_rows)}, archived rows: {len(arch_rows)}")

    ds = build_dataset(history, live_rows + arch_rows, snapshot=args.snapshot)
    X, y = ds["X"], ds["y"]
    print(f"Dataset: {len(y)} markets (1 row/market, {args.snapshot} snapshot), "
          f"{int(y.sum())} YES / {int(len(y) - y.sum())} NO")
    print(f"  range: {ds['timestamps'][0] if len(y) else '-'} -> {ds['timestamps'][-1] if len(y) else '-'}")
    print(f"  stats: {ds['stats']}")
    if len(y) < 200 or len(np.unique(y)) < 2:
        print("Not enough labeled markets to evaluate.")
        return 1

    results, folds, oof, mask = walk_forward(ds, n_splits=args.splits)
    for f in folds:
        print(f"  fold {f['fold']}: train {f['train_n']:5d} | test {f['test_n']:5d} | "
              f"{f['test_start'][:16]} -> {f['test_end'][:16]}")
    print_table(results, len(y), y)

    mkt = results["market_price"]
    cand_names = [k for k in results if k not in ("market_price", "always_yes_baserate", "deployed_model_v2")]
    best = min(cand_names, key=lambda k: results[k]["brier"])
    b = results[best]
    beats = (b["brier"] < mkt["brier"]) and (b["auc"] > mkt["auc"])
    print(f"\nBest candidate by OOS Brier: {best} (Brier {b['brier']:.4f}, AUC {b['auc']:.4f})")
    print(f"Market price baseline:              Brier {mkt['brier']:.4f}, AUC {mkt['auc']:.4f}")
    if beats:
        print("GATE: candidate BEATS the market price on both Brier and AUC.")
    else:
        print("GATE: candidate DOES NOT beat the market price (needs lower Brier AND higher AUC). "
              "Model will not be deployed.")

    report = {"generated_at": datetime.now().isoformat(), "n_markets": int(len(y)),
              "yes": int(y.sum()), "no": int(len(y) - y.sum()), "snapshot": args.snapshot,
              "stats": ds["stats"], "folds": folds, "results": results,
              "best_candidate": best, "beats_market": bool(beats)}
    try:
        with open(REPORT_PATH, "w") as f:
            json.dump(report, f, indent=2)
        print(f"Report written to {REPORT_PATH}")
    except Exception as e:
        print(f"[WARN] could not write report: {e}")

    # Fit best candidate on all data and save as CANDIDATE only (never deployed here).
    cands = make_candidates()
    base_name = best.replace("+platt", "")
    final = fit_calibrated(cands[base_name], X, y) if best.endswith("+platt") else cands[base_name]().fit(X, y)
    try:
        with open(CANDIDATE_PATH, "wb") as f:
            pickle.dump({"model": final, "scaler": None, "pipeline": True,
                         "trained_at": datetime.now().isoformat(), "n_samples": int(len(y)),
                         "candidate": best, "oos": b, "market_oos": mkt,
                         "beats_market": bool(beats), "features": FEAT_NAMES,
                         "version": "v5 candidate (walk-forward, 1 row/market)"}, f)
        print(f"Candidate saved to {CANDIDATE_PATH} (NOT deployed; pipeline expects RAW features)")
    except Exception as e:
        print(f"[WARN] could not save candidate: {e}")

    if not args.deploy:
        print("\nEvaluation only: model_v2.pkl unchanged, nothing committed or pushed.")
        return 0
    if not beats:
        print("\n--deploy requested but gate failed: model_v2.pkl unchanged, nothing pushed.")
        return 0
    # executor.py applies a separate scaler, then calls model.predict_proba.
    # Only uncalibrated pipeline candidates can be exported in that format.
    if not hasattr(final, "named_steps"):
        print("[WARN] calibrated candidate cannot be exported in executor's model+scaler format; not deploying.")
        return 0
    model_data = {"model": final.named_steps["clf"], "scaler": final.named_steps["scaler"],
                  "trained_at": datetime.now().isoformat(), "n_samples": int(len(y)),
                  "cv_accuracy": b["accuracy"], "oos_auc": b["auc"], "oos_brier": b["brier"],
                  "version": f"v5 ({best}, walk-forward, 1 row/market)", "features": FEAT_NAMES}
    with open(MODEL_V2_PATH, "wb") as f:
        pickle.dump(model_data, f)
    print(f"Deployed {best} to {MODEL_V2_PATH}")

    if args.push and not args.no_push:
        import subprocess
        subprocess.run(["git", "add", MODEL_V2_PATH], cwd=WORKSPACE)
        subprocess.run(["git", "commit", "-m", f"Retrain V5: {best}, {len(y)} markets, OOS AUC {b['auc']:.3f}"],
                       cwd=WORKSPACE)
        subprocess.run(["git", "push"], cwd=WORKSPACE)
    else:
        print("Not pushing (pass --push to commit/push).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
