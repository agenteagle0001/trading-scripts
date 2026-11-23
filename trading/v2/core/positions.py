"""Position registry. Broker is source of truth; we tag and track."""
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Position:
    symbol: str
    qty: int                        # signed: +long, -short
    avg_entry_price: float
    market_value: float
    unrealized_pl: float
    cost_basis: float
    asset_class: str                # "us_equity" | "us_option"
    strategy: Optional[str] = None  # assigned by Registry tagger
    tags: dict = field(default_factory=dict)
    peak_price: float = 0.0         # highest price since entry (for trailing stops)

    @classmethod
    def from_alpaca(cls, raw: dict) -> "Position":
        return cls(
            symbol=raw["symbol"],
            qty=int(float(raw["qty"])),
            avg_entry_price=float(raw["avg_entry_price"]),
            market_value=float(raw["market_value"]),
            unrealized_pl=float(raw.get("unrealized_pl", 0)),
            cost_basis=float(raw.get("cost_basis", 0)),
            asset_class=raw.get("asset_class", "us_equity"),
        )

    def is_long(self) -> bool:
        return self.qty > 0

    def is_short(self) -> bool:
        return self.qty < 0

    def exposure(self) -> float:
        return abs(self.market_value)


class PositionRegistry:
    """Reconciles with broker each tick. Preserves strategy tags across syncs."""

    def __init__(self):
        self.positions: dict = {}

    def sync_from_broker(self, broker) -> None:
        raw = broker.get_positions()
        new = {p["symbol"]: Position.from_alpaca(p) for p in raw}
        for sym, pos in new.items():
            if sym in self.positions:
                pos.strategy = self.positions[sym].strategy
                pos.tags = self.positions[sym].tags
                pos.peak_price = self.positions[sym].peak_price
        self.positions = new

    def tag(self, symbol: str, strategy: str, tags: Optional[dict] = None) -> None:
        if symbol not in self.positions:
            return
        self.positions[symbol].strategy = strategy
        if tags:
            self.positions[symbol].tags.update(tags)

    def update_peak(self, symbol: str, current_price: float) -> None:
        """Track highest price seen for this position. Initialize on first call."""
        if symbol not in self.positions or current_price <= 0:
            return
        pos = self.positions[symbol]
        if pos.peak_price <= 0:
            pos.peak_price = pos.avg_entry_price or current_price
        pos.peak_price = max(pos.peak_price, current_price)

    def by_strategy(self, strategy_name: str) -> list:
        return [p for p in self.positions.values() if p.strategy == strategy_name]

    def untagged(self) -> list:
        return [p for p in self.positions.values() if p.strategy is None]

    def total_exposure(self) -> float:
        return sum(p.exposure() for p in self.positions.values())

    def count(self) -> int:
        return len(self.positions)