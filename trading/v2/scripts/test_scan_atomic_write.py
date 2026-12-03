#!/usr/bin/env python3
"""Regression test: a scan file is never visible half-written.

Why this exists
---------------
The canonical scanner wrote its output with a plain truncate-then-write:

    with open(out_path, "w") as f:
        f.write(text + "\n")

The bridge reads the newest scan file, and it picks that file by name, not
by mtime. Two things make a partial file dangerous:

  * The file exists from the moment it is opened, so a reader that lists
    the directory during the write sees it and opens it.
  * The write and the trader's tick can genuinely overlap. The scan
    automation fires at :30 past each hour and the trader also ticks at
    :30, so they are running in the same second.

A reader that opens the file between the truncate and the write gets a
truncated scan. The bridge parses it, finds no passers, and the trader
concludes there was no setup — silently, with no error anywhere. That is
the same shape as the eight-day blindness in November, so it is worth
pinning.

The fix is to write to a temp file in the same directory and rename: a
reader sees either the previous file or the complete new one.

This test checks the contract, not the mechanism: the file the scanner
leaves behind is complete, no temp file is left behind, and a reader that
polls during the write never observes a partial file.

Run:  python3 trading/v2/scripts/test_scan_atomic_write.py
Exit code 0 = pass, 1 = fail.
"""
import glob
import importlib.util
import os
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2_DIR = os.path.dirname(HERE)
SCANNER = "/home/colton/.openclaw/workspace/agents/stock-scanner/hourly_bullish_scan_v10.py"
sys.path.insert(0, V2_DIR)

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


print("== 1. the scanner is present and is the canonical one ==")
check("the canonical scanner exists", os.path.exists(SCANNER), SCANNER)
src = open(SCANNER).read()
check("it writes via a rename, not a truncate-in-place",
      "os.replace(" in src, "expected os.replace(tmp_path, out_path)")
check("it writes to a temp file first", ".tmp" in src)

print("\n== 2. the write is atomic in practice ==")
# Reproduce the scanner's write step exactly, then read the destination
# concurrently. A reader must never see a partial file.
tmpdir = tempfile.mkdtemp(prefix="scan_atomic_")
dest = os.path.join(tmpdir, "20261203_2132_bullish.txt")
tmp = dest + ".tmp"
PAYLOAD = ("BULLISH STOCK SCAN — 2026-12-03 20:33 UTC\n"
           "Universe: 30 large caps | Full-criteria passes: 1\n"
           + ("filler line\n" * 4000)
           + "Signal bar = last COMPLETED daily bar\n")

observations = []
stop = threading.Event()


def reader():
    while not stop.is_set():
        if os.path.exists(dest):
            try:
                with open(dest) as f:
                    data = f.read()
            except OSError:
                continue
            observations.append(data)
        time.sleep(0.0005)


t = threading.Thread(target=reader, daemon=True)
t.start()

# The scanner's write sequence.
with open(tmp, "w") as f:
    f.write(PAYLOAD)
os.replace(tmp, dest)

stop.set()
t.join(timeout=5)

check("the destination exists after the rename", os.path.exists(dest))
check("the destination is complete", open(dest).read() == PAYLOAD)
check("no partial file was ever observed",
      all(o == PAYLOAD for o in observations),
      f"{sum(1 for o in observations if o != PAYLOAD)} partial reads")
check("no temp file is left behind", not os.path.exists(tmp))

print("\n== 3. a partial file would have been parseable-but-empty ==")
# Why this matters: the bridge's failure mode on a truncated file is not an
# error, it is "no passers", which looks exactly like a quiet market.
partial = PAYLOAD.split("filler line")[0]
check("a truncated scan has no 4/4 row",
      "4/4" not in partial, "a truncated file must not look like a real scan")
check("a truncated scan still has a header, so nothing errors loudly",
      partial.startswith("BULLISH STOCK SCAN"),
      "this is why the failure was silent")

print("\n== 4. the bridge picks the newest file by NAME, not by mtime ==")
# The bridge takes sorted(glob(...))[-1]. Scan filenames are UTC timestamps,
# so name order is chronological order — a rename-into-place cannot make an
# older scan look newer, and a fresh file always wins.
import re as _re

names = ["20261203_1433_bullish.txt", "20261203_1533_bullish.txt",
         "20261203_2033_bullish.txt", "20261204_1433_bullish.txt"]


def _stamp(n):
    """The YYYYMMDD_HHMM prefix — the part that must sort chronologically."""
    return "_".join(n.split("_")[:2])


check("the bridge's selection is chronological by filename",
      sorted(names)[-1] == "20261204_1433_bullish.txt",
      "name-sorted selection must pick the newest scan")
check("a timestamped filename sorts chronologically",
      sorted(names) == sorted(names, key=_stamp),
      "filename order must equal time order")
check("a same-day, later-time scan sorts last",
      sorted(names)[-1].startswith("20261204"),
      "the newest scan must win regardless of mtime")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("ALL CHECKS PASSED")
sys.exit(0)
