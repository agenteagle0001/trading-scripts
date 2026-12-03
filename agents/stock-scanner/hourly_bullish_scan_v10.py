#!/usr/bin/env python3
"""Hourly bullish scan across 30 large caps. (v10 — settled-bar aware)

Changes vs v9:
- Picks the correct SIGNAL BAR. If the current session has finished (regular
  hours over + settle buffer), today's daily bar IS the signal bar. v9 always
  excluded it as "in progress", which on an after-close run meant every criterion
  was computed on the PREVIOUS session (e.g. Fri 2026-11-27, a thin
  post-Thanksgiving session) -> every VOLx landed at 0.3-0.75x and the volume
  filter killed all 30 names.
- Drops the intraday volume projection. Yahoo's intraday volume feed for the
  current session is unreliable (measured: session-volume/daily-volume ratios
  from 0.33 to 3.51 across 31 tickers, median 0.76). The settled daily bar is
  the authoritative volume source.
"""
import os
import sys
import warnings
import zoneinfo
from datetime import datetime, timezone, time as dtime, timedelta

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import yfinance as yf

TICKERS = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA", "AMD", "NFLX",
    "AVGO", "COST", "ORCL", "CRM", "ADBE", "PYPL", "INTC", "QCOM", "TXN",
    "AMAT", "MU", "IBM", "GS", "JPM", "BAC", "WFC", "V", "MA", "DIS", "KO", "PEP",
]
BENCH = "SPY"
SCAN_DIR = "/home/colton/.openclaw/workspace/agents/stock-scanner/scans"
ET = zoneinfo.ZoneInfo("America/New_York")
MARKET_OPEN = dtime(9, 30)
MARKET_CLOSE = dtime(16, 0)
SETTLE_BUFFER_MIN = 20  # minutes after close before the daily bar is trusted


def session_is_closed(now_et):
    """True if today's regular session has finished and Yahoo has had time to
    settle the daily bar."""
    if now_et.weekday() >= 5:
        return True
    cutoff = datetime.combine(now_et.date(), MARKET_CLOSE, tzinfo=ET) + timedelta(
        minutes=SETTLE_BUFFER_MIN)
    return now_et >= cutoff


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    delta = s.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / n, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def fetch(ticker):
    try:
        df = yf.Ticker(ticker).history(period="1y", auto_adjust=True)
    except Exception as e:  # noqa: BLE001
        return None, f"error: {e}"
    if df is None or len(df) < 60:
        return None, "insufficient data"
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    keep = [c for c in ("Close", "Volume") if c in df.columns]
    if "Close" not in keep:
        return None, "no Close column"
    df = df[keep].copy().dropna(subset=["Close"])
    if len(df) < 60:
        return None, "insufficient rows"
    return df, "ok"


