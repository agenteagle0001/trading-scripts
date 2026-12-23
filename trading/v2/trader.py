#!/usr/bin/env python3
"""Unified trader. Single main loop, shared risk layer, multiple strategies."""
import importlib
import inspect
import os
import sys
import time
from datetime import datetime
from typing import Optional
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.broker import Broker
from core.journal import Journal
from core.options_filter import LiquidityCheck, OptionLiquidityConfig, check_option_liquidity
from core.positions import PositionRegistry
from core.risk import RiskConfig, RiskLayer
from core.session import CENTRAL, in_session, session_window
from core.skip_list import load_active_skip_list, resolve_skip_list_path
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


def _filled_price(order_body: dict):
    """The broker's average fill price for an order, if it filled.

    The order body Alpaca returns carries filled_avg_price once the order is
    filled. That is the price the position was actually opened or closed at,
    and the only price a journal row can reconcile against.
    """
    if not order_body:
        return None
    raw = order_body.get("filled_avg_price")
    if raw in (None, "", "0", "0.0"):
        return None
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None
    return price or None


def _filled_qty(order_body: dict):
    """The broker's filled quantity for an order, if it filled."""
    if not order_body:
        return None
    raw = order_body.get("filled_qty")
    if raw in (None, "", "0", "0.0"):
        return None
    try:
        qty = float(raw)
    except (TypeError, ValueError):
        return None
    return qty or None


def _post_loss_guard(journal, prop, strat, now=None) -> str:
    """Reason to deny an entry because the last trade in this symbol failed.

    Two rules, both born from the 2026-12-10 MU loss:

    1. Loss cooldown — a symbol closed at a loss within N hours (default 24)
       is not re-entered at all. MU's re-entry came 30 minutes after its
       stop-out, so even a 4h cooldown catches it.

    2. Unchanged signal — a re-entry whose score matches the score on the
       losing entry is the SAME signal that just failed, so it is blocked
       even once the cooldown has expired. Freshness was never the issue:
       MAX_SCAN_AGE_HOURS is 2.0 and every MU scan from 14:30 to 20:30 CT
       carried the identical score of 106.1.

    Returns a reason string, or None when the entry is allowed.
    """
    cooldown_hours = float(getattr(strat, "loss_cooldown_hours", 0) or 0)
    lookback_days = float(getattr(strat, "signal_change_lookback_days", 0) or 0)
    epsilon = float(getattr(strat, "signal_change_epsilon", 0) or 0)

    if cooldown_hours > 0:
        recent = journal.last_loss(prop.symbol, within_hours=cooldown_hours, now=now)
        if recent:
            return (f"loss cooldown — {prop.symbol} closed at a loss "
                    f"(${float(recent.get('exit_pnl') or 0):,.2f}) at "
                    f"{recent.get('timestamp_close')}; no re-entry for "
                    f"{cooldown_hours:g}h")

    if lookback_days > 0 and epsilon > 0:
        prior = journal.last_loss_within_days(prop.symbol, lookback_days, now=now)
        if prior:
            entry_score = (prior.get("tags") or {}).get("score")
            cur_score = (prop.tags or {}).get("score")
            if entry_score is not None and cur_score is not None:
                try:
                    delta = abs(float(cur_score) - float(entry_score))
                except (TypeError, ValueError):
                    delta = None
                if delta is not None and delta <= epsilon:
                    return (f"signal unchanged — score {cur_score} matches the "
                            f"losing entry's score {entry_score} "
                            f"(last loss ${float(prior.get('exit_pnl') or 0):,.2f})")
    return None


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


def _sync_entry_fills(journal, broker) -> int:
    """Backfill the broker's fill price onto OPEN journal rows booked at the proposal price.

    A market order's submit response usually comes back before the fill
    (status pending_new / accepted, filled_avg_price null), so the entry path
    records fill_source="proposal" and no entry_price. Nothing ever came back
    for it: update_entry_fill() existed but no caller used it, so rows kept
    the scanner's price. On 2026-12-21 both open rows (ORCL, MU) were still
    "proposal". This runs once per tick and asks the broker for each such
    row's entry order.

    Only OPEN rows are touched; closed history is left to
    scripts/reconcile_journal.py (report-only by default).
    Returns the number of rows updated.
    """
    updated = 0
    for t in journal.data.get("trades", []):
        if t.get("status") != "open":
            continue
        if t.get("fill_source") == "broker" and t.get("entry_price"):
            continue
        order_id = t.get("order_id")
        symbol = t.get("symbol")
        if not order_id or not symbol:
            continue
        try:
            order = broker.get_order(order_id)
        except Exception as e:
            print(f"[trader] WARN: could not read entry order {order_id} for {symbol}: {e}")
            continue
        if not isinstance(order, dict) or order.get("symbol", symbol) != symbol:
            continue
        price = _filled_price(order)
        if not price:
            continue  # not filled yet; try again next tick
        qty = _filled_qty(order) or float(t.get("qty") or 0)
        if journal.update_entry_fill(symbol, order_id, price, qty):
            updated += 1
            print(f"[trader] journal: {symbol} entry fill {price:.4f} x {qty:g} "
                  f"(was {t.get('fill_source') or 'unset'})")
    return updated


