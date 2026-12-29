"""Spending limits. The factory stops, cleanly and resumably, rather than run up a bill."""
from __future__ import annotations


class BudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, daily_limit_usd: float, spent_today: float = 0.0):
        self.limit = daily_limit_usd
        self.spent = spent_today

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.spent)

    def check(self) -> None:
        if self.limit > 0 and self.spent >= self.limit:
            raise BudgetExceeded(f"daily budget of ${self.limit:.2f} reached (spent ${self.spent:.2f})")

    def charge(self, usd: float) -> None:
        self.spent += max(0.0, usd)

    def cap_for_one_run(self) -> float | None:
        """What a single agent run may spend: whatever is left, so the budget holds even if the agent runs long."""
        return self.remaining if self.limit > 0 else None
