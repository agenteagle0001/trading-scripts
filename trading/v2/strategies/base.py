"""Strategy interface. All strategies implement this ABC."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from core.broker import Order
    from core.positions import PositionRegistry


@dataclass
class TradeProposal:
    """A strategy's suggestion. Goes through risk check before execution."""
    symbol: str
    qty: int
    side: str                       # "buy" | "sell"
    type: str = "market"
    limit_price: Optional[float] = None
    strategy: str = ""
    tags: dict = field(default_factory=dict)
    # Dollar value of this proposal, when the strategy knows it. The risk
    # layer measures existing positions in real dollars (Position.exposure()
    # is market_value), so a proposal measured in anything else is compared
    # against the budget in the wrong unit. Set this to qty * price.
    # None means "unknown" and the caller falls back to its own estimate.
    notional: Optional[float] = None
    # Why this proposal exits a position (stop_loss, take_profit,
    # trailing_stop, ...). Set by manage(); the trader journals it as
    # exit_reason. Empty on entry proposals. Not sent to the broker.
    reason: str = ""

    def to_order(self):
        from core.broker import Order
        return Order(
            symbol=self.symbol,
            qty=self.qty,
            side=self.side,
            type=self.type,
            limit_price=self.limit_price,
        )


class Strategy(ABC):
    """Abstract base. Subclass and implement evaluate() and manage()."""
    name: str = ""

    @abstractmethod
    def evaluate(self, registry) -> list:
        """Return new entry proposals based on current market state."""
        pass

    @abstractmethod
    def manage(self, position, registry) -> Optional[TradeProposal]:
        """Return exit/rebalance proposal for an open position, or None to hold."""
        pass

    def tag_position(self, proposal: TradeProposal) -> dict:
        """Optional metadata attached to positions for risk tracking."""
        return proposal.tags or {}