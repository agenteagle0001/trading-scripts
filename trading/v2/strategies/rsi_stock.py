"""Stock strategy — consumes the bullish scanner's qualified signals.

Entry source: reads the latest bullish scan file and trades symbols that
cleared ALL FOUR scanner filters (MACD bullish, RSI 40-70, vol>1.2x, RS>SPY).
Historical note: previously this strategy computed its own RSI<35 mean-reversion
signal, which never fired and was mutually exclusive with the scanner's RSI 40-70
band. Replaced 2026-10-23 with a scanner bridge.

Guards: duplicate-symbol (never buy a symbol already held), max-N per sector.
"""
import glob
import json
import os
import re
import time

import pandas as pd
import yfinance as yf

from strategies.base import Strategy, TradeProposal

SCAN_DIR = "/home/colton/.openclaw/workspace/agents/stock-scanner/scans"
MAX_SCAN_AGE_HOURS = 2.0   # reject scans older than this
MAX_PER_SECTOR = 2         # max concurrent positions per sector

# Ranked table emitted by the dated scanner scripts (2026-11-26+):
#   "DIS 125.60 68.9 22.39% 1.52x 82.6 4/4 [MRVR] bull cross (recent)"
# Groups: sym, price, rsi, rs%, vol, score, npass, [flags]. The bracketed
# flag block is unique to this layout and pins the N/4 token's position.
# Keyed-field layout (2026-12-03): every value is labelled, so the four
# gates can be evaluated from the row itself instead of trusting a pass count.
#   "AMZN   close=262.47  live=260.3 RSI=53.7  RSvsSPY=7.02%  vol=1.13x
#    MACD: BULL CROSS   score=103.0"
# This layout carries NO per-name pass token, so a file in it gives the
# bridge nothing to grep for "4/4" — it must read the fields.
_FIELDS_LAYOUT_RE = re.compile(
    r"^(?P<sym>[A-Z]{1,5})\s+close=(?P<close>[\d.]+)"
    r"(?:\s+live=(?P<live>[\d.]+))?\s+"
    r"RSI=(?P<rsi>[\d.]+)\s+"
    r"RSvsSPY=\s*(?P<rs>[+-]?[\d.]+)%\s+"
    r"vol=(?P<vol>[\d.]+)x\s+"
    r"MACD:\s*(?P<macd>[A-Za-z][A-Za-z ,]*?)\s+"
    r"score=(?P<score>[\d.]+)\s*$"
)

# A row that looks like keyed scanner data but matched no known layout.
# If several of these exist and nothing parsed, the layout is unknown.
_GENERIC_KEYED_ROW_RE = re.compile(r"^[A-Z]{1,5}\s+\S*.*=")

_TERSE_RANKED_RE = re.compile(
    r"^([A-Z]{1,5})\s+([\d.]+)\s+([\d.]+)\s+([+-]?[\d.]+)%\s+([\d.]+)x\s+([\d.]+)\s+(\d)/4\s+\[[A-Z\-]+\]"
)

# Sector map for concentration guard
SECTOR_MAP = {
    "AAPL": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "consumer",
    "NVDA": "tech", "META": "tech", "TSLA": "auto", "AMD": "tech",
    "NFLX": "media", "AVGO": "tech", "COST": "retail", "ORCL": "tech",
    "CRM": "tech", "ADBE": "tech", "PYPL": "fintech", "INTC": "tech",
    "QCOM": "tech", "TXN": "tech", "AMAT": "tech", "MU": "tech",
    "IBM": "tech", "GS": "fin", "JPM": "fin", "BAC": "fin",
    "WFC": "fin", "V": "fin", "MA": "fin", "DIS": "media",
    "KO": "staples", "PEP": "staples",
}


def _empty_universe() -> list:
    """Empty default. Real universe must come from config — never trade a hardcoded list."""
    return []