def analyze(df, closed):
    close_all = df["Close"].astype(float)
    today = datetime.now(timezone.utc).astimezone(ET).date()
    has_today = df.index[-1].date() == today
    # Signal bar = last COMPLETED daily bar.
    partial = has_today and not closed
    close = close_all.iloc[:-1] if partial else close_all

    macd = ema(close, 12) - ema(close, 26)
    signal = ema(macd, 9)
    hist = macd - signal

    macd_now = float(macd.iloc[-1])
    sig_now = float(signal.iloc[-1])
    hist_now = float(hist.iloc[-1])
    hist_prev = float(hist.iloc[-2]) if len(hist) > 1 else hist_now

    above = macd_now > sig_now
    hist_rising = hist_now > hist_prev
    crossed_up = bool((macd.iloc[-2] <= signal.iloc[-2]) and (macd_now > sig_now)) if len(macd) > 1 else False

    if crossed_up:
        macd_dir = "BULL CROSS"
    elif above and hist_rising:
        macd_dir = "MACD>SIG (rising hist)"
    elif above:
        macd_dir = "MACD>SIG (falling hist)"
    elif hist_rising:
        macd_dir = "Below sig, hist rising"
    else:
        macd_dir = "Bearish"

    r = float(rsi(close).iloc[-1])

    if "Volume" in df.columns:
        vol = df["Volume"].astype(float)
        completed = df.iloc[:-1] if partial else df
        cvol = completed["Volume"].astype(float)
        if len(cvol) >= 21:
            vol_avg20 = float(cvol.iloc[-21:-1].mean())
            vol_now = float(cvol.iloc[-1])
            vol_ratio = vol_now / vol_avg20 if vol_avg20 > 0 else np.nan
        else:
            vol_now = float(cvol.iloc[-1]) if len(cvol) else float("nan")
            vol_avg20 = float("nan")
            vol_ratio = float("nan")
    else:
        vol_now = float("nan")
        vol_avg20 = float("nan")
        vol_ratio = float("nan")

    price = float(close_all.iloc[-1])
    ret_20 = float(close.iloc[-1] / close.iloc[-21] - 1) * 100 if len(close) > 21 else float("nan")

    return {
        "price": price,
        "rsi": r,
        "macd": macd_now,
        "signal": sig_now,
        "hist": hist_now,
        "hist_rising": hist_rising,
        "macd_dir": macd_dir,
        "macd_pass": bool(crossed_up or (above and hist_rising)),
        "rsi_pass": 40 <= r <= 70,
        "vol_now": vol_now,
        "vol_avg20": vol_avg20,
        "vol_ratio": vol_ratio,
        "vol_pass": (not np.isnan(vol_ratio)) and vol_ratio > 1.2,
        "ret_20": ret_20,
        "signal_date": str(close.index[-1].date()),
        "price_date": str(df.index[-1].date()),
    }


