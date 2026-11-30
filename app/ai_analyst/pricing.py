"""Cost estimation for the AI analyst (Stage 10). Pure: no I/O.

Published first-party Claude API list prices in USD per million tokens (input, output), as of 2026-11. The cost of a
request is ESTIMATED from the token counts the provider reports: uncached input x input price, cache writes x 1.25,
cache reads x 0.1, output x output price. It is an estimate for budgeting (prices change, discounts and taxes are not
known here), stored in integer micro-USD so sums are exact. A model missing from the table is priced from
``AFA_AI_PRICE_INPUT_USD_PER_MTOK`` / ``AFA_AI_PRICE_OUTPUT_USD_PER_MTOK``; a served model that is neither (e.g. a
refusal fallback) is priced at the most expensive listed rate, so the budget errs on the safe side.
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any

PRICES_USD_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    "claude-fable-5-2": (Decimal(8), Decimal(40)),
    "claude-fable-5-1": (Decimal(10), Decimal(50)),
    "claude-fable-5": (Decimal(10), Decimal(50)),
    "claude-opus-5-5": (Decimal(4), Decimal(20)),
    "claude-opus-5": (Decimal(5), Decimal(25)),
    "claude-opus-4-8": (Decimal(5), Decimal(25)),
    "claude-opus-4-7": (Decimal(5), Decimal(25)),
    "claude-opus-4-6": (Decimal(5), Decimal(25)),
    "claude-sonnet-5-5": (Decimal(2), Decimal(10)),
    "claude-sonnet-5": (Decimal(2), Decimal(10)),
    "claude-sonnet-4-6": (Decimal(3), Decimal(15)),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    "claude-haiku-4-5": (Decimal(1), Decimal(5)),
}
CACHE_WRITE_FACTOR = Decimal("1.25")
CACHE_READ_FACTOR = Decimal("0.1")
_MAX_PRICE = max(PRICES_USD_PER_MTOK.values(), key=lambda p: (p[1], p[0]))
_MICRO_PER_DOLLAR = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None

    @property
    def total_tokens(self) -> int:
        return sum(v or 0 for v in (self.input_tokens, self.output_tokens, self.cache_creation_input_tokens,
                                    self.cache_read_input_tokens))

    def as_dict(self) -> dict[str, int | None]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_creation_input_tokens": self.cache_creation_input_tokens,
                "cache_read_input_tokens": self.cache_read_input_tokens}


def price_for(model: str | None, settings: Any = None) -> tuple[tuple[Decimal, Decimal], str]:
    """(input, output) USD per million tokens for ``model`` and where the price comes from."""
    if model in PRICES_USD_PER_MTOK:
        return PRICES_USD_PER_MTOK[model], f"list price for {model}"
    configured = getattr(settings, "ai_model", None)
    if settings is not None and model == configured and settings.ai_price_input_usd_per_mtok is not None:
        return ((Decimal(str(settings.ai_price_input_usd_per_mtok)), Decimal(str(settings.ai_price_output_usd_per_mtok))),
                f"configured price for {model}")
    return _MAX_PRICE, f"unknown model {model!r}: priced at the highest listed rate"


def estimate_micro_usd(usage: Usage, model: str | None, settings: Any = None) -> tuple[int | None, str]:
    """Estimated cost in micro-USD (rounded up) and its basis; ``None`` when the provider reported no usage."""
    if usage.input_tokens is None and usage.output_tokens is None:
        return None, "no usage reported"
    (inp, out), basis = price_for(model, settings)
    dollars = (Decimal(usage.input_tokens or 0) * inp
               + Decimal(usage.cache_creation_input_tokens or 0) * inp * CACHE_WRITE_FACTOR
               + Decimal(usage.cache_read_input_tokens or 0) * inp * CACHE_READ_FACTOR
               + Decimal(usage.output_tokens or 0) * out) / _MICRO_PER_DOLLAR
    return int((dollars * _MICRO_PER_DOLLAR).to_integral_value(rounding=ROUND_CEILING)), basis


def worst_case_micro_usd(input_tokens: int, max_output_tokens: int, model: str, settings: Any = None) -> int:
    """Upper bound of one request before it is sent: every input token written to the cache, full output."""
    (inp, out), _ = price_for(model, settings)
    dollars = (Decimal(input_tokens) * inp * CACHE_WRITE_FACTOR + Decimal(max_output_tokens) * out) / _MICRO_PER_DOLLAR
    return int((dollars * _MICRO_PER_DOLLAR).to_integral_value(rounding=ROUND_CEILING))


def usd(micro: int | None) -> str | None:
    """Micro-USD -> "0.012345" (exact)."""
    return None if micro is None else f"{Decimal(micro) / _MICRO_PER_DOLLAR:.6f}"
