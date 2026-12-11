"""Risk gatekeeper. Every trade proposal passes through here before hitting broker.

What the percentages are measured against
----------------------------------------
**Buying power is margin, not size.** On this account the paper multiplier is
4: cash $13,395, buying power $84,039, equity $24,273. Every cap expressed
as a percentage of buying power is therefore a percentage of a LEVER:

    max exposure   0.60 x $84,039 = $50,423   (208% of equity)
    strategy budget 0.25 x $84,039 = $21,009  (87% of equity)
    sector cap     0.30 x $84,039 = $25,212  (104% of equity)

Those numbers look like risk limits and are not. The caps are now measured
against `config.base`:

    base: equity   (default) - the account's real size
    base: cash                - only what is actually deployable

Buying power is not an option. A cap measured against it cannot limit
anything, because the broker will always offer more of it.

Daily loss cap (2026-12-11)
---------------------------
The risk layer had exposure, position-count, per-strategy budget, sector and
drawdown guards. It had NO daily loss guard for the stock strategy, and on
2026-12-10 rsi_stock lost $612.93 (-2.5% of equity) without a single guard
firing: every one of them measures exposure or history, not what the day cost.

The cap counts REALIZED + UNREALIZED. MU's open leg was down $297.66 at the
time of the worst drawdown while the realized part of the day was only
-$102.72, so a realized-only cap would have let the bigger loss through.
"""
from collections import deque
from dataclasses import dataclass, field
from typing import Optional


# The bases a cap may be measured against. Buying power is deliberately not
# in the list: it is margin, and a percentage of margin is not a limit.
VALID_BASES = ("equity", "cash")


@dataclass
class RiskConfig:
    max_total_exposure_pct: float = 0.60
    max_open_positions: int = 8
    per_strategy_budget_pct: float = 0.25
    per_sector_cap_pct: float = 0.30
    drawdown_pause_pct: float = 0.10    # -10% rolling window triggers pause
    rolling_window: int = 20
    drawdown_min_trades: int = 10        # don't pause before we have data
    # What every percentage cap is measured against: "equity" or "cash".
    base: str = "equity"
    # Daily loss cap. 0 disables it. Per-strategy overrides live in
    # daily_loss_caps; this is the fallback for strategies with no entry.
    max_daily_loss_pct: float = 0.0
    daily_loss_caps: dict = field(default_factory=dict)


@dataclass
class RiskCheck:
    allowed: bool
    reason: str = ""

    @classmethod
    def ok(cls):
        return cls(allowed=True)

    @classmethod
    def deny(cls, reason: str):
        return cls(allowed=False, reason=reason)


class RiskLayer:
    def __init__(self, config: RiskConfig, buying_power: float,
                 equity: Optional[float] = None, cash: Optional[float] = None):
        self.config = config
        # Kept for reference only. No cap is measured against it.
        self.buying_power = float(buying_power or 0)
        self.equity = float(equity or 0)
        self.cash = float(cash or 0)

        self.base_name = (config.base or "equity").strip().lower()
        if self.base_name not in VALID_BASES:
            raise ValueError(
                f"risk base must be one of {VALID_BASES}, got {config.base!r}. "
                "Buying power is margin on this account, so a cap measured "
                "against it is a lever, not a limit."
            )

        if self.base_name == "equity":
            self.base_amount = self.equity or self.cash
        else:
            self.base_amount = self.cash or self.equity

        self._strategy_pnl: dict = {}
        self._daily_pnl: dict = {}

    @property
    def base_is_available(self) -> bool:
        """False when the broker gave us neither equity nor cash.

        A missing base is not a reason to fall back to buying power — that is
        the bug this file exists to prevent. It means: no entries.
        """
        return self.base_amount > 0

    def caps(self) -> dict:
        """The dollar caps in force right now. For the log and for tests."""
        b = self.base_amount
        return {
            "base_name": self.base_name,
            "base_amount": b,
            "max_total_exposure": b * self.config.max_total_exposure_pct,
            "strategy_budget": b * self.config.per_strategy_budget_pct,
            "sector_cap": b * self.config.per_sector_cap_pct,
        }

    def record_pnl(self, strategy: str, pnl: float) -> None:
        if strategy not in self._strategy_pnl:
            self._strategy_pnl[strategy] = deque(maxlen=self.config.rolling_window)
        self._strategy_pnl[strategy].append(pnl)

    def set_daily_pnl(self, strategy: str, realized: float, unrealized: float) -> None:
        """Today's P&L for a strategy: what is booked plus what is on the book."""
        self._daily_pnl[strategy] = {
            "realized": float(realized),
            "unrealized": float(unrealized),
        }

    def daily_pnl(self, strategy: str) -> float:
        d = self._daily_pnl.get(strategy, {"realized": 0.0, "unrealized": 0.0})
        return d["realized"] + d["unrealized"]

    def _in_drawdown_pause(self, strategy: str) -> bool:
        history = self._strategy_pnl.get(strategy)
        if not history or len(history) < self.config.drawdown_min_trades:
            return False
        cum_pnl = sum(history)
        # Pause if rolling 20-trade PnL is worse than -X% of $10k notional baseline
        threshold = -10000 * self.config.drawdown_pause_pct
        return cum_pnl < threshold

    def check_trade(
        self,
        current_exposure: float,
        current_position_count: int,
        strategy: str,
        proposed_exposure: float,
        strategy_exposure: float = 0.0,
        sector: str = "",
        sector_exposure: float = 0.0,
    ) -> RiskCheck:
        cfg = self.config
        if not self.base_is_available:
            # Fail closed: without a real base there is no limit to check
            # against, and guessing one is how this bug happened.
            return RiskCheck.deny(
                f"Risk base unavailable ({self.base_name}) — no entries this tick"
            )
        base = self.base_amount
        max_total = base * cfg.max_total_exposure_pct
        if current_exposure + proposed_exposure > max_total:
            return RiskCheck.deny(
                f"Total exposure ${current_exposure + proposed_exposure:.0f} > cap ${max_total:.0f}"
            )
        if current_position_count >= cfg.max_open_positions:
            return RiskCheck.deny(f"Already at max {cfg.max_open_positions} positions")
        budget = base * cfg.per_strategy_budget_pct
        if strategy_exposure + proposed_exposure > budget:
            return RiskCheck.deny(
                f"Strategy {strategy} budget ${strategy_exposure + proposed_exposure:.0f} > ${budget:.0f}"
            )
        if sector:
            sector_cap = base * cfg.per_sector_cap_pct
            if sector_exposure + proposed_exposure > sector_cap:
                return RiskCheck.deny(
                    f"Sector {sector} cap ${sector_exposure + proposed_exposure:.0f} > ${sector_cap:.0f}"
                )
        if self._in_drawdown_pause(strategy):
            return RiskCheck.deny(f"Strategy {strategy} in drawdown pause")
        # Daily loss cap — the day already cost too much, so no new entries.
        cap_pct = (cfg.daily_loss_caps or {}).get(strategy, cfg.max_daily_loss_pct)
        if cap_pct and cap_pct > 0:
            day_pnl = self.daily_pnl(strategy)
            cap_dollars = base * cap_pct
            if day_pnl <= -cap_dollars:
                return RiskCheck.deny(
                    f"Daily loss cap for {strategy}: ${day_pnl:,.0f} today "
                    f"(cap -${cap_dollars:,.0f} = {cap_pct:.0%} of {self.base_name})"
                )
        return RiskCheck.ok()
