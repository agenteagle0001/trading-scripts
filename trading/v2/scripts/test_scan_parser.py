#!/usr/bin/env python3
"""Regression test: the bullish-scan file format must stay parseable by the
rsi_stock bridge.

Why this exists
---------------
This bug class has hit us twice:

  * 2026-11-02 — scanner switched from legacy "MRVS" flags to "Pass YES/NO".
    The bridge only understood legacy, returned [] on every scan, and the
    system took ZERO stock entries until it was fixed.
  * 2026-11-12 — scanner switched again, to a trailing "N/4" pass column.
    The bridge's dual-format parser did not understand "4/4", so it again
    returned [] on every scan. 19 scan files containing real 4/4 setups
    (AMD, AVGO, DIS) were silently ignored for 8 days.

Both times the failure was SILENT: the trader ran fine, logged "tick
complete", and simply never bought anything. A parser that understands
three formats is not enough — the formats have to be pinned by a test.

Run:  python3 trading/v2/scripts/test_scan_parser.py
Exit code 0 = pass, 1 = fail.
"""
import contextlib
import glob
import io
import json
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
WORKSPACE = os.path.dirname(os.path.dirname(V2_DIR))
SCAN_DIR = os.path.join(WORKSPACE, "agents", "stock-scanner", "scans")
sys.path.insert(0, V2_DIR)

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "rsi_stock", os.path.join(V2_DIR, "strategies", "rsi_stock.py")
)
rsi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rsi)

_STRAT = None
for _name in dir(rsi):
    _obj = getattr(rsi, _name)
    if isinstance(_obj, type) and hasattr(_obj, "_read_scanner_qualified"):
        _STRAT = _obj
        break
if _STRAT is None:
    print("FAIL: could not locate a strategy with _read_scanner_qualified")
    sys.exit(1)

# Row shape of the current (v8) scanner format:
#   SYM PRICE RSI RS% VOLx PROJx 20D% MACD... SCORE N/4
V8_ROW = re.compile(
    r"^([A-Z]{1,5})\s+([\d.]+)\s+([\d.]+)\s+([+-][\d.]+)\s+([\d.]+)\s+([\d.]+)"
    r"\s+([+-][\d.]+)\s+(.+?)\s+([\d.]+)\s+(\d)/4$"
)

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


def parse_via_bridge(path):
    """Run the real bridge parser against a single scan file."""
    tmp = tempfile.mkdtemp()
    shutil.copy(path, tmp)
    old_dir, old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
    rsi.SCAN_DIR = tmp
    rsi.MAX_SCAN_AGE_HOURS = 10 ** 6  # bypass staleness guard for the test
    try:
        strat = _STRAT.__new__(_STRAT)
        return strat._read_scanner_qualified()
    finally:
        rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = old_dir, old_max
        shutil.rmtree(tmp, ignore_errors=True)


def expected_from_file(path):
    """Names the file itself marks as 4/4 (ground truth, read independently)."""
    out = []
    with open(path) as fh:
        for line in fh:
            m = V8_ROW.match(line.rstrip())
            if m and int(m.group(10)) == 4:
                out.append((m.group(1), float(m.group(9))))
    return sorted(out)


print("== 1. bridge parses every historical scan file exactly as the file says ==")
files = sorted(glob.glob(os.path.join(SCAN_DIR, "*_bullish.txt")))
if not files:
    print(f"FAIL  no scan files found in {SCAN_DIR}")
    failures.append("scan files present")

checked = 0
mismatch = []
for path in files:
    want = expected_from_file(path)
    if not want:
        continue
    checked += 1
    got = sorted((s, sc) for s, sc, _ in parse_via_bridge(path))
    if got != want:
        mismatch.append((os.path.basename(path), want, got))
check(
    f"{checked} scan files with a 4/4 name parse to exactly that name",
    not mismatch,
    f"first mismatch: {mismatch[0]}" if mismatch else "",
)

