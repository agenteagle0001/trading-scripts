"""Trade journal. Always recomputes stats from raw trades (fixes stale-stats bug).

What this file is the source of truth for
-----------------------------------------
Three of the 2026-12-11 fixes read from here, so the fields they need are
documented rather than implied:

  * last_loss()      - the post-loss cooldown (fix 1) and the unchanged-signal
                        gate (fix 2). Both need to know that a symbol just
                        failed, when it failed, and what the entry score was.
  * realized_today() - the daily loss cap (fix 4). Realized P&L for the day,
                        per strategy.
  * entry_price / fill_source - journal reconciliation (fix 5). A row is only
                        worth as much as the price it was booked at, and the
                        proposal's price is NOT the fill price.

Price sources, and why they are kept apart
-------------------------------------------
Before 2026-12-11 a row mixed two different prices:

  entry: notional = qty x SCAN price (the price the scanner file said)
  exit:  exit_pnl = (mark price at tick time - avg_entry_price) x qty

Neither is what the broker did. MU leg 1 on 12/10 was booked at a $739.08
scan price when the broker filled it at $754.58, and its exit was booked from
a mark ($738.32) when the fill was $737.46. So the journal could not be
reconciled against broker truth: the rows disagreed with the account.

Rows now carry the broker's fill explicitly:
  entry_price  - the broker's average fill price (fill_source="broker")
  entry_qty    - the broker's filled quantity
  exit_price   - the broker's average fill price, when the exit filled
  fill_source  - "broker" (real fill) or "mark"/"proposal" (fallback)
"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


def _parse_ts(value) -> Optional[datetime]:
    """Parse an ISO timestamp written by this journal. Returns None if unusable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


