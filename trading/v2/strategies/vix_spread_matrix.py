"""VIX-regime spread matrix strategy for SPY options.

Spread matrix (mirrors the original SPY ML trader's logic, but with VIX as
the vol-regime signal instead of an ML prediction):

  VIX > 20  +  SPY > 20d MA  →  SELL bull put spread  (collect rich premium)
  VIX > 20  +  SPY < 20d MA  →  SELL bear call spread (collect rich premium)
  VIX < 15  +  SPY > 20d MA  →  BUY  bull call spread (cheap upside)
  VIX < 15  +  SPY < 20d MA  →  BUY  bear put spread  (cheap downside)
  VIX 15-20                    →  no trade (ambiguous regime)

Universe is intentionally SPY-only. The strategy is single-asset by design.
"""
from __future__ import annotations

import os
import sys

# Add workspace root to sys.path so `from trading.secret_config import ...` works
# when this module is loaded as `strategies.vix_spread_matrix` from the v2 trader.
# File: trading/v2/strategies/vix_spread_matrix.py
# Need 4 dirname() calls to get to /home/colton/.openclaw/workspace/
_WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, _WORKSPACE_ROOT)

from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
import yfinance as yf

from strategies.base import Strategy, TradeProposal
from trading.secret_config import get_alpaca_headers


# Strategy parameters (overridable via config)
VIX_HIGH = 20.0
VIX_LOW = 15.0
MA_PERIOD = 20
TARGET_DTE = 14               # days to expiry for new positions
NEAR_DELTA = 0.30             # short strike delta for sells, long for buys
FAR_DELTA = 0.15              # hedge strike delta
CONTRACTS_PER_TRADE = 1
TP_CREDIT_FRAC = 0.50         # close at 50% of max profit for credit spreads
TP_DEBIT_MULT = 2.00          # close at 100% gain for debit spreads
SL_CREDIT_MULT = 2.00         # stop at 2x credit loss
SL_DEBIT_FRAC = 0.50          # stop at 50% debit loss
MAX_CONCURRENT = 3


def _fetch_market_state() -> Optional[dict]:
    """Fetch current SPY price + VIX + 20d MA. Returns None on error."""
    try:
        spy = yf.download("SPY", period="3mo", progress=False, auto_adjust=True)
        vix = yf.download("^VIX", period="5d", progress=False, auto_adjust=True)
        if spy.empty or vix.empty or len(spy) < MA_PERIOD + 2:
            return None
        if isinstance(spy.columns, yf.Pd.MultiIndex if False else __import__("pandas").MultiIndex):
            spy.columns = spy.columns.get_level_values(0)
        if isinstance(vix.columns, __import__("pandas").MultiIndex):
            vix.columns = vix.columns.get_level_values(0)
        spy_price = float(spy["Close"].iloc[-1])
        spy_ma = float(spy["Close"].tail(MA_PERIOD).mean())
        vix_now = float(vix["Close"].iloc[-1])
        return {
            "spy_price": spy_price,
            "spy_ma": spy_ma,
            "vix": vix_now,
            "above_ma": spy_price > spy_ma,
        }
    except Exception:
        return None


def _alpaca_get(path: str):
    """GET from Alpaca paper API. Failures are logged, not swallowed.

    The old version returned None on any non-200 or exception without a
    word, so the HTTP 422 from the bad expiration_date format looked
    exactly like "no strikes today" and the strategy never traded.
    """
    try:
        r = requests.get(
            f"https://paper-api.alpaca.markets{path}",
            headers=get_alpaca_headers(), timeout=15,
        )
        if r.status_code != 200:
            print(f"[vix_spread_matrix] Alpaca GET {path} -> HTTP {r.status_code}: "
                  f"{(r.text or '')[:200]}")
            return None
        return r.json()
    except Exception as e:
        print(f"[vix_spread_matrix] Alpaca GET {path} failed: {e}")
        return None


def _alpaca_get_snapshots(symbols):
    """Batch fetch of option snapshots from Alpaca paper API."""
    if not symbols:
        return {}
    data = _alpaca_get(
        f"/v2/options/snapshots?symbols={','.join(symbols)}&feed=indicative"
    )
    if not isinstance(data, dict):
        return {}
    return data.get("snapshots", {})