# Exit-fill polling. Market exits come back pending_new with
# filled_avg_price null (MU and ORCL on 2026-12-22), so the submit response
# alone cannot give the fill. Poll the order briefly; if it still has not
# filled, the row is journaled at the mark and _sync_exit_fills() replaces
# it on a later tick.
EXIT_FILL_POLL_ATTEMPTS = 6
EXIT_FILL_POLL_DELAY = 0.5
# How far back _sync_exit_fills looks for closed rows booked at a mark.
EXIT_SYNC_LOOKBACK_DAYS = 7


def _await_fill(broker, result, attempts: int = None, delay: float = None) -> dict:
    """Return the order once it is filled, or the latest order body seen.

    Never raises: a lookup error just returns what we already have, and the
    caller falls back to its mark price.
    """
    attempts = EXIT_FILL_POLL_ATTEMPTS if attempts is None else attempts
    delay = EXIT_FILL_POLL_DELAY if delay is None else delay
    if not isinstance(result, dict) or _filled_price(result):
        return result
    order_id = result.get("id")
    if not order_id or not hasattr(broker, "get_order"):
        return result
    latest = result
    for _ in range(max(attempts, 0)):
        if delay:
            time.sleep(delay)
        try:
            order = broker.get_order(order_id)
        except Exception as e:
            print(f"[trader] WARN: could not poll order {order_id}: {e}")
            return latest
        if isinstance(order, dict):
            latest = order
            if _filled_price(order):
                return order
            if order.get("status") in ("canceled", "expired", "rejected"):
                return order
    return latest


def _parse_local_ts(value):
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is not None:
        ts = ts.astimezone().replace(tzinfo=None)
    return ts


def _find_exit_order_fallback(row, closed_orders, trades):
    """Find the order that closed a row when no exit_order_id was recorded.

    Older rows (before exit_order_id was written) need this. The exit is the
    earliest FILLED order on the symbol, on the closing side, submitted after
    the row opened and no later than a few minutes after the row closed. If a
    later lot of the same symbol was opened before that order, that later
    entry bounds the search. If two orders tie, the match is ambiguous and
    nothing is returned.
    """
    from datetime import timedelta
    opened = _parse_local_ts(row.get("timestamp_open"))
    closed = _parse_local_ts(row.get("timestamp_close"))
    if not opened or not closed:
        return None
    closing_side = "buy" if Journal.is_short(row) else "sell"
    deadline = closed + timedelta(minutes=15)
    for other in trades:
        if other is row or other.get("symbol") != row.get("symbol"):
            continue
        o_open = _parse_local_ts(other.get("timestamp_open"))
        if o_open and opened < o_open:
            deadline = min(deadline, o_open)
    candidates = []
    for o in closed_orders:
        if o.get("symbol") != row.get("symbol") or o.get("side") != closing_side:
            continue
        if o.get("id") == row.get("order_id") or not _filled_price(o):
            continue
        sub = _parse_local_ts(o.get("submitted_at") or o.get("created_at"))
        if not sub or sub <= opened or sub > deadline:
            continue
        candidates.append((sub, o))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        return None
    return candidates[0][1]


