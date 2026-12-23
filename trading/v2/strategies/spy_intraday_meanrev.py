"""SPY intraday mean-reversion strategy (5-min RSI).

Long when RSI(14) on 5-min bars < oversold; short when > overbought.
Exits at target %, stop %, end-of-day, or RSI reversion.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

from strategies.base import Strategy, TradeProposal


@dataclass
class IntradayState:
    """Persisted state for one trading day. Stored in /tmp/spy_intraday_state.json."""
    date: str = ""
    side: Optional[str] = None          # "long" | "short" | None
    qty: float = 0.0
    entry_price: float = 0.0
    entry_time: str = ""
    peak_price: float = 0.0
    trough_price: float = 0.0
    realized_pnl_today: float = 0.0
    trades_today: int = 0
    entry_bar_count: int = 0
    current_equity: float = 0.0
    # Fill tracking (2026-12-22 exit-fill fix). entry_order_id is the order
    # that opened the current position; pending_fills holds trades whose P&L
    # was booked from quotes because a fill was not known yet, so a later
    # tick can correct realized_pnl_today from the broker's fills.
    entry_order_id: str = ""
    pending_fills: list = None

    def to_dict(self) -> dict:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, d: dict) -> "IntradayState":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


class SpyIntradayMeanRev(Strategy):
    name = "spy_intraday_meanrev"

    def __init__(
        self,
        universe: list = None,
        rsi_period: int = 14,
        oversold: float = 25.0,
        overbought: float = 75.0,
        target_pct: float = 0.003,         # 0.3% target
        stop_pct: float = 0.005,          # 0.5% stop
        position_pct: float = 0.05,        # 5% of equity per trade
        max_daily_loss_pct: float = 0.01,  # 1% of equity
        eod_exit_hour: int = 15,           # 3:00 PM CT
        eod_exit_minute: int = 55,         # 3:55 PM CT
        no_entry_first_min: int = 15,      # skip first 15 min after open
    ):
        if not universe:
            raise ValueError("SpyIntradayMeanRev requires explicit universe")
        # Coerce to SPY-only (the strategy is single-instrument by design).
        if list(universe) != ["SPY"]:
            self.universe = ["SPY"]
        else:
            self.universe = list(universe)
        self.rsi_period = rsi_period
        self.oversold = oversold
        self.overbought = overbought
        self.target_pct = target_pct
        self.stop_pct = stop_pct
        self.position_pct = position_pct
        self.max_daily_loss_pct = max_daily_loss_pct
        self.eod_exit_hour = eod_exit_hour
        self.eod_exit_minute = eod_exit_minute
        self.no_entry_first_min = no_entry_first_min

    def evaluate(self, registry) -> list:
        """The runner script drives this directly via run_tick(), not via evaluate."""
        return []

    def manage(self, position, registry):
        """Not used — the runner handles all decisions in one tick."""
        return None