def _pick_strikes(spy_price, vix, is_credit, expiry_str=None):
    """Pick strikes from Alpaca's actual option chain by delta targets.

    Queries Alpaca's option chain for SPY, gets snapshots to read delta values,
    and picks the strikes closest to NEAR_DELTA / FAR_DELTA targets.
    Returns real contract strikes that exist on Alpaca (no more 404s).
    """
    try:
        if expiry_str is None:
            expiry_date = datetime.now().date() + timedelta(days=TARGET_DTE)
            while expiry_date.weekday() != 4:
                expiry_date += timedelta(days=1)
            # Alpaca's expiration_date filter wants YYYY-MM-DD. The old
            # "%y%m%d" (YYMMDD, which is the OCC *symbol* format) got
            # HTTP 422 on every call.
            expiry_str = expiry_date.strftime("%Y-%m-%d")
        elif len(expiry_str) == 6 and expiry_str.isdigit():
            # A caller passing the OCC-style YYMMDD gets converted too.
            expiry_str = f"20{expiry_str[:2]}-{expiry_str[2:4]}-{expiry_str[4:]}"

        opt_type = "put" if is_credit else "call"
        chain = _alpaca_get(
            f"/v2/options/contracts?underlying_symbols=SPY"
            f"&expiration_date={expiry_str}&type={opt_type}&limit=500"
        )
        if not chain:
            return None

        # /v2/options/contracts returns {"option_contracts": [...], ...}.
        if isinstance(chain, dict):
            chain = chain.get("option_contracts") or []
        if not chain:
            print("[vix_spread_matrix] no SPY option contracts for "
                  f"expiration_date={expiry_str} type={opt_type}")
            return None
        symbols = [c["symbol"] for c in chain]
        snapshots = _alpaca_get_snapshots(symbols)
        if not snapshots:
            return None

        # Build (strike, |delta|, symbol) candidates
        candidates = []
        for contract in chain:
            snap = snapshots.get(contract["symbol"], {})
            greeks = snap.get("greeks", {})
            delta = greeks.get("delta")
            if delta is None:
                continue
            candidates.append((contract["strike_price"], abs(delta), contract["symbol"]))

        if not candidates:
            return None

        # Pick closest to NEAR_DELTA and FAR_DELTA
        candidates.sort(key=lambda x: abs(x[1] - NEAR_DELTA))
        near_strike, _, _ = candidates[0]
        remaining = [c for c in candidates if c[0] != near_strike]
        remaining.sort(key=lambda x: abs(x[1] - FAR_DELTA))
        far_strike, _, _ = remaining[0]

        # Credit: short=near(ATM), long=far(OTM). Debit: opposite.
        if is_credit:
            short_strike, long_strike = near_strike, far_strike
        else:
            short_strike, long_strike = far_strike, near_strike

        credit_est = max(0.20, vix / 100 * (TARGET_DTE / 365) ** 0.5 * spy_price * 0.3)
        return {
            "short_strike": short_strike,
            "long_strike": long_strike,
            "credit_estimate": credit_est if is_credit else -credit_est * 0.8,
        }
    except Exception as e:
        print(f"[vix_spread_matrix] _pick_strikes failed: {e}")
        return None