print("== 2. all three historical formats are still understood ==")
# Legacy MRVS format (pre-2026-11)
legacy = (
    "FULL RANKING\n"
    "1 TSLA 374.58 52.8 +20.6% 1.40BULL/X1d/H- 97.1 MRVS\n"
    "2 AAPL 185.30 51.0 +12.1% 1.10BULL/X1d/H- 88.4 MRVS\n"
)
# "Pass YES/NO" format (2026-11-02 .. 2026-11-12)
# real field order (from scans/20261105_1632_bullish.txt): "... YES 6.35"
yesno = (
    "FULL RANKING\n"
    "PEP 137.34 61.3 10.90 1.98 ABOVE+HIST UP 1.2 YES 6.35\n"
    "KO 95.80 65.0 12.97 1.62 ABOVE+HIST UP 1.1 YES 5.95\n"
    "TXN 190.20 44.0 3.10 0.71 BELOW 0.4 no 5.10\n"
)
# Current v8 format (2026-11-12+)
v8 = (
    "FULL RANKING\n"
    "DIS 121.68 67.2 +12.16 2.02 2.50 +7.56 MACD>SIG rising 110.5 4/4\n"
    "AVGO 342.50 51.8 +5.90 1.68 2.19 +4.18 MACD>SIG rising 111.6 4/4\n"
    "AAPL 355.63 60.4 +4.97 0.69 1.81 +0.52 BULL CROSS 55.2 3/4\n"
)
for name, content, want in (
    ("legacy MRVS", legacy, {("TSLA", 97.1), ("AAPL", 88.4)}),
    ("Pass YES/NO", yesno, {("PEP", 6.35), ("KO", 5.95)}),
    ("v8 N/4", v8, {("DIS", 110.5), ("AVGO", 111.6)}),
):
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, "20260101_0000_bullish.txt"), "w") as fh:
        fh.write(content)
    old_dir, old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
    rsi.SCAN_DIR = tmp
    rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
    try:
        strat = _STRAT.__new__(_STRAT)
        got = {(s, sc) for s, sc, _ in strat._read_scanner_qualified()}
    finally:
        rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = old_dir, old_max
        shutil.rmtree(tmp, ignore_errors=True)
    check(f"{name} format parses", got == want, f"got {got} want {want}")

print("== 2b. terse ranked format with pass flags (2026-11-26+) ==")
# "DIS 125.60 68.9 22.39% 1.52x 82.6 4/4 [MRVR] bull cross (recent)"
terse = (
    "ALL SYMBOLS (ranked, pass count)\n"
    "DIS       125.60   68.9      22.39%    1.52x    82.6  4/4 [MRVR]  bull cross (recent)\n"
    "COST     1086.81   70.2      21.07%    1.01x    45.3  1/4 [---R]  below signal\n"
    "KO         97.59   58.9      13.59%    1.21x    43.3  3/4 [-RVR]  below signal\n"
    "NVDA      149.30   37.5     -23.48%    1.04x     0.9  0/4 [----]  below signal\n"
)
_tmp = tempfile.mkdtemp()
with open(os.path.join(_tmp, "20260101_0000_bullish.txt"), "w") as f:
    f.write(terse)
_old_dir, _old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
rsi.SCAN_DIR = _tmp
rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
try:
    _got = _STRAT.__new__(_STRAT)._read_scanner_qualified()
finally:
    rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = _old_dir, _old_max
    shutil.rmtree(_tmp, ignore_errors=True)
check("terse format: only the 4/4 name is returned",
      _got == [("DIS", 82.6, 125.6)], f"got {_got}")

print("== 2c. JSON sidecar is preferred (machine-readable contract) ==")
_tmp = tempfile.mkdtemp()
with open(os.path.join(_tmp, "20260101_0000_bullish.txt"), "w") as f:
    f.write("unparseable layout that yields nothing\n")
