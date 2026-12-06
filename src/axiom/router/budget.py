"""A token budget per job (threat model T-09, ADR 0018).

The worker opens a budget around each segment of a job with the tokens the job has already
used, and the router checks it before every model call and charges it after. A call that
would start with the budget spent is refused before it reaches a provider, so a job can go
over its cap by at most one call's tokens. Outside a budget (evaluations, tests) there is
no cap.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from axiom.router.types import TokenCapReached


@dataclass
class TokenBudget:
    cap: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.cap - self.used)

    def check(self) -> None:
        if self.used >= self.cap:
            raise TokenCapReached(f"the job has used {self.used} of {self.cap} tokens")

    def spend(self, tokens: int) -> None:
        self.used += tokens


_BUDGET: ContextVar[TokenBudget | None] = ContextVar("axiom_token_budget", default=None)


def current_budget() -> TokenBudget | None:
    return _BUDGET.get()


@contextmanager
def token_budget(cap: int, used: int) -> Iterator[TokenBudget]:
    budget = TokenBudget(cap=cap, used=used)
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)
