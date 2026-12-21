#!/usr/bin/env python3
"""Tests for the V5 Kalshi retrain/validation pipeline and training-log retention.

Run: cd kalshi && python3 test_kalshi_retrain.py   (pytest not installed on this host)
All fixtures use temp paths; nothing touches the real logs, model, or git.
"""
import json
import os
import pickle
import sys
from datetime import datetime, timedelta

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/home/colton/.openclaw/workspace")

import retrain_from_log as R


def _ts(i):
    # Anchor relative to today so fixtures never go stale.
    base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=30)
    return (base + timedelta(minutes=15 * i)).isoformat()


def _row(ticker, i, price=0.5, orderbook=True, **kw):
    r = {"ticker": ticker, "timestamp": _ts(i), "fair_prob": 0.5, "kalshi_prob": price,
         "momentum_15min": 0.0, "momentum_45min": 0.0, "tte_minutes": 70.0}
    if orderbook:
        r.update({"kraken_ofi": 0.1, "kalshi_yes_spread": price, "kalshi_yes_depth_ratio": 1.2})
    r.update(kw)
    return r


def _history(n=60):
    snaps, res = [], {}
    for i in range(n):
        t = f"M{i}"
        snaps.append(_row(t, i, price=0.3 + 0.4 * (i % 2)))
        res[t] = "yes" if i % 2 else "no"
    return {"snapshots": snaps, "resolved": res}


def test_one_row_per_market_and_history_labels_for_untraded_markets():
    h = _history(60)
    # training log: several rows per market, NONE carry a result (never traded)
    tl = []
    for i in range(60):
        for k in range(3):
            r = _row(f"M{i}", i, price=0.5)
            r["timestamp"] = (datetime.fromisoformat(_ts(i)) + timedelta(minutes=5 * k)).isoformat()
            tl.append(r)
    ds = R.build_dataset(h, tl)
    assert len(ds["y"]) == 60
    assert len(set(ds["tickers"])) == 60
    # labels come from market_history resolved map, balanced 50/50
    assert ds["y"].sum() == 30
    # earliest snapshot chosen: market_history price, not later training rows (0.5)
    assert set(np.round(ds["market_prob"], 3)) == {0.3, 0.7}


def test_rows_without_orderbook_features_are_skipped_and_sorted_chronologically():
    h = _history(10)
    h["snapshots"].append(_row("OLD", -5, orderbook=False))
    h["resolved"]["OLD"] = "yes"
    h["snapshots"] = list(reversed(h["snapshots"]))  # unsorted input
    ds = R.build_dataset(h)
    assert "OLD" not in ds["tickers"]
    assert ds["stats"]["skipped_no_orderbook_features"] == 1
    assert ds["timestamps"] == sorted(ds["timestamps"])


def test_unresolved_and_void_results_excluded():
    h = _history(5)
    h["snapshots"].append(_row("U", 6))
    h["snapshots"].append(_row("V", 7))
    h["resolved"]["V"] = "void"
    ds = R.build_dataset(h)
    assert len(ds["y"]) == 5


def test_training_log_fills_markets_missing_from_history():
    h = _history(5)
    h["resolved"]["X"] = "no"
    tl = [_row("X", 9)]
    ds = R.build_dataset(h, tl)
    assert "X" in ds["tickers"]
    assert ds["stats"]["training_rows_used_as_fill"] == 1


def test_depth_ratio_garbage_is_clipped():
    f = R.featurize(_row("A", 0, kalshi_yes_depth_ratio=1.8e16))
    assert f[R.FEAT_NAMES.index("kalshi_depth_ratio")] == 100.0


def test_walk_forward_scaler_fit_on_train_fold_only(monkeypatch):
    from sklearn.preprocessing import StandardScaler
    h = _history(320)
    ds = R.build_dataset(h)
    seen = []
    orig = StandardScaler.fit

    def spy(self, X, y=None, **kw):
        seen.append(len(X))
        return orig(self, X, y, **kw)

    monkeypatch.setattr(StandardScaler, "fit", spy)
    results, folds, oof, mask = R.walk_forward(ds, n_splits=3, deployed_path="/nonexistent.pkl")
    n = len(ds["y"])
    assert seen, "scaler was never fit"
    assert max(seen) < n, "scaler must never be fit on the full dataset"
    # test folds are strictly after their training data
    assert folds[0]["train_n"] < folds[-1]["train_n"]
    for k in ("market_price", "always_yes_baserate", "logreg_C0.1", "logreg_C0.1+platt"):
        assert k in results
        for m in ("auc", "brier", "logloss", "accuracy"):
            assert m in results[k]


def test_always_yes_baseline_accuracy_is_yes_rate():
    h = _history(320)
    ds = R.build_dataset(h)
    results, folds, oof, mask = R.walk_forward(ds, n_splits=3, deployed_path="/nonexistent.pkl")
    assert abs(results["always_yes_baserate"]["accuracy"] - ds["y"][mask].mean()) < 1e-9


class MP:
    """Tiny monkeypatch stand-in (setattr, undone by undo())."""
    def __init__(self):
        self._saved = []

    def setattr(self, obj, name, value):
        self._saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._saved):
            setattr(obj, name, old)
        self._saved = []


