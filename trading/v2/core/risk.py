"""Risk gatekeeper. Every trade proposal passes through here before hitting broker."""
from collections import deque
from dataclasses import dataclass


@dataclass
class RiskConfig:
    max_total_exposure_pct: float = 0.60
    max_open_positions: int = 8
    per_strategy_budget_pct: float = 0.25
    per_sector_cap_pct: float = 0.30
    drawdown_pause_pct: float = 0.10    # -10% rolling window triggers pause
    rolling_window: int = 20
    drawdown_min_trades: int = 10        # don't pause before we have data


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
    def __init__(self, config: RiskConfig, buying_power: float):
        self.config = config
        self.buying_power = buying_power
        self._strategy_pnl: dict = {}

    def record_pnl(self, strategy: str, pnl: float) -> None:
        if strategy not in self._strategy_pnl:
            self._strategy_pnl[strategy] = deque(maxlen=self.config.rolling_window)
        self._strategy_pnl[strategy].append(pnl)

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
        max_total = self.buying_power * cfg.max_total_exposure_pct
        if current_exposure + proposed_exposure > max_total:
            return RiskCheck.deny(
                f"Total exposure ${current_exposure + proposed_exposure:.0f} > cap ${max_total:.0f}"
            )
        if current_position_count >= cfg.max_open_positions:
            return RiskCheck.deny(f"Already at max {cfg.max_open_positions} positions")
        budget = self.buying_power * cfg.per_strategy_budget_pct
        if strategy_exposure + proposed_exposure > budget:
            return RiskCheck.deny(
                f"Strategy {strategy} budget ${strategy_exposure + proposed_exposure:.0f} > ${budget:.0f}"
            )
        if sector:
            sector_cap = self.buying_power * cfg.per_sector_cap_pct
            if sector_exposure + proposed_exposure > sector_cap:
                return RiskCheck.deny(
                    f"Sector {sector} cap ${sector_exposure + proposed_exposure:.0f} > ${sector_cap:.0f}"
                )
        if self._in_drawdown_pause(strategy):
            return RiskCheck.deny(f"Strategy {strategy} in drawdown pause")
        return RiskCheck.ok()