with open(os.path.join(_tmp, "20260101_0000_bullish.json"), "w") as f:
    json.dump({"results": [
        {"symbol": "DIS", "price": 125.6, "score": 82.6, "n_pass": 4, "qualifies": True},
        {"symbol": "KO", "price": 97.59, "score": 43.3, "n_pass": 3, "qualifies": False},
    ]}, f)
_old_dir, _old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
rsi.SCAN_DIR = _tmp
rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
try:
    _got = _STRAT.__new__(_STRAT)._read_scanner_qualified()
finally:
    rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = _old_dir, _old_max
    shutil.rmtree(_tmp, ignore_errors=True)
check("sidecar: qualified name found even when text layout is unknown",
      _got == [("DIS", 82.6, 125.6)], f"got {_got}")

print("== 2d. unknown layout containing a 4/4 warns instead of failing silently ==")
_tmp = tempfile.mkdtemp()
with open(os.path.join(_tmp, "20260101_0000_bullish.txt"), "w") as f:
    f.write("SOME TOTALLY NEW LAYOUT 4/4 99.9 SOMETHING\n")
_old_dir, _old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
rsi.SCAN_DIR = _tmp
rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
_buf = io.StringIO()
try:
    with contextlib.redirect_stdout(_buf):
        _got = _STRAT.__new__(_STRAT)._read_scanner_qualified()
finally:
    rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = _old_dir, _old_max
    shutil.rmtree(_tmp, ignore_errors=True)
_out = _buf.getvalue()
check("unparseable 4/4 returns no names (correct)", _got == [], f"got {_got}")
check("unparseable 4/4 emits a WARN (not silent)",
      "WARN" in _out and "4/4" in _out, f"stdout={_out[:200]!r}")

print("== 2e. a normal no-setup day does NOT warn ==")
_tmp = tempfile.mkdtemp()
with open(os.path.join(_tmp, "20260101_0000_bullish.txt"), "w") as f:
    f.write("KO          97.59   58.9      13.59%    1.21x    43.3  3/4 [-RVR]  below signal\n")
_old_dir, _old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
rsi.SCAN_DIR = _tmp
rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
_buf = io.StringIO()
try:
    with contextlib.redirect_stdout(_buf):
        _got = _STRAT.__new__(_STRAT)._read_scanner_qualified()
finally:
    rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = _old_dir, _old_max
    shutil.rmtree(_tmp, ignore_errors=True)
check("3/4-only day returns nothing", _got == [], f"got {_got}")
check("3/4-only day does NOT warn", "WARN" not in _buf.getvalue(), f"stdout={_buf.getvalue()[:200]!r}")

print("== 3. non-4/4 rows are never returned ==")
tmp = tempfile.mkdtemp()
with open(os.path.join(tmp, "20260101_0000_bullish.txt"), "w") as fh:
    fh.write(v8)
old_dir, old_max = rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS
rsi.SCAN_DIR = tmp
rsi.MAX_SCAN_AGE_HOURS = 10 ** 6
try:
    strat = _STRAT.__new__(_STRAT)
    got = {s for s, _, _ in strat._read_scanner_qualified()}
finally:
    rsi.SCAN_DIR, rsi.MAX_SCAN_AGE_HOURS = old_dir, old_max
    shutil.rmtree(tmp, ignore_errors=True)
check("3/4 row (AAPL) excluded", "AAPL" not in got, f"got {got}")

print("== 4. the live scanner emits a format this parser understands ==")
scanner = os.path.join(WORKSPACE, "agents", "stock-scanner", "hourly_bullish_scan_v8.py")
if os.path.exists(scanner):
    src = open(scanner).read()
    emits_n_of_4 = '"{npass}/4"' in src or "npass}/4" in src
    check("scanner still emits an N/4 pass column", emits_n_of_4)
else:
    check("scanner source found", False, scanner)

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
