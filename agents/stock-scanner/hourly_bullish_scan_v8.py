#!/usr/bin/env python3
"""Hourly bullish scan across 30 large caps.

Criteria:
- MACD bull cross on daily, or MACD > signal with histogram rising
- RSI 40-70
- Volume > 1.2x 20-day average
- Relative strength vs SPY positive

Scores by combined strength; reports top 5.
"""
import os
import sys
import warnings
from datetime import datetime, timezone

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
# Minimum minutes into the session before a linear volume projection is
# meaningful. Below this the projection is noise, not information.
MIN_PROJECTION_MINUTES = 45


def fmt_ratio(x, width=None, suffix="x"):
    """Format a ratio for display; NaN means 'not meaningful right now'."""
    if x is None or (isinstance(x, float) and np.isnan(x)):
        s = "n/a"
    else:
        s = f"{x:.2f}{suffix}"
    return s.rjust(width) if width else s


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    delta = s.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / n, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100 - (100 / (1 + rs))
    return out.fillna(50.0)


def fetch(ticker):
    """Return (df, status). df has flat columns Close/Volume."""
    try:
        # auto_adjust=True: split/dividend-adjusted closes for indicators.
        # The most recent bar still equals the raw market close.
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
    df = df[keep].copy()
    df = df.dropna(subset=["Close"])
    if len(df) < 60:
        return None, "insufficient rows"
    return df, "ok"


def analyze(df):
    # Signal bar = last COMPLETED daily bar. If today's session is still in
    # progress, its bar is partial and must NOT feed MACD/RSI/returns: an
    # intraday partial bar makes the same "daily" cross appear and vanish
    # within a session (DIS went 4/4 -> 3/4 across one afternoon on this).
    # Volume already used the completed bar; now every criterion agrees.
    today = datetime.now(timezone.utc).astimezone(
        __import__("zoneinfo").ZoneInfo("America/New_York")).date()
    close_all = df["Close"].astype(float)
    partial = df.index[-1].date() == today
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

    # Volume: today's bar is a partial session mid-day, so its volume is not
    # comparable to full-day averages. Use the last COMPLETED daily bar for the
    # volume signal, and separately project today's volume to a full-day number.
    if "Volume" in df.columns:
        vol = df["Volume"].astype(float)
        completed = df.iloc[:-1] if partial else df
        cvol = completed["Volume"].astype(float)
        if len(cvol) >= 21:
            vol_avg20 = float(cvol.iloc[-21:-1].mean())
            vol_now = float(cvol.iloc[-1])
            vol_ratio = vol_now / vol_avg20 if vol_avg20 > 0 else np.nan
            # Projected full-day volume for the in-progress session.
            # A linear projection is only meaningful once enough of the session
            # has elapsed: at 2 minutes in, frac=0.005 and the projection
            # multiplies a sliver of volume by ~195x (reported 25x for AVGO).
            # Below the threshold, and whenever today's bar is not in progress,
            # the projection is meaningless -> NaN. VOLx stays the real signal.
            ny_now = datetime.now(timezone.utc).astimezone(
                __import__("zoneinfo").ZoneInfo("America/New_York"))
            mins_elapsed = max(0.0, ny_now.hour * 60 + ny_now.minute - 570)
            frac = min(1.0, mins_elapsed / 390.0)
            if partial and mins_elapsed >= MIN_PROJECTION_MINUTES and vol_avg20 > 0:
                proj_ratio = (float(vol.iloc[-1]) / frac) / vol_avg20
            else:
                proj_ratio = float("nan")
        else:
            vol_now = float(vol.iloc[-1])
            vol_ratio = float("nan")
            proj_ratio = float("nan")
    else:
        vol_now = float("nan")
        vol_ratio = float("nan")
        proj_ratio = float("nan")

    price = float(close_all.iloc[-1])   # live price (used for sizing/reporting)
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
        "vol_ratio": vol_ratio,
        "proj_ratio": proj_ratio,
        "vol_pass": (not np.isnan(vol_ratio)) and vol_ratio > 1.2,
        "ret_20": ret_20,
        "last_date": str(close.index[-1].date()),   # signal bar (last completed session)
        "signal_date": str(close.index[-1].date()),
        "price_date": str(df.index[-1].date()),
    }


