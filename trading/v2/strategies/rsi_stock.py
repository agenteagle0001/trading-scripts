"""Stock strategy — consumes the bullish scanner's qualified signals.

Entry source: reads the latest bullish scan file and trades symbols that
cleared ALL FOUR scanner filters (MACD bullish, RSI 40-70, vol>1.2x, RS>SPY).
Historical note: previously this strategy computed its own RSI<35 mean-reversion
signal, which never fired and was mutually exclusive with the scanner's RSI 40-70
band. Replaced 2026-10-23 with a scanner bridge.

Guards: duplicate-symbol (never buy a symbol already held), max-N per sector.
"""
import glob
import os
import time

import pandas as pd
import yfinance as yf

from strategies.base import Strategy, TradeProposal

SCAN_DIR = "/home/colton/.openclaw/workspace/agents/stock-scanner/scans"
MAX_SCAN_AGE_HOURS = 2.0   # reject scans older than this
MAX_PER_SECTOR = 2         # max concurrent positions per sector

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
        max_positions: int = 5,
        position_size_dollars: float = 5000.0,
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
            return TradeProposal(position.symbol, abs(position.qty), "sell", "market", strategy=self.name)
        # Take-profit target
        if pl_pct >= self.take_profit:
            return TradeProposal(position.symbol, abs(position.qty), "sell", "market", strategy=self.name)
        # Trailing stop (from peak since entry)
        peak = position.peak_price or position.avg_entry_price
        if peak > 0:
            trail_loss = (current_price / peak) - 1
            if trail_loss <= -self.trail_pct:
                return TradeProposal(position.symbol, abs(position.qty), "sell", "market", strategy=self.name)
        return None

    def _scan(self) -> list:
        """Read qualified symbols from the latest bullish scan file."""
        return self._read_scanner_qualified()

    def _read_scanner_qualified(self) -> list:
        """Parse the latest bullish scan, return [(sym, score, price)] for
        symbols that cleared all 4 filters. Rejects stale scans.
        Handles all known scan table formats (see formats below).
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

            with open(latest) as f:
                content = f.read()

            qualified = []
            for line in content.split("\n"):
                parts = line.split()
                if len(parts) < 6:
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