class VixSpreadMatrixStrategy(Strategy):
    name = "vix_spread_matrix"

    def __init__(
        self,
        universe: list = None,
        vix_high: float = VIX_HIGH,
        vix_low: float = VIX_LOW,
        ma_period: int = MA_PERIOD,
        target_dte: int = TARGET_DTE,
        contracts: int = CONTRACTS_PER_TRADE,
        max_concurrent: int = MAX_CONCURRENT,
    ):
        # Universe is intentionally SPY-only. If config passes a broader
        # list, we override to ["SPY"] — this strategy is single-asset.
        self.universe = ["SPY"]
        self.vix_high = vix_high
        self.vix_low = vix_low
        self.ma_period = ma_period
        self.target_dte = target_dte
        self.contracts = contracts
        self.max_concurrent = max_concurrent
        self._cached_state = None
        self._cached_state_time = None

    def _get_state(self) -> Optional[dict]:
        """Cache market state for 15 minutes (avoid re-fetching each evaluate)."""
        now = datetime.now(timezone.utc)
        if (self._cached_state_time
                and (now - self._cached_state_time).total_seconds() < 900
                and self._cached_state is not None):
            return self._cached_state
        state = _fetch_market_state()
        if state is not None:
            self._cached_state = state
            self._cached_state_time = now
        return state

    def evaluate(self, registry) -> list:
        """Return entry proposals based on current VIX + SPY regime."""
        if len(registry.by_strategy(self.name)) >= self.max_concurrent:
            return []

        state = self._get_state()
        if state is None:
            return []

        vix = state["vix"]
        above_ma = state["above_ma"]
        spy_price = state["spy_price"]

        # Regime + direction → spread type
        if vix > self.vix_high and above_ma:
            spread_kind = "bull_put_sell"
            is_credit = True
        elif vix > self.vix_high and not above_ma:
            spread_kind = "bear_call_sell"
            is_credit = True
        elif vix < self.vix_low and above_ma:
            spread_kind = "bull_call_buy"
            is_credit = False
        elif vix < self.vix_low and not above_ma:
            spread_kind = "bear_put_buy"
            is_credit = False
        else:
            return []  # VIX 15-20: skip

        strikes = _pick_strikes(spy_price, vix, is_credit)
        if strikes is None:
            return []

        # Build OCC symbol for SPY weekly options (14 DTE = ~2 weeks)
        expiry_date = datetime.now().date() + timedelta(days=self.target_dte)
        # Find next Friday on or after target_dte
        while expiry_date.weekday() != 4:  # 4 = Friday
            expiry_date += timedelta(days=1)
        expiry_str = expiry_date.strftime("%y%m%d")

        if spread_kind == "bull_put_sell":
            short_sym = f"SPY{expiry_str}P{int(strikes['short_strike'] * 1000):08d}"
            long_sym = f"SPY{expiry_str}P{int(strikes['long_strike'] * 1000):08d}"
            tags = {
                "regime": "high_vol",
                "direction": "bullish",
                "spread": "bull_put_sell",
                "vix": vix,
                "spy": spy_price,
                "credit_est": strikes.get("credit_estimate"),
            }
            return [TradeProposal(
                symbol=short_sym, qty=self.contracts, side="sell",
                type="limit", limit_price=strikes.get("credit_estimate"),
                strategy=self.name, tags=tags,
            )]
        elif spread_kind == "bear_call_sell":
            short_sym = f"SPY{expiry_str}C{int(strikes['short_strike'] * 1000):08d}"
            long_sym = f"SPY{expiry_str}C{int(strikes['long_strike'] * 1000):08d}"
            tags = {
                "regime": "high_vol",
                "direction": "bearish",
                "spread": "bear_call_sell",
                "vix": vix,
                "spy": spy_price,
                "credit_est": strikes.get("credit_estimate"),
            }
            return [TradeProposal(
                symbol=short_sym, qty=self.contracts, side="sell",
                type="limit", limit_price=strikes.get("credit_estimate"),
                strategy=self.name, tags=tags,
            )]
        elif spread_kind == "bull_call_buy":
            long_sym = f"SPY{expiry_str}C{int(strikes['long_strike'] * 1000):08d}"
            short_sym = f"SPY{expiry_str}C{int(strikes['short_strike'] * 1000):08d}"
            tags = {
                "regime": "low_vol",
                "direction": "bullish",
                "spread": "bull_call_buy",
                "vix": vix,
                "spy": spy_price,
                "debit_est": strikes.get("debit_estimate"),
            }
            return [TradeProposal(
                symbol=long_sym, qty=self.contracts, side="buy",
                type="limit", limit_price=strikes.get("debit_estimate"),
                strategy=self.name, tags=tags,
            )]
        elif spread_kind == "bear_put_buy":
            long_sym = f"SPY{expiry_str}P{int(strikes['long_strike'] * 1000):08d}"
            short_sym = f"SPY{expiry_str}P{int(strikes['short_strike'] * 1000):08d}"
            tags = {
                "regime": "low_vol",
                "direction": "bearish",
                "spread": "bear_put_buy",
                "vix": vix,
                "spy": spy_price,
                "debit_est": strikes.get("debit_estimate"),
            }
            return [TradeProposal(
                symbol=long_sym, qty=self.contracts, side="buy",
                type="limit", limit_price=strikes.get("debit_estimate"),
                strategy=self.name, tags=tags,
            )]
        return []

    def manage(self, position, registry):
        """Exit logic: TP at 50% (credit) or 100% (debit), SL at 2x credit or 50% debit."""
        if position.strategy != self.name:
            return None

        # Get current price for the position
        if position.qty == 0 or position.cost_basis == 0:
            return None

        # Approximate current spread value from market_value / qty
        current_price_per_share = abs(position.market_value) / abs(position.qty) / 100

        # Determine if this was a credit or debit spread by tags
        spread_kind = (position.tags or {}).get("spread", "")

        is_credit = "sell" in spread_kind

        # Estimate entry credit/debit from cost_basis
        entry_per_share = abs(position.cost_basis) / abs(position.qty) / 100

        if is_credit:
            # Credit spread: P&L = entry_credit - current_cost_to_close
            # current_price_per_share = cost to close
            # TP: when current <= entry * 0.5 (we've kept 50% of credit)
            if current_price_per_share <= entry_per_share * (1 - TP_CREDIT_FRAC):
                return TradeProposal(position.symbol, abs(position.qty),
                                     "buy" if position.qty < 0 else "sell",
                                     "market", strategy=self.name)
            # SL: when current >= entry * (1 + SL_CREDIT_MULT) (2x credit loss)
            if current_price_per_share >= entry_per_share * (1 + SL_CREDIT_MULT):
                return TradeProposal(position.symbol, abs(position.qty),
                                     "buy" if position.qty < 0 else "sell",
                                     "market", strategy=self.name)
        else:
            # Debit spread: P&L = current_value - entry_debit
            # Approximate current value via market_value of long leg only
            # (we can't easily separate the two legs without separate positions)
            if current_price_per_share >= entry_per_share * TP_DEBIT_MULT:
                return TradeProposal(position.symbol, abs(position.qty),
                                     "sell", "market", strategy=self.name)
            if current_price_per_share <= entry_per_share * (1 - SL_DEBIT_FRAC):
                return TradeProposal(position.symbol, abs(position.qty),
                                     "sell", "market", strategy=self.name)
        return None
