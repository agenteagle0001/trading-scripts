#!/bin/sh
# Run the CANONICAL bullish scanner and print a brief summary.
#
# Why this wrapper exists
# -----------------------
# The hourly scan automation used to be an agentTurn (LLM) job: the agent was
# asked to run the scanner and report its output. That put a model provider on
# the critical path of a deterministic script.
#
# 2026-12-03: the minimax provider entered a billing cooldown, so the job
# failed four runs in a row. No scan file was written after 11:33 CT, and the
# trader's 2-hour staleness guard made the 14:00 CT tick run blind — a live
# outage of the signal path caused by nothing more than a billing state.
#
# The scan itself needs no model. This wrapper runs the canonical scanner
# directly, so a provider outage cannot stop the signal path.
#
# IMPORTANT: this wrapper does NOT reimplement the scan. It runs the canonical
# `hourly_bullish_scan_v10.py` unchanged and only trims its stdout for
# delivery. The full output is saved to scans/<UTC>_bullish.txt by the
# scanner itself, and that file — not this wrapper's output — is what the
# trader reads.
#
# The canonical scanner must not be forked. See memory/2026-12-02.md and
# memory/2026-12-03.md: five output-format breaks since 2026-10-23, one of
# which cost eight days of entries with no error shown.
set -eu

SCANNER_DIR=/home/colton/.openclaw/workspace/agents/stock-scanner
PYTHON=/usr/bin/python3
SCANNER="$SCANNER_DIR/hourly_bullish_scan_v10.py"
OUT=$(mktemp)
trap 'rm -f "$OUT"' EXIT

cd "$SCANNER_DIR"

# The scanner prints its report to stdout and writes the same text to
# scans/<UTC>_bullish.txt. Capture stdout so the delivery is brief, but keep
# the exit code so a scanner failure is never mistaken for a quiet scan.
if ! "$PYTHON" "$SCANNER" >"$OUT" 2>&1; then
    echo "SCAN FAILED - full output:" >&2
    cat "$OUT" >&2
    exit 1
fi

# Header (scan time, benchmark, signal bar, pass count) plus the TOP 5 block,
# stopping before the full 30-name ranking.
sed -n '1,/^FULL RANKING/p' "$OUT" | sed '/^FULL RANKING/d' | grep -v '^=\{10,\}$'

# The path of the file the trader will read.
grep -E '^\[SAVED\]' "$OUT" || true