def main():
    now_et = datetime.now(timezone.utc).astimezone(ET)
    closed = session_is_closed(now_et)

    bench_df, bstat = fetch(BENCH)
    if bench_df is None:
        print(f"BENCHMARK FAIL: {bstat}")
        return 2
    bench = analyze(bench_df, closed)
    bench_ret = bench["ret_20"]
    bench_price = bench["price"]

    rows, errors = [], []
    for t in TICKERS:
        df, stat = fetch(t)
        if df is None:
            errors.append(f"{t}: {stat}")
            continue
        try:
            a = analyze(df, closed)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{t}: analyze error {e}")
            continue
        rs_pct = (a["ret_20"] - bench_ret) if not np.isnan(a["ret_20"]) else float("nan")
        a["rs_pct"] = rs_pct
        a["rs_pass"] = (not np.isnan(rs_pct)) and rs_pct > 0
        a["sym"] = t

        score = 0.0
        if a["macd_pass"]:
            score += 40
            if a["macd_dir"] == "BULL CROSS":
                score += 10
        if a["rsi_pass"]:
            score += 20
            if 50 <= a["rsi"] <= 62:
                score += 8
            elif 45 <= a["rsi"] <= 68:
                score += 4
        if a["vol_pass"]:
            score += 25
            score += min(float(a["vol_ratio"]) - 1.2, 1.8) * 5
        if a["rs_pass"]:
            score += 15
            score += min(max(rs_pct, 0) / 5.0, 6.0)
        a["score"] = round(score, 2)
        rows.append(a)

    rows.sort(key=lambda r: r["score"], reverse=True)
    passers = [r for r in rows if r["macd_pass"] and r["rsi_pass"] and r["vol_pass"] and r["rs_pass"]]

    seen, top = set(), []
    for r in passers + rows:
        if r["sym"] in seen:
            continue
        seen.add(r["sym"])
        top.append(r)
        if len(top) == 5:
            break

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    os.makedirs(SCAN_DIR, exist_ok=True)
    out_path = os.path.join(SCAN_DIR, f"{ts}_bullish.txt")

    lines = []
    lines.append(f"BULLISH STOCK SCAN — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append(f"Benchmark: {BENCH} price ${bench_price:.2f} | 20d ret {bench_ret:+.2f}% | signal bar {bench['signal_date']}")
    lines.append(f"Universe: {len(TICKERS)} large caps | Full-criteria passes: {len(passers)}")
    lines.append(f"Session state: {'CLOSED (settled bar used)' if closed else 'IN PROGRESS (last completed bar used)'}")
    lines.append("=" * 78)
    lines.append("")
    lines.append("TOP 5 BY COMBINED SCORE")
    lines.append("-" * 78)
    for i, r in enumerate(top, 1):
        lines.append(f"{i}. {r['sym']:<6} ${r['price']:>9.2f}   RSI {r['rsi']:>5.1f}   RS vs {BENCH} {r['rs_pct']:>+6.2f}%   {r['macd_dir']}")
        lines.append(
            f"     MACD {r['macd']:+.3f} / signal {r['signal']:+.3f} / hist {r['hist']:+.4f}"
            f" | vol {r['vol_ratio']:.2f}x 20d avg | 20d ret {r['ret_20']:+.2f}%"
            f" | score {r['score']:.1f} | signal bar {r['signal_date']}"
        )
        checks = [("MACD", r["macd_pass"]), ("RSI", r["rsi_pass"]),
                  ("VOL", r["vol_pass"]), ("RS", r["rs_pass"])]
        lines.append("     checks: " + "  ".join(f"{k}={'Y' if v else 'N'}" for k, v in checks))
    lines.append("")
    lines.append("=" * 78)
    lines.append("FULL RANKING (all 30)")
    lines.append("-" * 78)
    lines.append(f"{'SYM':<7}{'PRICE':>10}{'RSI':>7}{'RS%':>8}{'VOLx':>7}{'20D%':>8}{'MACD':>22}{'SCORE':>8}  PASS")
    for r in rows:
        mdir = {"BULL CROSS": "BULL CROSS", "MACD>SIG (rising hist)": "MACD>SIG rising",
                "MACD>SIG (falling hist)": "MACD>SIG falling",
                "Below sig, hist rising": "below sig,hist up",
                "Bearish": "bearish"}.get(r["macd_dir"], r["macd_dir"])
        npass = sum([r["macd_pass"], r["rsi_pass"], r["vol_pass"], r["rs_pass"]])
        lines.append(
            f"{r['sym']:<7}{r['price']:>10.2f}{r['rsi']:>7.1f}{r['rs_pct']:>+8.2f}{r['vol_ratio']:>7.2f}"
            f"{r['ret_20']:>+8.2f}{mdir:>22}{r['score']:>8.1f}  {npass}/4"
        )
    if errors:
        lines.append("")
        lines.append("DATA ISSUES: " + "; ".join(errors))
    lines.append("")
    lines.append("Signal bar = last COMPLETED daily bar (today's settled bar once the close is done).")
    lines.append("VOLx = signal-bar volume vs its trailing 20d avg (excluding the bar itself).")
    lines.append("Method: daily bars, yfinance. MACD(12,26,9) EMA; RSI(14) Wilder; vol vs 20d SMA;")
    lines.append("RS = 20d return minus SPY 20d return. Score: MACD 40(+10 cross) + RSI 20(+8 sweet) + VOL 25(+9) + RS 15(+6).")
    lines.append("Note: Yahoo's intraday volume feed for the live session is unreliable (ratios 0.33-3.51 vs daily bars);")
    lines.append("      only settled daily-bar volume is used. No web/HTML content was consulted.")

    text = "\n".join(lines)
    # Write atomically. The bridge reads the newest scan file, and a reader
    # that opens the file between the truncate and the write sees a
    # truncated scan - which parses as "no passers" and silently blinds the
    # trader for that tick. Write to a temp file in the same directory and
    # rename: the reader sees either the old file or the complete new one.
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w") as f:
        f.write(text + "\n")
    os.replace(tmp_path, out_path)
    print(text)
    print(f"\n[SAVED] {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