def main():
    bench_df, bstat = fetch(BENCH)
    if bench_df is None:
        print(f"BENCHMARK FAIL: {bstat}")
        return 2
    bench = analyze(bench_df)
    bench_ret = bench["ret_20"]
    bench_price = bench["price"]
    bench_date = bench["last_date"]

    rows = []
    errors = []
    for t in TICKERS:
        df, stat = fetch(t)
        if df is None:
            errors.append(f"{t}: {stat}")
            continue
        try:
            a = analyze(df)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{t}: analyze error {e}")
            continue
        rs_pct = (a["ret_20"] - bench_ret) if not np.isnan(a["ret_20"]) else float("nan")
        a["rs_pct"] = rs_pct
        a["rs_pass"] = (not np.isnan(rs_pct)) and rs_pct > 0
        a["sym"] = t

        # Combined score
        score = 0.0
        if a["macd_pass"]:
            score += 40
            if a["macd_dir"] == "BULL CROSS":
                score += 10
        if a["rsi_pass"]:
            score += 20
            # reward RSI in 50-62 sweet spot
            if 50 <= a["rsi"] <= 62:
                score += 8
            elif 45 <= a["rsi"] <= 68:
                score += 4
        if a["vol_pass"]:
            score += 25
            score += min(float(a["vol_ratio"]) - 1.2, 1.8) * 5  # up to +9
        if a["rs_pass"]:
            score += 15
            score += min(max(rs_pct, 0) / 5.0, 6.0)  # up to +6
        a["score"] = round(score, 2)
        rows.append(a)

    rows.sort(key=lambda r: r["score"], reverse=True)

    # Top 5 by score, but prefer full-criteria passes
    passers = [r for r in rows if r["macd_pass"] and r["rsi_pass"] and r["vol_pass"] and r["rs_pass"]]
    seen = set()
    top = []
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
    lines.append(f"Benchmark: {BENCH} price ${bench_price:.2f} | 20d ret {bench_ret:+.2f}% | signal bar {bench_date}")
    lines.append(f"Universe: {len(TICKERS)} large caps | Full-criteria passes: {len(passers)}")
    lines.append("=" * 78)
    lines.append("")
    lines.append("TOP 5 BY COMBINED SCORE")
    lines.append("-" * 78)
    for i, r in enumerate(top, 1):
        lines.append(f"{i}. {r['sym']:<6} ${r['price']:>9.2f}   RSI {r['rsi']:>5.1f}   RS vs {BENCH} {r['rs_pct']:>+6.2f}%   {r['macd_dir']}")
        lines.append(
            f"     MACD {r['macd']:+.3f} / signal {r['signal']:+.3f} / hist {r['hist']:+.4f}"
            f" | vol {fmt_ratio(r['vol_ratio'])} 20d avg (proj {fmt_ratio(r['proj_ratio'])})"
            f" | 20d ret {r['ret_20']:+.2f}%"
            f" | score {r['score']:.1f} | signal bar {r['signal_date']} | live px {r['price_date']}"
        )
        checks = [
            ("MACD", r["macd_pass"]),
            ("RSI", r["rsi_pass"]),
            ("VOL", r["vol_pass"]),
            ("RS", r["rs_pass"]),
        ]
        lines.append("     checks: " + "  ".join(f"{k}={'Y' if v else 'N'}" for k, v in checks))
    lines.append("")
    lines.append("=" * 78)
    lines.append("FULL RANKING (all 30)")
    lines.append("-" * 78)
    lines.append(f"{'SYM':<7}{'PRICE':>10}{'RSI':>7}{'RS%':>8}{'VOLx':>7}{'PROJx':>7}{'20D%':>8}{'MACD':>22}{'SCORE':>8}  PASS")
    for r in rows:
        mdir = {"BULL CROSS": "BULL CROSS", "MACD>SIG (rising hist)": "MACD>SIG rising",
                "MACD>SIG (falling hist)": "MACD>SIG falling",
                "Below sig, hist rising": "below sig,hist up",
                "Bearish": "bearish"}.get(r["macd_dir"], r["macd_dir"])
        npass = sum([r["macd_pass"], r["rsi_pass"], r["vol_pass"], r["rs_pass"]])
        lines.append(
            f"{r['sym']:<7}{r['price']:>10.2f}{r['rsi']:>7.1f}{r['rs_pct']:>+8.2f}{fmt_ratio(r['vol_ratio'], 7, '')}"
            f"{fmt_ratio(r['proj_ratio'], 7, '')}{r['ret_20']:>+8.2f}{mdir:>22}{r['score']:>8.1f}  {npass}/4"
        )
    if errors:
        lines.append("")
        lines.append("DATA ISSUES: " + "; ".join(errors))
    lines.append("")
    lines.append("Signal bar = last COMPLETED daily bar (today's in-progress bar is excluded from all criteria).")
    lines.append("VOLx = last COMPLETED daily bar volume vs its trailing 20d avg.")
    lines.append("PROJx = today's partial volume projected to a full session vs 20d avg (informational only; n/a until 45 min into the session).")
    lines.append("Method: daily bars, yfinance. MACD(12,26,9) EMA; RSI(14) Wilder; vol vs 20d SMA;")
    lines.append("RS = 20d return minus SPY 20d return. Score: MACD 40(+10 cross) + RSI 20(+8 sweet) + VOL 25(+9) + RS 15(+6).")

    text = "\n".join(lines)
    with open(out_path, "w") as f:
        f.write(text + "\n")
    print(text)
    print(f"\n[SAVED] {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