def _sync_exit_fills(journal, broker, now=None) -> int:
    """Backfill the broker's exit fill onto recently CLOSED rows booked at a mark.

    The exit path records the mark price when the exit order has not filled
    by the time the row is closed (exit_fill_source="mark"). Nothing came
    back for it afterwards: on 2026-12-22 MU was booked at a $759.05 mark
    (fill $752.21) and ORCL at $117.85 (fill $117.45). This runs once per
    tick, looks up each such row's exit order (by exit_order_id, or by
    matching when the id is missing), and rewrites exit_price, exit_qty and
    exit_pnl from the fill.

    Only rows closed within EXIT_SYNC_LOOKBACK_DAYS and not already
    "broker" are touched; older history belongs to
    scripts/reconcile_journal.py. Idempotent: a synced row is "broker".
    Returns the number of rows updated.
    """
    from datetime import timedelta
    now = now or datetime.now()
    cutoff = now - timedelta(days=EXIT_SYNC_LOOKBACK_DAYS)
    trades = journal.data.get("trades", [])
    pending = []
    for t in trades:
        if t.get("status") != "closed" or t.get("exit_fill_source") == "broker":
            continue
        closed = _parse_local_ts(t.get("timestamp_close"))
        if closed is None or closed < cutoff:
            continue
        pending.append(t)
    if not pending:
        return 0

    closed_orders = None
    if any(not t.get("exit_order_id") for t in pending) and hasattr(broker, "get_orders_paged"):
        try:
            closed_orders = broker.get_orders_paged(status="closed")
        except Exception as e:
            print(f"[trader] WARN: could not list closed orders for exit matching: {e}")

    groups = {}
    for t in pending:
        order = None
        oid = t.get("exit_order_id")
        if oid:
            try:
                order = broker.get_order(oid)
            except Exception as e:
                print(f"[trader] WARN: could not read exit order {oid} for {t.get('symbol')}: {e}")
                continue
        elif closed_orders is not None:
            order = _find_exit_order_fallback(t, closed_orders, trades)
            oid = order.get("id") if order else None
        if not isinstance(order, dict) or not oid:
            continue
        if order.get("symbol", t.get("symbol")) != t.get("symbol"):
            continue
        price = _filled_price(order)
        if not price:
            continue  # not filled yet, or never filled; try again next tick
        groups.setdefault(oid, {"price": price, "qty": _filled_qty(order), "rows": []})["rows"].append(t)

    updated = 0
    for oid, g in groups.items():
        before = [(r.get("symbol"), r.get("exit_price"), r.get("exit_pnl")) for r in g["rows"]]
        journal.apply_exit_fill(g["rows"], g["price"], g["qty"], oid)
        for r, (sym, old_px, old_pnl) in zip(g["rows"], before):
            updated += 1
            print(f"[trader] journal: {sym} exit fill {g['price']:.4f} "
                  f"(was {float(old_px or 0):.4f}); pnl {float(old_pnl or 0):+,.2f} -> "
                  f"{float(r.get('exit_pnl') or 0):+,.2f}")
    return updated


def _skip_list_block(prop, active_skips, registry) -> Optional[dict]:
    """The active skip-list entry blocking this proposal, or None.

    Only proposals that OPEN or ADD to a position are blocked. A proposal
    that reduces or closes an existing position (sell against a long, buy
    against a short) is an exit and is never blocked. Exits from
    strat.manage() do not pass through here at all.
    """
    if not active_skips:
        return None
    sym = str(getattr(prop, "symbol", "") or "").upper()
    entry = active_skips.get(sym)
    if entry is None:
        return None
    pos = registry.positions.get(prop.symbol) if registry is not None else None
    if pos is not None and pos.qty:
        side = str(getattr(prop, "side", "") or "").lower()
        if (pos.qty > 0 and side == "sell") or (pos.qty < 0 and side == "buy"):
            return None
    return entry


