"""Per-run caps on cost and model calls, checked by the harness before every model call."""
from __future__ import annotations

import sys


class BudgetExceeded(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Budget:
    """Spending so far against the run's caps. A reserve (20% of the cost cap and 3 calls by default) is kept
    for the closing calls (research_final, generate_options, write_proposal): research stops early when it
    reaches the reserve, so options and the proposal can still be written.
    Only the full cap stops the run."""

    def __init__(self, max_cost_usd: float, max_calls: int, *, spent_usd: float = 0.0, calls: int = 0,
                 reserve_fraction: float = 0.2, reserve_calls: int = 3):
        self.max_cost_usd, self.max_calls = max_cost_usd, max_calls
        self.spent_usd, self.calls = spent_usd, calls
        self.reserve_fraction, self.reserve_calls = reserve_fraction, reserve_calls

    def check(self) -> None:
        if self.spent_usd >= self.max_cost_usd:
            raise BudgetExceeded(f"cost cap (${self.max_cost_usd:.2f})")
        if self.calls >= self.max_calls:
            raise BudgetExceeded(f"model-call cap ({self.max_calls})")

    def record(self, cost_usd: float) -> None:
        self.spent_usd += cost_usd
        self.calls += 1

    def in_reserve(self) -> bool:
        return (self.spent_usd >= self.max_cost_usd * (1 - self.reserve_fraction)
                or self.calls >= self.max_calls - self.reserve_calls)


class BudgetedLLM:
    """Wraps any model client (real or fake): checks the budget before a call and records its cost after."""

    def __init__(self, inner, budget: Budget, pricing: dict, model: str, tracer=None):
        self.inner, self.budget, self.pricing, self.model, self.tracer = inner, budget, pricing, model, tracer
        if model not in pricing:
            msg = (f"warning: no price for model '{model}' in pricing.yaml; the cost cap cannot work, "
                   "the model-call cap still applies")
            print(msg, file=sys.stderr)
            if tracer:
                tracer.event("budget", "budget", warning=msg)

    def chat(self, messages: list[dict], *, step: str, **kwargs):
        self.budget.check()
        r = self.inner.chat(messages, step=step, **kwargs)
        price = self.pricing.get(kwargs.get("model") or self.model)
        cost = (r.tokens_in * price["in"] + r.tokens_out * price["out"]) / 1_000_000 if price else 0.0
        self.budget.record(cost)
        return r