class Journal:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()

    def _load(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"trades": [], "stats": {"total_pnl": 0.0, "wins": 0, "losses": 0, "closed": 0}}

    def _save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, default=str))
        tmp.rename(self.path)

    def record_open(self, trade: dict) -> None:
        trade["timestamp_open"] = datetime.now().isoformat()
        trade["status"] = "open"
        self.data["trades"].append(trade)
        self._save()

    def update_peak(self, symbol: str, peak_price: float) -> None:
        """Persist the highest price seen since entry for open lots of a symbol.

        Without this, peak_price resets to 0 on every process restart, the
        trailing stop measures from entry instead of the real peak, and it
        silently degenerates into a duplicate of the fixed stop-loss.
        """
        changed = False
        for t in self.data["trades"]:
            if t.get("symbol") == symbol and t.get("status") == "open":
                t["peak_price"] = peak_price
                changed = True
        if changed:
            self._save()

    def record_close(self, symbol: str, exit_price: float, pnl: float,
                     reason: str = "", fill_source: str = "mark",
                     order_id: str = "") -> None:
        # Close ALL open lots for this symbol. A position may be built from
        # several fills (one journal entry per buy), while the broker holds them
        # as a single position. P&L is allocated per-lot by qty so the sum of
        # the entries equals the position-level P&L (no double-counting).
        lots = [t for t in self.data["trades"]
                if t.get("symbol") == symbol and t.get("status") == "open"]
        if not lots:
            return
        total_qty = sum(float(t.get("qty", 0) or 0) for t in lots) or 1.0
        for t in lots:
            t["exit_price"] = exit_price
            t["exit_pnl"] = round(pnl * (float(t.get("qty", 0) or 0) / total_qty), 2)
            t["exit_reason"] = reason
            t["exit_fill_source"] = fill_source
            # The exit order's id, so the row can be reconciled against the
            # broker's fill without guessing which sell order closed it.
            if order_id:
                t["exit_order_id"] = order_id
            t["status"] = "closed"
            t["timestamp_close"] = datetime.now().isoformat()
        self._recompute_stats()
        self._save()

    # ------------------------------------------------------------------
    # 2026-12-11: the three queries the new guards need
    # ------------------------------------------------------------------

    def last_loss(self, symbol: str, within_hours: Optional[float] = None,
                  now: Optional[datetime] = None) -> Optional[dict]:
        """The most recent CLOSED LOSS for a symbol.

        within_hours=None means "no time limit" (the most recent loss ever).
        A positive value restricts the search to losses that closed within that
        many hours.

        Returns the trade row (tags included) or None. The tags carry the
        entry score, which the unchanged-signal gate compares against.
        """
        if now is None:
            now = datetime.now()
        cutoff = None
        if within_hours is not None:
            cutoff = now - timedelta(hours=float(within_hours))
        best = None
        best_ts = None
        for t in self.data["trades"]:
            if t.get("symbol") != symbol:
                continue
            if t.get("status") != "closed":
                continue
            if (t.get("exit_pnl") or 0) >= 0:
                continue
            ts = _parse_ts(t.get("timestamp_close"))
            if ts is None:
                continue
            if cutoff is not None and ts < cutoff:
                continue
            if best is None or ts > best_ts:
                best, best_ts = t, ts
        return best

    def last_loss_within_days(self, symbol: str, days: float,
                              now: Optional[datetime] = None) -> Optional[dict]:
        """Most recent loss on a symbol that closed in the last N days."""
        if now is None:
            now = datetime.now()
        cutoff = now - timedelta(days=float(days))
        best = None
        best_ts = None
        for t in self.data["trades"]:
            if t.get("symbol") != symbol or t.get("status") != "closed":
                continue
            if (t.get("exit_pnl") or 0) >= 0:
                continue
            ts = _parse_ts(t.get("timestamp_close"))
            if ts is None or ts < cutoff:
                continue
            if best is None or ts > best_ts:
                best, best_ts = t, ts
        return best

    def realized_today(self, strategy: Optional[str] = None,
                       now: Optional[datetime] = None) -> float:
        """Realized P&L closed today (Central date), optionally per strategy.

        Used by the daily loss cap. Unrealized P&L is added by the caller from
        the live registry: on 2026-12-10 the open MU leg was down $297 while
        the realized part of the day was only -$102, so a realized-only cap
        would have missed the larger loss.
        """
        if now is None:
            now = datetime.now()
        today = now.date()
        total = 0.0
        for t in self.data["trades"]:
            if t.get("status") != "closed":
                continue
            if strategy is not None and t.get("strategy") != strategy:
                continue
            ts = _parse_ts(t.get("timestamp_close"))
            if ts is None or ts.date() != today:
                continue
            total += float(t.get("exit_pnl") or 0)
        return round(total, 2)

    def update_entry_fill(self, symbol: str, order_id: str, price: float,
                          qty: float, source: str = "broker") -> bool:
        """Write the broker's actual fill into the open row for an entry.

        The proposal's price is what the scanner said; the broker's
        filled_avg_price is what happened. Rows that record the second one
        reconcile against the account; rows that record the first one do not.

        Returns True when a row was updated.
        """
        changed = False
        for t in self.data["trades"]:
            if t.get("status") != "open":
                continue
            if t.get("symbol") != symbol:
                continue
            if order_id and t.get("order_id") and t["order_id"] != order_id:
                continue
            t["entry_price"] = price
            t["entry_qty"] = qty
            t["entry_notional"] = round(price * qty, 2)
            t["notional"] = round(price * qty, 2)
            t["fill_source"] = source
            changed = True
        if changed:
            self._save()
        return changed

    @staticmethod
    def is_short(t: dict) -> bool:
        """True for a row opened by a sell (short). rsi_stock rows are all buys."""
        return str(t.get("side") or "buy").lower() in ("sell", "short", "sell_short")

    def apply_exit_fill(self, rows: list, exit_price: float, exit_qty=None,
                        exit_order_id: str = "") -> None:
        """Write the broker's exit fill onto CLOSED rows and recompute their P&L.

        P&L uses the row's own entry price (the broker's fill once the entry
        was synced) and the row's qty, capped by the exit order's filled qty.
        A short's P&L is (entry - exit) x qty.
        """
        for t in rows:
            qty = float(t.get("qty", 0) or 0)
            if exit_qty:
                qty = min(qty, float(exit_qty)) if qty else float(exit_qty)
            entry = t.get("entry_price")
            if entry in (None, "", 0):
                base_qty = float(t.get("qty", 0) or 0)
                entry = (float(t.get("notional") or 0) / base_qty) if base_qty else 0.0
            entry = float(entry or 0)
            direction = -1.0 if self.is_short(t) else 1.0
            t["exit_price"] = exit_price
            t["exit_qty"] = qty
            t["exit_pnl"] = round((exit_price - entry) * qty * direction, 2)
            if entry:
                t["exit_pnl_pct"] = round((exit_price / entry - 1) * 100 * direction, 4)
            t["exit_fill_source"] = "broker"
            if exit_order_id:
                t["exit_order_id"] = exit_order_id
        self._recompute_stats()
        self._save()

    def _recompute_stats(self) -> None:
        closed = [t for t in self.data["trades"] if t.get("status") == "closed"]
        wins = sum(1 for t in closed if (t.get("exit_pnl") or 0) > 0)
        losses = sum(1 for t in closed if (t.get("exit_pnl") or 0) <= 0)
        total_pnl = sum((t.get("exit_pnl") or 0) for t in closed)
        self.data["stats"] = {
            "total_pnl": round(total_pnl, 2),
            "wins": wins,
            "losses": losses,
            "closed": len(closed),
            "updated_at": datetime.now().isoformat(),
        }
