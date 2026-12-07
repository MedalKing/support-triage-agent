"""Tokens, cost and time per model call, so runs can be compared on what they cost.

Prices are USD per million tokens. Claude: Claude API list prices (checked 2026-11-26). Cache
writes use the 5-minute TTL (1.25x input); cache reads are what the model's price list says.
Haiku 5.5's prices apply to prompts up to 100K tokens, which every prompt here is.

OpenAI: OpenAI API standard-tier list prices (developers.openai.com/api/docs/pricing, checked
2026-12-07), short-context rates (prompts up to 272K tokens, which every prompt here is). OpenAI caches automatically
and charges nothing extra to write the cache, so a cache write costs the same as input. On
Azure OpenAI the response names the underlying model, so the same prices apply; Azure's own
prices for Global Standard deployments match these, Data Zone and Regional deployments cost more.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

PRICES = {  # input, output, cache write (5 min), cache read
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "gpt-6-luna": (0.10, 0.50, 0.10, 0.01),
    "gpt-6.1-terra": (1.00, 5.00, 1.00, 0.05),
    "gpt-6.2-sol": (2.00, 10.00, 2.00, 0.10),
    "gpt-6.2-astra": (8.00, 40.00, 8.00, 0.40),
    "gpt-5-mini": (0.25, 2.00, 0.25, 0.025),
    "gpt-5": (1.25, 10.00, 1.25, 0.125),
    "gpt-4.1-mini": (0.40, 1.60, 0.40, 0.10),
    "gpt-4.1": (2.00, 8.00, 2.00, 0.50),
}
SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}$")  # "gpt-5-mini-2025-08-07" is priced as "gpt-5-mini"


def price_of(model: str) -> tuple[float, float, float, float] | None:
    name = model.split(":")[-1]
    return PRICES.get(name) or PRICES.get(SNAPSHOT.sub("", name))


@dataclass
class CallUsage:
    model: str
    input_tokens: int  # uncached input only; cached input is in the two fields below
    output_tokens: int
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    seconds: float = 0.0

    def cost_usd(self) -> float | None:
        price = price_of(self.model)
        if price is None:  # a local model, or one without a price here
            return None
        p_in, p_out, p_write, p_read = price
        return (self.input_tokens * p_in + self.output_tokens * p_out
                + self.cache_write_tokens * p_write + self.cache_read_tokens * p_read) / 1e6

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def summarize(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over a run's model calls. Cost is None if any call has no known price."""
    usage = [CallUsage(**c) for c in calls]
    costs = [u.cost_usd() for u in usage]
    total_in = sum(u.input_tokens + u.cache_write_tokens + u.cache_read_tokens for u in usage)
    return {
        "calls": len(usage),
        "models": sorted({u.model for u in usage}),
        "input_tokens": total_in,
        "cached_input_tokens": sum(u.cache_read_tokens for u in usage),
        "output_tokens": sum(u.output_tokens for u in usage),
        "model_seconds": round(sum(u.seconds for u in usage), 2),
        "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),
    }