def main():
    config_path = Path(__file__).parent / "config.yaml"
    config = yaml.safe_load(config_path.read_text())

    broker = Broker(paper=config["broker"]["paper"])
    registry = PositionRegistry()
    registry.sync_from_broker(broker)

    account = broker.get_account()
    buying_power = float(account.get("buying_power", 0) or 0)

    # Percentage limits are measured against EQUITY or CASH, never against
    # buying power: on this account buying power is 4x cash (paper
    # multiplier), so a cap taken against it is a lever, not a limit.
    # If the broker gives us neither, the risk layer fails closed (no
    # entries) rather than quietly falling back to margin.
    equity = float(account.get("equity") or account.get("portfolio_value") or 0)
    cash = float(account.get("cash") or 0)
    risk = RiskLayer(RiskConfig(**config["risk"]), buying_power, equity=equity, cash=cash)
    journal = Journal(config["journal"]["path"])

    # Replace proposal prices with the broker's fills on open rows before
    # anything below reads the journal.
    _sync_entry_fills(journal, broker)
    # Replace mark prices with the broker's exit fills on recently closed rows.
    _sync_exit_fills(journal, broker)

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

    # Daily P&L per strategy, for the daily loss cap (fix 4). Realized comes
    # from the journal, unrealized from the live registry. Both are needed:
    # on 12/10 the open MU leg was down $297 while the realized part of the
    # day was only -$102, so a realized-only cap misses the bigger loss.
    for strat in strategies:
        realized = journal.realized_today(strat.name)
        unrealized = sum(float(p.unrealized_pl or 0) for p in registry.by_strategy(strat.name))
        risk.set_daily_pnl(strat.name, realized, unrealized)
        if realized or unrealized:
            print(f"[trader] {strat.name} today: realized ${realized:+,.2f} "
                  f"unrealized ${unrealized:+,.2f}")

    now_ct = datetime.now(CENTRAL)
    if not _session_allows_trading(broker, now_ct):
        print(f"[trader] {datetime.now().isoformat()} outside regular session "
              f"({now_ct.strftime('%H:%M')} CT) — skipping tick")
        return

    print(f"[trader] {datetime.now().isoformat()} tick start")
    print(f"[trader] account equity=${equity:,.0f} cash=${cash:,.0f} "
          f"buying_power=${buying_power:,.0f}")
    caps = risk.caps()
    print(f"[trader] risk base: {caps['base_name']} ${caps['base_amount']:,.0f} "
          f"(buying power is NOT used for caps)")
    print(f"[trader] caps: max exposure ${caps['max_total_exposure']:,.0f} | "
          f"strategy budget ${caps['strategy_budget']:,.0f} | "
          f"sector cap ${caps['sector_cap']:,.0f}")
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
                # The broker's fill price is the truth (fix 5). A mark
                # price at tick time is only what the ticker last showed:
                # MU's 12/10 exit was booked from a $738.32 mark when the
                # fill was $737.46, and the row never reconciled.
                exit_price = pos.market_value / abs(pos.qty) if pos.qty else 0.0
                fill_source = "mark"
                # The submit response is usually pending_new; poll briefly for
                # the fill before falling back to the mark (the next ticks'
                # _sync_exit_fills picks up anything still unfilled).
                fill_order = _await_fill(broker, result)
                fill_price = _filled_price(fill_order)
                filled_qty = _filled_qty(fill_order)
                if fill_price:
                    exit_price = fill_price
                    fill_source = "broker"
                qty_closed = abs(pos.qty)
                if filled_qty and filled_qty < qty_closed:
                    qty_closed = filled_qty
                direction = -1.0 if pos.qty < 0 else 1.0
                pnl = (exit_price - pos.avg_entry_price) * qty_closed * direction
                # Record WHICH exit fired (stop_loss, take_profit,
                # trailing_stop, ...) instead of a generic "EXIT", so exit
                # behaviour can be analysed from the journal.
                exit_reason = getattr(action, "reason", "") or "exit"
                journal.record_close(pos.symbol, exit_price, pnl, reason=exit_reason,
                                     fill_source=fill_source,
                                     order_id=result.get("id", ""))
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

    # Skip list (earnings / news / manual blocks). Loaded once per tick.
    # Fail-open: a missing, empty or malformed file means no skips.
    try:
        skip_path = resolve_skip_list_path(config, Path(__file__).parent)
        active_skips = load_active_skip_list(skip_path)
    except Exception as e:
        print(f"[trader] WARN: skip list unavailable ({e}) — no symbols skipped")
        active_skips = {}
    if active_skips:
        print(f"[trader] skip list active: {sorted(active_skips)}")

    tick_exposure = _TickExposure()

    for strat in strategies:
        proposals = _filter_pending(strat.evaluate(registry), open_symbols)
        if not proposals:
            _log_cap_block(strat, registry)
        for prop in proposals:
            # Skip list: no NEW entries in a symbol blocked for earnings,
            # news or manually. Exits are handled above and never checked.
            skip = _skip_list_block(prop, active_skips, registry)
            if skip:
                print(f"[trader] SKIP_LIST: blocking new entry for {prop.symbol} "
                      f"({skip.get('source', '?')}: {skip.get('reason', '')}, "
                      f"expires {skip.get('expires_at', 'never')}) [{strat.name}]")
                continue
            # Post-loss cooldown + unchanged-signal gate (fixes 1 and 2).
            # A symbol that just failed must not be re-bought on the same
            # signal: MU was re-entered 30 minutes after its stop-out, with
            # the identical scanner score (106.1) that had just failed.
            blocked = _post_loss_guard(journal, prop, strat)
            if blocked:
                print(f"[trader] DENY entry {prop.symbol} ({strat.name}): {blocked}")
                continue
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
                # Record the broker's fill, not the proposal's price (fix 5).
                # The proposal's notional is qty x the scanner's price, which
                # is not what the broker paid: MU leg 1 on 12/10 was booked at
                # $739.08 when the fill was $754.58.
                row = {**prop.__dict__, "order_id": result.get("id")}
                fill_price = _filled_price(result)
                filled_qty = _filled_qty(result)
                if fill_price:
                    row["entry_price"] = fill_price
                    row["entry_qty"] = filled_qty or prop.qty
                    row["entry_notional"] = round(fill_price * (filled_qty or prop.qty), 2)
                    row["notional"] = row["entry_notional"]
                    row["fill_source"] = "broker"
                else:
                    row["fill_source"] = "proposal"
                journal.record_open(row)

    print(f"[trader] tick complete\n")


if __name__ == "__main__":
    main()