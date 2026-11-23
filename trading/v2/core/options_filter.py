"""Option liquidity filter. Prevents entering illiquid option positions.

A position that can't be exited cheaply is worse than no position.
"""
from dataclasses import dataclass
from typing import Optional


@dataclass
class OptionLiquidityConfig:
    min_open_interest: int = 100
    max_bid_ask_pct: float = 0.05   # 5% of mid price
    min_volume: int = 10             # contracts traded today


@dataclass
class LiquidityCheck:
    liquid: bool
    reason: str = ""
    oi: int = 0
    volume: int = 0
    spread_pct: float = 0.0

    @classmethod
    def ok(cls, oi: int, volume: int, spread_pct: float):
        return cls(liquid=True, oi=oi, volume=volume, spread_pct=spread_pct)

    @classmethod
    def fail(cls, reason: str, oi: int = 0, volume: int = 0, spread_pct: float = 0.0):
        return cls(liquid=False, reason=reason, oi=oi, volume=volume, spread_pct=spread_pct)


def check_option_liquidity(
    snapshot: dict,
    config: OptionLiquidityConfig = OptionLiquidityConfig(),
) -> LiquidityCheck:
    """Check whether an option contract is liquid enough to trade.

    snapshot should contain (Alpaca option snapshot fields):
      - open_interest (int)
      - daily_volume (int)  -- may be missing
      - latest_quote.bid_price, latest_quote.ask_price
    """
    oi = int(snapshot.get("open_interest") or 0)
    vol = int(snapshot.get("daily_volume") or snapshot.get("volume") or 0)

    if oi < config.min_open_interest:
        return LiquidityCheck.fail(f"OI {oi} < {config.min_open_interest}", oi=oi, volume=vol)

    quote = snapshot.get("latest_quote") or snapshot.get("quote") or {}
    bid = float(quote.get("bp") or quote.get("bid_price") or 0)
    ask = float(quote.get("ap") or quote.get("ask_price") or 0)

    if bid <= 0 or ask <= 0:
        return LiquidityCheck.fail("Missing bid/ask", oi=oi, volume=vol)

    mid = (bid + ask) / 2
    spread = ask - bid
    spread_pct = spread / mid if mid > 0 else 1.0

    if spread_pct > config.max_bid_ask_pct:
        return LiquidityCheck.fail(
            f"Spread {spread_pct:.1%} > {config.max_bid_ask_pct:.0%}", oi=oi, volume=vol, spread_pct=spread_pct
        )

    if vol < config.min_volume:
        return LiquidityCheck.fail(
            f"Volume {vol} < {config.min_volume}", oi=oi, volume=vol, spread_pct=spread_pct
        )

    return LiquidityCheck.ok(oi=oi, volume=vol, spread_pct=spread_pct)