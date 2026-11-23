"""Trade journal. Always recomputes stats from raw trades (fixes stale-stats bug)."""
import json
from datetime import datetime
from pathlib import Path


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

    def record_close(self, symbol: str, exit_price: float, pnl: float, reason: str = "") -> None:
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
            t["status"] = "closed"
            t["timestamp_close"] = datetime.now().isoformat()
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