class RSIStockStrategy(Strategy):
    name = "rsi_stock"

    def __init__(
        self,
        rsi_period: int = 14,
        oversold: float = 35.0,
        overbought: float = 65.0,
        stop_loss: float = 0.04,
        take_profit: float = 0.08,
        trail_pct: float = 0.05,
        # Defaults mirror config.yaml: sized to fit the equity-based
        # per-strategy budget (2 x $3,000 = $6,000 <= $6,077 on a ~$24.3k
        # equity account). Changed 2026-12-11 from 5 x $5,000.
        max_positions: int = 2,
        position_size_dollars: float = 3000.0,
        # 2026-12-11: post-loss guards (fixes 1 and 2). The trader reads these
        # off the strategy; the journal lookup lives there because the
        # journal is the only thing that knows when a symbol last failed.
        loss_cooldown_hours: float = 24.0,
        signal_change_epsilon: float = 0.5,
        signal_change_lookback_days: float = 30.0,
        universe: list = None,
    ):
        if not universe:
            raise ValueError("RSIStockStrategy requires an explicit universe from config")
        self.rsi_period = rsi_period
        self.oversold = oversold
        self.overbought = overbought
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.trail_pct = trail_pct
        self.max_positions = max_positions
        self.position_size_dollars = position_size_dollars
        self.loss_cooldown_hours = loss_cooldown_hours
        self.signal_change_epsilon = signal_change_epsilon
        self.signal_change_lookback_days = signal_change_lookback_days
        self.universe = list(universe)

    def evaluate(self, registry) -> list:
        if len(registry.by_strategy(self.name)) >= self.max_positions:
            return []

        # Guards: duplicate symbol + sector concentration
        held = {p.symbol for p in registry.by_strategy(self.name)}
        sector_counts = {}
        for sym in held:
            sec = SECTOR_MAP.get(sym, "unknown")
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

        candidates = self._scan()
        proposals = []
        for sym, score, price in candidates:
            # Guard 1: duplicate symbol — never buy what we already hold
            if sym in held:
                continue
            # Guard 2: sector cap
            sec = SECTOR_MAP.get(sym, "unknown")
            if sector_counts.get(sec, 0) >= MAX_PER_SECTOR:
                continue

            qty = max(1, int(self.position_size_dollars // max(price, 1)))
            proposals.append(TradeProposal(
                symbol=sym, qty=qty, side="buy", type="market",
                strategy=self.name,
                tags={"score": score, "sector": sec},
                # True dollar value. The risk layer budgets in dollars and
                # measures open positions in dollars, so it has to measure
                # this proposal in dollars too.
                notional=qty * price,
            ))
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
            if len(proposals) >= 2:
                break
        return proposals

    def manage(self, position, registry):
        if position.strategy != self.name or not position.is_long():
            return None
        if position.cost_basis == 0 or position.qty == 0:
            return None
        current_price = position.market_value / abs(position.qty)
        pl_pct = (current_price / position.avg_entry_price) - 1

        # Fixed stop-loss (from entry)
        if pl_pct <= -self.stop_loss:
            return TradeProposal(position.symbol, abs(position.qty), "sell", "market",
                                 strategy=self.name, reason="stop_loss")
        # Take-profit target
        if pl_pct >= self.take_profit:
            return TradeProposal(position.symbol, abs(position.qty), "sell", "market",
                                 strategy=self.name, reason="take_profit")
        # Trailing stop (from peak since entry)
        peak = position.peak_price or position.avg_entry_price
        if peak > 0:
            trail_loss = (current_price / peak) - 1
            if trail_loss <= -self.trail_pct:
                return TradeProposal(position.symbol, abs(position.qty), "sell", "market",
                                     strategy=self.name, reason="trailing_stop")
        return None

    def _scan(self) -> list:
        """Read qualified symbols from the latest bullish scan file."""
        return self._read_scanner_qualified()

    def _read_scanner_qualified(self) -> list:
        """Parse the latest bullish scan, return [(sym, score, price)] for
        symbols that cleared all 4 filters. Rejects stale scans.

        Handles all known scan table formats (see formats below).

        WHY THE JSON SIDECAR IS TRIED FIRST: the scan is produced by a
        scheduled agent that may emit any text layout it likes (four
        layouts have appeared since 2026-10). The sidecar, when present,
        is machine-readable and carries an explicit `qualifies` flag, so it
        is the only stable contract. Text parsing is the fallback.
        """
        try:
            files = sorted(glob.glob(f"{SCAN_DIR}/*_bullish.txt"))
            if not files:
                return []

            latest = files[-1]
            # Staleness guard — scanner runs hourly, reject >2h old
            age_hours = (time.time() - os.path.getmtime(latest)) / 3600
            if age_hours > MAX_SCAN_AGE_HOURS:
                return []

            # --- Preferred: machine-readable sidecar ---
            sidecar = os.path.splitext(latest)[0] + ".json"
            if os.path.exists(sidecar):
                try:
                    with open(sidecar) as f:
                        data = json.load(f)
                    hits = [(r["symbol"], float(r["score"]), float(r["price"]))
                            for r in data.get("results", [])
                            if r.get("qualifies") or r.get("n_pass") == 4]
                    if hits:
                        hits.sort(key=lambda x: x[1], reverse=True)
                        return hits[:5]
                except Exception as e:
                    print(f"[rsi_stock] WARN: could not read scan sidecar {sidecar}: {e}")

            with open(latest) as f:
                content = f.read()

            qualified = []
            for line in content.split("\n"):
                parts = line.split()
                if len(parts) < 6:
                    continue

                # --- terse ranked table with pass flags (2026-11-26+) ---
                # e.g. "DIS 125.60 68.9 22.39% 1.52x 82.6 4/4 [MRVR] bull cross (recent)"
                # The "[MRVR]" bracket is what makes this unambiguous — it is
                # only present in this layout, and it pins the N/4 token's
                # position instead of relying on it being last.
                m = _TERSE_RANKED_RE.match(line)
                if m:
                    if m.group(7) == "4":
                        qualified.append((m.group(1), float(m.group(6)), float(m.group(2))))
                    continue

                # --- keyed-field layout (2026-12-03): evaluate the gates ---
                # The row states every gate's input, so qualification is
                # computed here rather than read from a pass column.
                fm = _FIELDS_LAYOUT_RE.match(line)
                if fm:
                    macd_txt = fm.group("macd").strip().upper()
                    macd_ok = ("BULL CROSS" in macd_txt
                               or ("ABOVE SIGNAL" in macd_txt and "HIST UP" in macd_txt))
                    rsi_ok = 40 <= float(fm.group("rsi")) <= 70
                    vol_ok = float(fm.group("vol")) > 1.2
                    rs_ok = float(fm.group("rs")) > 0
                    if macd_ok and rsi_ok and vol_ok and rs_ok:
                        # Prefer the live price for sizing (a market order
                        # pays near it); fall back to the signal-bar close.
                        px = float(fm.group("live") or fm.group("close"))
                        qualified.append((fm.group("sym"), float(fm.group("score")), px))
                    continue

                # --- v8 format (2026-11-12+): trailing "Score N/4" ---
                # e.g. "DIS 121.68 67.2 +12.16 2.02 2.50 +7.56 MACD>SIG rising 110.5 4/4"
                # The MACD column may be multi-word, so read the two trailing
                # tokens from the end and the symbol/price from the start.
                pass_tok = parts[-1]
                if "/" in pass_tok:
                    try:
                        npass = int(pass_tok.split("/")[0])
                        denom = int(pass_tok.split("/")[1])
                        sym = parts[0]
                        price = float(parts[1])
                        score = float(parts[-2])
                    except (ValueError, IndexError):
                        continue
                    if denom == 4 and npass == 4:
                        qualified.append((sym, score, price))
                    continue

                # --- NEW format (2026-11+): trailing "Pass Score" ---
                # e.g. "PEP 137.34 61.3 10.90 1.98 ABOVE+HIST UP ... YES 6.40"
                score_tok, pass_tok = parts[-1], parts[-2]
                if score_tok.replace(".", "", 1).isdigit() and pass_tok.lower() in ("yes", "no"):
                    try:
                        sym = parts[0]
                        price = float(parts[1])
                        score = float(score_tok)
                    except (ValueError, IndexError):
                        continue
                    if pass_tok.lower() == "yes":
                        qualified.append((sym, score, price))
                    continue

                # --- OLD format (pre-2026-11): trailing "Score FLAGS" ---
                # e.g. "1 TSLA 374.58 52.8 +20.6% 1.40BULL/X1d/H- 97.1 MRVS"
                if len(parts) >= 8:
                    try:
                        sym = parts[1]
                        price = float(parts[2])
                        score = float(parts[6])
                        flags = parts[7]
                    except (ValueError, IndexError):
                        continue
                    # All 4 flags present = qualified (M=macd, R=rsi, V=vol, S=rs>spy)
                    if all(f in flags for f in "MRVS"):
                        qualified.append((sym, score, price))

            # --- Never fail silently ---
            # If the file advertises a 4/4 pass but we extracted nothing,
            # we are looking at a layout we do not understand, and a real
            # signal is being dropped. Say so loudly: the 11/12-11/20 outage
            # was 8 days of this returning [] with no signal at all, and a
            # warning is the only thing that would have surfaced it.
            # (Only "4/4" counts — a file full of 3/4 names is a normal
            # no-setup day and must not warn.)
            # A keyed-field layout (2026-12-03) carries NO "4/4" token, so the
            # check below could not fire for it. That is how the 11:33 file
            # passed the bridge silently and PYPL went missing: the file
            # changed shape AND dropped the pass column in the same edit.
            # Count rows that look like keyed scanner data; if there are some
            # and none of them parsed, the layout is unknown.
            keyed_rows = len(_GENERIC_KEYED_ROW_RE.findall(content))
            if not qualified and keyed_rows:
                print(f"[rsi_stock] WARN: scan file {os.path.basename(latest)} has {keyed_rows} "
                      f"keyed-field rows but none were parsed — unknown layout, "
                      f"signals will be MISSED (0 of {len(files)} files scanned)")

            if not qualified and re.search(r"\b4/4\b", content):
                print(f"[rsi_stock] WARN: scan file {os.path.basename(latest)} contains a 4/4 pass "
                      f"but no qualified name was parsed — unknown layout, "
                      f"signals will be MISSED (0 of {len(files)} files scanned)")

            qualified.sort(key=lambda x: x[1], reverse=True)
            return qualified[:5]
        except Exception:
            return []

    @staticmethod
    def _compute_rsi(series: pd.Series, period: int) -> pd.Series:
        delta = series.diff()
        gain = delta.clip(lower=0).rolling(period).mean()
        loss = (-delta.clip(upper=0)).rolling(period).mean()
        rs = gain / loss.replace(0, 1e-9)
        return 100 - (100 / (1 + rs))
