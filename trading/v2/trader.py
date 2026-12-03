#!/usr/bin/env python3
"""Unified trader. Single main loop, shared risk layer, multiple strategies."""
import importlib
import inspect
import os
import sys
from datetime import datetime
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.broker import Broker
from core.journal import Journal
from core.options_filter import LiquidityCheck, OptionLiquidityConfig, check_option_liquidity
from core.positions import PositionRegistry
from core.risk import RiskConfig, RiskLayer
from core.session import CENTRAL, in_session, session_window
from core.universe import filter_by_strategy, load_universe, sector_for
from strategies.base import Strategy


def _proposed_notional(prop) -> float:
    """Dollar value of a proposal, for the risk layer's dollar budgets.

    The risk layer measures open positions with Position.exposure(), which is
    real market value, and compares against budgets in dollars. A proposal
    measured in any other unit is compared against that budget in the wrong
    unit.

    Strategies set `notional` when they know the price. The fallback is the
    old `qty * 100` figure, kept byte-identical for the options strategy:
    that path has never traded, and a spread's true dollar risk is its
    width, not its premium — a separate, unverified model. See TODO.md.
    """
    if prop.notional is not None:
        return prop.notional
    return prop.qty * 100


class _TickExposure:
    """Exposure already accepted during the current tick.

    The registry is only re-synced from the broker between ticks, so a
    proposal is risk-checked against a stale view of the book. Two
    proposals in one tick each pass a check that neither would pass
    alone, and the basket ends up over budget.

    2026-12-01: at the 09:30 tick TSLA ($5,025) and NFLX ($4,970) were
    each checked against the same stale exposure of $14,663, both passed a
    $20,456 budget, and the true running exposure finished at $24,658 —
    $4,203 over.
    """

    def __init__(self):
        self.total = 0.0
        self.by_strategy: dict = {}
        self.by_sector: dict = {}

    def add(self, strategy: str, sector: str, notional: float) -> None:
        self.total += notional
        self.by_strategy[strategy] = self.by_strategy.get(strategy, 0.0) + notional
        self.by_sector[sector] = self.by_sector.get(sector, 0.0) + notional

    def strategy(self, name: str) -> float:
        return self.by_strategy.get(name, 0.0)

    def sector(self, name: str) -> float:
        return self.by_sector.get(name, 0.0)


def _session_allows_trading(broker, now) -> bool:
    """True only while the regular session is open.

    The trader ticks on cron every 30 min from 08:00 to 14:30 CT regardless
    of holidays or half days, so without this it submits orders into a
    closed market. Alpaca accepts those and fills them at a later open, at a
    price nothing validated: on 2026-11-26 (Thanksgiving) a DIS 4/4 buy
    was submitted into a market that never opened, and sat 'accepted'
    overnight until the next morning's open.

    It also lets a stop-loss evaluate against a stale price before the
    open, which can fire an order that was never meant to.

    Fail closed: a holiday, an off-hours tick, or an unreachable calendar
    all mean "do not trade".
    """
    try:
        window = session_window(broker, now)
    except Exception:
        return False
    if window is None:
        return False
    open_dt, close_dt = window
    return in_session(now, open_dt, close_dt)