def _patch_paths(monkeypatch, tmp_path, h):
    hp = tmp_path / "market_history.json"
    hp.write_text(json.dumps(h))
    tl = tmp_path / "ml_training_log.json"
    tl.write_text(json.dumps({"signals": []}))
    model = tmp_path / "model_v2.pkl"
    model.write_bytes(b"ORIGINAL")
    monkeypatch.setattr(R, "HISTORY_LOG", str(hp))
    monkeypatch.setattr(R, "TRAINING_LOG", str(tl))
    monkeypatch.setattr(R, "TRAINING_ARCHIVE", str(tmp_path / "archive.jsonl"))
    monkeypatch.setattr(R, "MODEL_V2_PATH", str(model))
    monkeypatch.setattr(R, "CANDIDATE_PATH", str(tmp_path / "cand.pkl"))
    monkeypatch.setattr(R, "REPORT_PATH", str(tmp_path / "report.json"))

    def no_git(*a, **k):
        raise AssertionError("git must not be invoked")
    import subprocess
    monkeypatch.setattr(subprocess, "run", no_git)
    return model


def test_default_run_does_not_touch_model_or_git(monkeypatch, tmp_path):
    model = _patch_paths(monkeypatch, tmp_path, _history(320))
    assert R.main(["--splits", "3"]) == 0
    assert model.read_bytes() == b"ORIGINAL"
    assert (tmp_path / "report.json").exists()


def test_deploy_blocked_when_candidate_does_not_beat_market(monkeypatch, tmp_path):
    model = _patch_paths(monkeypatch, tmp_path, _history(320))
    monkeypatch.setattr(R, "walk_forward", lambda ds, n_splits=5, deployed_path=None: (
        {"market_price": {"auc": 0.80, "brier": 0.19, "logloss": 0.5, "accuracy": 0.7, "n_oos": 10},
         "always_yes_baserate": {"auc": 0.5, "brier": 0.25, "logloss": 0.69, "accuracy": 0.5, "n_oos": 10},
         "logreg_C0.1": {"auc": 0.70, "brier": 0.22, "logloss": 0.6, "accuracy": 0.6, "n_oos": 10}},
        [], {}, np.ones(len(ds["y"]), dtype=bool)))
    assert R.main(["--deploy", "--push"]) == 0
    assert model.read_bytes() == b"ORIGINAL"


def test_deploy_writes_executor_compatible_model_when_gate_passes(monkeypatch, tmp_path):
    model = _patch_paths(monkeypatch, tmp_path, _history(320))
    monkeypatch.setattr(R, "walk_forward", lambda ds, n_splits=5, deployed_path=None: (
        {"market_price": {"auc": 0.70, "brier": 0.20, "logloss": 0.5, "accuracy": 0.7, "n_oos": 10},
         "always_yes_baserate": {"auc": 0.5, "brier": 0.25, "logloss": 0.69, "accuracy": 0.5, "n_oos": 10},
         "logreg_C0.1": {"auc": 0.75, "brier": 0.19, "logloss": 0.6, "accuracy": 0.7, "n_oos": 10}},
        [], {}, np.ones(len(ds["y"]), dtype=bool)))
    assert R.main(["--deploy"]) == 0
    md = pickle.load(open(model, "rb"))
    Xs = md["scaler"].transform([R.featurize(_row("Z", 0))])
    assert md["model"].predict_proba(Xs).shape == (1, 2)


# ─── executor rolling-cap retention ─────────────────────────────────────────

def test_executor_archives_rows_evicted_by_cap(monkeypatch, tmp_path):
    import executor
    tl = tmp_path / "ml_training_log.json"
    arch = tmp_path / "archive.jsonl"
    rows = [{"timestamp": _ts(i), "ticker": f"T{i}", "result": "yes" if i % 2 else "no"} for i in range(10)]
    tl.write_text(json.dumps({"signals": rows}))
    monkeypatch.setattr(executor, "TRAINING_LOG", str(tl))
    monkeypatch.setattr(executor, "TRAINING_ARCHIVE", str(arch))
    monkeypatch.setattr(executor, "TRAINING_LOG_CAP", 10)
    executor.log_signal({"ticker": "NEW"})
    live = json.loads(tl.read_text())["signals"]
    assert len(live) == 10 and live[-1]["ticker"] == "NEW"
    archived = [json.loads(l) for l in arch.read_text().splitlines()]
    assert [a["ticker"] for a in archived] == ["T0"]
    assert "result" in archived[0], "resolved rows must survive eviction"


def test_executor_keeps_rows_if_archive_fails(monkeypatch, tmp_path):
    import executor
    tl = tmp_path / "ml_training_log.json"
    rows = [{"timestamp": _ts(i), "ticker": f"T{i}"} for i in range(10)]
    tl.write_text(json.dumps({"signals": rows}))
    monkeypatch.setattr(executor, "TRAINING_LOG", str(tl))
    monkeypatch.setattr(executor, "TRAINING_ARCHIVE", str(tmp_path / "no_such_dir" / "archive.jsonl"))
    monkeypatch.setattr(executor, "TRAINING_LOG_CAP", 10)
    executor.log_signal({"ticker": "NEW"})
    live = json.loads(tl.read_text())["signals"]
    assert len(live) == 11 and live[0]["ticker"] == "T0"


if __name__ == "__main__":
    import inspect
    import tempfile
    from pathlib import Path

    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        with tempfile.TemporaryDirectory() as d:
            kwargs = {}
            params = inspect.signature(fn).parameters
            if "monkeypatch" in params:
                kwargs["monkeypatch"] = MP()
            if "tmp_path" in params:
                kwargs["tmp_path"] = Path(d)
            try:
                fn(**kwargs)
                print(f"PASS {name}")
            except Exception as e:
                failed += 1
                import traceback; traceback.print_exc(); print(f"FAIL {name}: {type(e).__name__}: {e}")
            finally:
                if "monkeypatch" in kwargs:
                    kwargs["monkeypatch"].undo()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
