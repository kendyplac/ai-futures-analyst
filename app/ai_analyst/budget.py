"""Cost limits of the AI analyst (Stage 10). Every request is admitted only if it fits ALL of:

* the run's request budget (``AFA_AI_MAX_REQUESTS_PER_RUN``);
* the input size cap (``AFA_AI_MAX_INPUT_CHARS``): a larger input is refused, never truncated;
* the rolling 24-hour token budget (``AFA_AI_DAILY_TOKEN_BUDGET``): tokens already used (summed from the stored runs)
  plus this request's WORST case - its input estimated at one token per 2 characters (an over-estimate for text
  and JSON) plus its full ``max_tokens`` output;
* the rolling 24-hour cost budget (``AFA_AI_DAILY_COST_BUDGET_USD``): estimated cost already used plus this
  request's worst-case cost (all input written to the cache, full output, ``app.ai_analyst.pricing``).
The worst case makes the limits hard: a request that is admitted cannot push the usage past a budget, whatever the
model answers. The SDK's automatic retries are of requests that failed and were not billed.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.ai_analyst.pricing import usd, worst_case_micro_usd
from app.ai_analyst.repository import AiRepository

WINDOW = timedelta(hours=24)
CHARS_PER_TOKEN_ESTIMATE = 2


def estimate_input_tokens(chars: int) -> int:
    return math.ceil(chars / CHARS_PER_TOKEN_ESTIMATE)


@dataclass
class Budget:
    settings: Any
    repo: AiRepository
    now: datetime
    requests_made: int = 0

    def status(self) -> dict[str, Any]:
        used = self.repo.usage_since(self.now - WINDOW)
        cost_budget = round(self.settings.ai_daily_cost_budget_usd * 1_000_000)
        return {"window_hours": 24, "window_start": self.now - WINDOW, "requests_24h": used["requests"],
                "tokens_24h": used["tokens"], "token_budget": self.settings.ai_daily_token_budget,
                "tokens_left": max(0, self.settings.ai_daily_token_budget - used["tokens"]),
                "estimated_cost_usd_24h": usd(used["cost_micro_usd"]),
                "cost_budget_usd": usd(cost_budget),
                "cost_left_usd": usd(max(0, cost_budget - used["cost_micro_usd"])),
                "requests_this_run": self.requests_made,
                "request_budget_per_run": self.settings.ai_max_requests_per_run}

    def admit(self, *, input_chars: int, max_tokens: int) -> tuple[bool, str | None]:
        """(admitted, reason when not). A refused request is not sent and costs nothing."""
        s = self.settings
        if self.requests_made >= s.ai_max_requests_per_run:
            return False, f"request budget per run reached ({s.ai_max_requests_per_run})"
        if input_chars > s.ai_max_input_chars:
            return False, f"input of {input_chars} characters exceeds ai_max_input_chars ({s.ai_max_input_chars})"
        used = self.repo.usage_since(self.now - WINDOW)
        worst_tokens = estimate_input_tokens(input_chars) + max_tokens
        if used["tokens"] + worst_tokens > s.ai_daily_token_budget:
            return False, (f"daily token budget: {used['tokens']} used + up to {worst_tokens} for this request > "
                           f"{s.ai_daily_token_budget}")
        cost_budget = round(s.ai_daily_cost_budget_usd * 1_000_000)
        worst_cost = worst_case_micro_usd(estimate_input_tokens(input_chars), max_tokens, s.ai_model, s)
        if used["cost_micro_usd"] + worst_cost > cost_budget:
            return False, (f"daily cost budget: {usd(used['cost_micro_usd'])} USD used + up to {usd(worst_cost)} USD "
                           f"for this request > {usd(cost_budget)} USD")
        return True, None

    def spent(self) -> None:
        self.requests_made += 1