def _looks_like_option(symbol: str) -> bool:
    """Heuristic: OCC option symbols contain 6 expiry digits + 'C'/'P' + 8 strike digits."""
    import re
    return bool(re.match(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$", symbol))


def _check_option_liquidity(broker, symbol: str, cfg: OptionLiquidityConfig) -> LiquidityCheck:
    """Fetch option snapshot and validate liquidity. Fail-open if data unavailable."""
    try:
        snap = broker.get_option_snapshot(symbol)
        return check_option_liquidity(snap, cfg)
    except Exception as e:
        # If we can't verify, fail-closed — don't enter unknown-liquidity positions
        return LiquidityCheck.fail(f"Could not fetch snapshot: {e}")


def _log_cap_block(strat, registry) -> None:
    """Explain a silent no-proposal decision.

    A strategy at its position cap returns [] from evaluate(), which is
    indistinguishable from "the scanner found nothing". The trader then
    logs "tick complete" and looks healthy while a qualifying setup went
    unbought.

    2026-12-03: PYPL cleared all four criteria (the first such name
    since the bridge fix). At the 09:00 tick the strategy held 5
    positions — an NFLX exit had been submitted but not yet filled — so
    evaluate() returned [] and PYPL was never proposed, with nothing in
    the log to say why. The 09:30 tick proposed it and the risk layer
    denied it on budget. Both blocks were real; only one was visible.
    """
    cap = getattr(strat, "max_positions", None)
    if cap is None:
        return
    held = len(registry.by_strategy(strat.name))
    if held >= cap:
        print(f"[trader] {strat.name}: at position cap ({held}/{cap}) "
              f"— no entries this tick")


def _filter_pending(proposals, open_symbols: set):
    """Drop proposals for symbols that already have a working order.

    A pending order is not a position, so the strategy's own duplicate-symbol
    guard (which reads filled positions) cannot see it. Without this, every
    tick re-proposes the same symbol and each unfilled order stacks another
    one (2026-11-26: DIS 4/4, order sat 'accepted' unfilled, and the next
    tick would have bought it again).
    """
    return [p for p in proposals if p.symbol not in open_symbols]


def load_strategies(config: dict, universe: dict) -> list:
    """Discover enabled strategies from config. Each strategies/<name>.py exposes a Strategy subclass."""
    strategies = []
    for name, cfg in config["strategies"].items():
        if not cfg.get("enabled", False):
            continue
        try:
            module = importlib.import_module(f"strategies.{name}")
        except ImportError as e:
            print(f"[trader] Could not import strategies.{name}: {e}")
            continue
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, Strategy) and cls is not Strategy and cls.name == name:
                syms = filter_by_strategy(universe, name)
                params = {**cfg.get("params", {}), "universe": syms}
                try:
                    strategies.append(cls(**params))
                except TypeError:
                    strategies.append(cls())
                break
        else:
            print(f"[trader] No Strategy subclass with name={name!r} found in strategies/{name}.py")
    return strategies


def main():
    config_path = Path(__file__).parent / "config.yaml"
    config = yaml.safe_load(config_path.read_text())

    broker = Broker(paper=config["broker"]["paper"])
    registry = PositionRegistry()
    registry.sync_from_broker(broker)

    account = broker.get_account()
    buying_power = float(account.get("buying_power", 0) or 0)

    risk = RiskLayer(RiskConfig(**config["risk"]), buying_power)
    journal = Journal(config["journal"]["path"])

    # Restore strategy tags for positions carried over from previous runs.
    # The trader runs as a fresh process every 30 min via cron, so without this
    # the registry rebuilds from Alpaca with strategy=None — which makes every
    # strategy's manage() bail out early (position.strategy != self.name).
    # Result: exits never fire and by_strategy() always returns [].
    restored = 0
    for t in journal.data.get("trades", []):
        if t.get("status") == "open" and t.get("symbol") and t.get("strategy"):
            if t["symbol"] in registry.positions:
                registry.tag(t["symbol"], t["strategy"], t.get("tags") or {})
                restored += 1
                # Restore the peak price so trailing stops measure from the real
                # high-water mark, not from entry.
                peak = t.get("peak_price")
                if peak:
                    registry.positions[t["symbol"]].peak_price = float(peak)
    if restored:
        print(f"[trader] restored strategy tags for {restored} open position(s) from journal")

    universe = load_universe(config)
    print(f"[trader] universe: {len(universe['all'])} symbols "
          f"(core={len(universe['core'])}, defensive={sum(len(v) for v in universe['defensive'].values())}, "
          f"etfs={len(universe['etfs'])})")
    opt_liq = OptionLiquidityConfig(**config.get("option_liquidity", {}))
    print(f"[trader] option liquidity filter: OI>={opt_liq.min_open_interest}, "
          f"spread<={opt_liq.max_bid_ask_pct:.0%}, vol>={opt_liq.min_volume}")
    strategies = load_strategies(config, universe)

    now_ct = datetime.now(CENTRAL)
    if not _session_allows_trading(broker, now_ct):
        print(f"[trader] {datetime.now().isoformat()} outside regular session "
              f"({now_ct.strftime('%H:%M')} CT) — skipping tick")
        return

    print(f"[trader] {datetime.now().isoformat()} tick start")
    print(f"[trader] account buying_power=${buying_power:,.0f}")
    print(f"[trader] {len(registry.positions)} positions open, ${registry.total_exposure():,.0f} exposure")
    print(f"[trader] {len(strategies)} strategies loaded: {[s.name for s in strategies]}")

    # 1. Manage existing positions first (exits have priority)
    for pos in list(registry.positions.values()):
        # Update peak price (used by trailing-stop strategies)
        if pos.qty != 0:
            current_price = pos.market_value / abs(pos.qty)
            registry.update_peak(pos.symbol, current_price)
            # Persist peak across process restarts (trader runs fresh every 30 min).
            journal.update_peak(pos.symbol, registry.positions[pos.symbol].peak_price)
        for strat in strategies:
            action = strat.manage(pos, registry)
            if action is None:
                continue
            result = broker.submit_order(action.to_order())
            ok = "id" in result and not result.get("error")
            print(f"[trader] {'OK' if ok else 'DENY'} exit {pos.symbol} via {strat.name}: {result}")
            if ok:
                registry.tag(pos.symbol, strat.name, action.tags)
                # Journal the close. Without this, exits never update the
                # journal — stats stay at zero and stale "open" entries linger
                # (they'd get re-tagged on later ticks).
                exit_price = pos.market_value / abs(pos.qty) if pos.qty else 0.0
                pnl = (exit_price - pos.avg_entry_price) * abs(pos.qty)
                journal.record_close(pos.symbol, exit_price, pnl, reason="EXIT")
            break

    # 2. Re-sync after exits
    registry.sync_from_broker(broker)

    # 3. Evaluate strategies for new entries
    # Symbols with an open (unfilled) order must not receive a SECOND order.
    # An unfilled order is not a position, so the strategy-level duplicate
    # guard cannot see it — without this, every tick stacks another order on
    # the same symbol (2026-11-26: DIS bought 39 at 08:33 CT, order sat
    # 'accepted' unfilled, and the 09:30 tick would have submitted a second
    # 39-share buy for the same signal).
    try:
        open_symbols = {o.get("symbol") for o in broker.get_orders(status="open") if o.get("symbol")}
    except Exception as e:
        print(f"[trader] WARN: could not fetch open orders ({e}) — pending-order check skipped")
        open_symbols = set()
    if open_symbols:
        print(f"[trader] open orders pending: {sorted(open_symbols)}")

    tick_exposure = _TickExposure()

    for strat in strategies:
        proposals = _filter_pending(strat.evaluate(registry), open_symbols)
        if not proposals:
            _log_cap_block(strat, registry)
        for prop in proposals:
            # Option-liquidity check for option symbols (heuristic: contains expiry digits)
            if _looks_like_option(prop.symbol):
                liq = _check_option_liquidity(broker, prop.symbol, opt_liq)
                if not liq.liquid:
                    print(f"[trader] DENY entry {prop.symbol} ({strat.name}): illiquid ({liq.reason})")
                    continue
            registry.tag(prop.symbol, strat.name, prop.tags)
            strat_exposure = (sum(p.exposure() for p in registry.by_strategy(strat.name))
                              + tick_exposure.strategy(strat.name))
            sector = prop.tags.get("sector", "") or sector_for(universe, prop.symbol)
            sector_exposure = (sum(p.exposure() for p in registry.positions.values() if p.tags.get("sector") == sector)
                               + tick_exposure.sector(sector))

            check = risk.check_trade(
                current_exposure=registry.total_exposure() + tick_exposure.total,
                current_position_count=registry.count(),
                strategy=strat.name,
                proposed_exposure=_proposed_notional(prop),
                strategy_exposure=strat_exposure,
                sector=sector,
                sector_exposure=sector_exposure,
            )
            if not check.allowed:
                print(f"[trader] DENY entry {prop.symbol} ({strat.name}): {check.reason}")
                continue
            result = broker.submit_order(prop.to_order())
            ok = "id" in result and not result.get("error")
            print(f"[trader] {'OK' if ok else 'FAIL'} entry {prop.symbol} ({strat.name}): {result}")
            if ok:
                # Mark as pending so a second strategy in this same tick
                # cannot also buy the same symbol.
                open_symbols.add(prop.symbol)
                # Record the exposure this order just committed, so the NEXT
                # proposal in this tick is checked against a book that
                # includes it. The registry is only re-synced from the
                # broker between ticks.
                tick_exposure.add(strat.name, sector, _proposed_notional(prop))
                journal.record_open({**prop.__dict__, "order_id": result.get("id")})

    print(f"[trader] tick complete\n")


if __name__ == "__main__":
    main()