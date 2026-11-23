"""Universe configuration. Single source of truth for tradable symbols.

Replaces the hardcoded TICKERS list in scanner code and DEFAULT_UNIVERSE in
strategy code. Reads from config.yaml so a single edit updates every consumer.
"""
from typing import Iterable


def load_universe(config: dict) -> dict:
    """Return the universe section of config as a normalized dict.

    Structure:
        {
            "core": [list of large-caps],
            "defensive": {"healthcare": [...], "staples": [...], ...},
            "etfs": [list of sector ETFs],
            "all": [deduped union of everything above]
        }
    """
    u = config.get("universe", {})
    core = list(u.get("core", []))
    defensive_raw = u.get("defensive", {})
    defensive = {}
    for sector, syms in defensive_raw.items():
        defensive[sector] = list(syms)
    etfs = list(u.get("etfs", []))

    seen = set()
    all_syms = []
    for sym in core + etfs:
        for s in [sym] if isinstance(sym, str) else sym:
            if s and s not in seen:
                seen.add(s)
                all_syms.append(s)
    for sector_syms in defensive.values():
        for s in sector_syms:
            if s and s not in seen:
                seen.add(s)
                all_syms.append(s)

    return {
        "core": core,
        "defensive": defensive,
        "etfs": etfs,
        "all": all_syms,
    }


def filter_by_strategy(universe: dict, strategy: str) -> list:
    """Return the subset of the universe appropriate for a given strategy.

    RSIStockStrategy: liquid large/mid caps (core + defensive)
    BullPutSpread: liquid large caps with weekly options (core + ETFs)
    SpyBearCall: SPY-only
    """
    if strategy in ("rsi_stock",):
        return universe["all"]
    if strategy in ("bull_put_spread",):
        return universe["core"] + universe["etfs"]
    if strategy in ("spy_bear_call",):
        return ["SPY"]
    return universe["all"]


def symbols_by_sector(universe: dict) -> dict:
    """Return {sector: [symbols]} for sector-cap risk checks."""
    out = {}
    for sym in universe["core"]:
        out.setdefault("core", []).append(sym)
    for sector, syms in universe["defensive"].items():
        out[sector] = list(syms)
    for sym in universe["etfs"]:
        out.setdefault("etf", []).append(sym)
    return out


def sector_for(universe: dict, symbol: str) -> str:
    """Look up which sector/ETF bucket a symbol belongs to."""
    s = symbols_by_sector(universe)
    for sector, syms in s.items():
        if symbol in syms:
            return sector
    return "unknown"