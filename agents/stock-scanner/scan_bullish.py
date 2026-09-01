#!/usr/bin/env python3
"""Bullish hourly scan — 30 large caps.
Computes MACD, RSI(14), volume ratio vs 20d avg, and 20d RS vs SPY.
"""
import sys
import json
import math
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd
import yfinance as yf

TICKERS = [
    "AAPL","MSFT","GOOGL","AMZN","NVDA","META","TSLA","AMD","NFLX","AVGO",
    "COST","ORCL","CRM","ADBE","PYPL","INTC","QCOM","TXN","AMAT","MU",
    "IBM","GS","JPM","BAC","WFC","V","MA","DIS","KO","PEP",
]
BENCH = "SPY"

def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()

def macd(close):
    e12 = ema(close, 12)
    e26 = ema(close, 26)
    line = e12 - e26
    sig = ema(line, 9)
    hist = line - sig
    return line, sig, hist

def rsi(close, n=14):
    delta = close.diff()
    up = delta.clip(lower=0).ewm(alpha=1/n, adjust=False).mean()
    dn = (-delta.clip(upper=0)).ewm(alpha=1/n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return 100 - (100 / (1 + rs))

def fetch_one(tkr):
    try:
        df = yf.download(tkr, period="6mo", interval="1d",
                         progress=False, auto_adjust=True, threads=False)
        if df is None or df.empty or len(df) < 60:
            return tkr, None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]
        return tkr, df
    except Exception as e:
        return tkr, None

def main():
    tickers = TICKERS + [BENCH]
    data = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_one, t): t for t in tickers}
        for f in as_completed(futs):
            tkr, df = f.result()
            if df is not None:
                data[tkr] = df

    spy = data.get(BENCH)
    if spy is None or len(spy) < 60:
        print("FATAL: could not load SPY benchmark", file=sys.stderr)
        sys.exit(1)

    spy_ret_20 = spy["Close"].iloc[-1] / spy["Close"].iloc[-21] - 1.0
    spy_vol_avg_20 = spy["Volume"].iloc[-20:].mean()

    results = []
    for tkr in TICKERS:
        df = data.get(tkr)
        if df is None or len(df) < 60:
            continue
        c = df["Close"].iloc[-1]
        # Use last *complete* session's volume (today's bar is intraday/incomplete)
        v = df["Volume"].iloc[-2]
        v_avg20 = df["Volume"].iloc[-22:-2].mean()
        if v_avg20 <= 0 or math.isnan(v_avg20):
            continue

        ml, ms, mh = macd(df["Close"])
        # Use last *complete* session's MACD state (today's bar is incomplete)
        ml_v, ms_v, mh_v = ml.iloc[-2], ms.iloc[-2], mh.iloc[-2]
        ml_p, ms_p, mh_p = ml.iloc[-3], ms.iloc[-3], mh.iloc[-3]

        # MACD bull cross OR line>signal with histogram turning up
        macd_cross = (ml_p <= ms_p) and (ml_v > ms_v)
        macd_above_turning_up = (ml_v > ms_v) and (mh_v > mh_p) and (mh_v > 0 or mh_p <= 0)
        macd_bull = macd_cross or macd_above_turning_up

        rsi_v = rsi(df["Close"]).iloc[-2]
        vol_ratio = v / v_avg20
        # 20d return through last *complete* session
        ret_20 = df["Close"].iloc[-2] / df["Close"].iloc[-22] - 1.0
        rs_vs_spy_pct = (ret_20 - spy_ret_20) * 100.0

        # Filters
        if not macd_bull: continue
        if not (40 <= rsi_v <= 70): continue
        if vol_ratio <= 1.2: continue
        if rs_vs_spy_pct <= 0: continue

        # Composite score (higher = better)
        # weights: rs_vs_spy 40%, vol_ratio 25%, rsi mid-bias 20%, macd_mom 15%
        macd_mom = max(mh_v, 0.0)
        rsi_bias = 1 - abs(rsi_v - 55) / 55  # peaks at 55, falls to 0 at 0/110
        score = (
            0.40 * max(min(rs_vs_spy_pct, 20.0), 0.0) / 20.0 * 100 +
            0.25 * max(min((vol_ratio - 1.2) / 1.8, 1.0), 0.0) * 100 +
            0.20 * max(rsi_bias, 0.0) * 100 +
            0.15 * max(min(macd_mom * 10.0, 10.0), 0.0) * 10
        )

        macd_dir = "cross↑" if macd_cross else ("above↑" if macd_above_turning_up else "flat")

        results.append({
            "symbol": tkr,
            "price": float(c),
            "rsi": float(rsi_v),
            "vol_ratio": float(vol_ratio),
            "rs_vs_spy_pct": float(rs_vs_spy_pct),
            "macd_hist": float(mh_v),
            "macd_dir": macd_dir,
            "score": float(score),
        })

    results.sort(key=lambda r: r["score"], reverse=True)
    top5 = results[:5]

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d_%H%M")
    out_path = f"/home/colton/.openclaw/workspace/agents/stock-scanner/scans/{stamp}_bullish.txt"

    lines = []
    lines.append(f"# Bullish Stock Scan — {now.isoformat()}")
    lines.append(f"# Universe: {len(TICKERS)} large caps | Benchmark: SPY 20d return = {spy_ret_20*100:.2f}%")
    lines.append("# Filters: MACD bull, RSI 40-70, Vol>1.2x 20d avg, RS vs SPY > 0")
    lines.append(f"# Passed filters: {len(results)} of {len(TICKERS)}")
    lines.append("")
    lines.append("## Top 5 by composite score")
    lines.append(f"{'Sym':<6}{'Price':>10}{'RSI':>7}{'Vol×':>7}{'RS%':>8}{'MACD':>9}{'Score':>8}")
    for r in top5:
        lines.append(f"{r['symbol']:<6}{r['price']:>10.2f}{r['rsi']:>7.2f}{r['vol_ratio']:>7.2f}"
                     f"{r['rs_vs_spy_pct']:>8.2f}{r['macd_dir']:>9}{r['score']:>8.2f}")

    lines.append("")
    lines.append("## All qualifying setups")
    lines.append(f"{'Sym':<6}{'Price':>10}{'RSI':>7}{'Vol×':>7}{'RS%':>8}{'MACD':>9}{'Score':>8}")
    for r in results:
        lines.append(f"{r['symbol']:<6}{r['price']:>10.2f}{r['rsi']:>7.2f}{r['vol_ratio']:>7.2f}"
                     f"{r['rs_vs_spy_pct']:>8.2f}{r['macd_dir']:>9}{r['score']:>8.2f}")

    text = "\n".join(lines) + "\n"

    with open(out_path, "w") as f:
        f.write(text)

    print(text)
    print(f"# saved: {out_path}", file=sys.stderr)

if __name__ == "__main__":
    main()
