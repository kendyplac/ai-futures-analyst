"""Content guard of the AI analyst (Stage 10). Pure: no I/O.

Every text field the model returns is checked; one violation rejects the WHOLE output (nothing of it is stored as a
classification or commentary - removing a sentence could leave a misleading remainder). Rejected are:
* trade instructions: buy / sell / go long / go short / open, close or exit a position, entries, stops, targets,
  take-profit, leverage, position sizing, "buy signal", "strong sell" ...;
* price predictions: "<asset / price / market> will rise / fall ...", "is expected to rally", "likely to drop" ...;
* probability claims: "70% chance", "probability of", "likelihood of" - the analyst has no statistical basis for one.
Descriptive market language stays allowed: "long/short ratio", "long liquidations", "selling pressure", "buy-side
volume", "funding turned negative", "open interest rose 4%".
"""

import re
from collections.abc import Iterable
from typing import Any

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(rx, re.IGNORECASE)) for name, rx in (
    ("trade_instruction", (r"\b(?:you|traders|investors|one)\s+(?:should|could|may want to|might want to|must)\s+"
                           r"(?:buy|sell|short|long|go long|go short|enter|exit|close|open|add|reduce|hedge|accumulate)\b")),
    ("trade_instruction", (r"\b(?:we\s+)?(?:recommend|suggest|advise)(?:s|ed|ing)?\s+(?:to\s+)?(?:buying|selling|"
                           r"shorting|longing|buy|sell|short|long|entering|exiting|opening|closing|a\s+(?:long|short))\b")),
    ("trade_instruction", r"\b(?:go|going|went)\s+(?:long|short)\b"),
    ("trade_instruction", (r"\b(?:open|opening|enter|entering|close|closing|exit|exiting|add\s+to|take|taking)\s+"
                           r"(?:a\s+|an\s+|the\s+|new\s+)?(?:long|short)(?:\s+position)?s?\b")),
    ("trade_instruction", r"\b(?:open|enter|close|exit|size|add\s+to)\s+(?:a\s+|the\s+|your\s+)?(?:position|trade)s?\b"),
    ("trade_instruction", (r"\b(?:take[- ]profit|stop[- ]loss|stop\s+at|entry\s+(?:price|point|level|zone)|"
                           r"price\s+target|target\s+price|profit\s+target|position\s+siz(?:e|ing)|risk[- ]reward)\b")),
    ("trade_instruction", r"\b(?:\d+(?:\.\d+)?\s*x\s+leverage|use\s+leverage|leverage\s+of)\b"),
    ("trade_instruction", r"\b(?:buy|sell|long|short)\s+(?:signal|now|the\s+dip|the\s+rip|setup|opportunity|zone)\b"),
    ("trade_instruction", r"\b(?:strong|good|great)\s+(?:buy|sell)\b"),
    ("trade_instruction", r"\b(?:buy|sell)\s+(?:btc|eth|bitcoin|ether|it|this)\b"),
    ("price_prediction", (r"\b(?:will|would|is\s+going\s+to|are\s+going\s+to|is\s+expected\s+to|are\s+expected\s+to|"
                          r"is\s+likely\s+to|are\s+likely\s+to|should|could\s+soon)\s+(?:likely\s+)?(?:rise|fall|drop|"
                          r"rally|surge|soar|plunge|crash|dump|pump|climb|decline|rebound|recover|go\s+up|go\s+down|"
                          r"move\s+(?:higher|lower)|break\s+(?:out|down)|reach|hit|test)\b")),
    ("price_prediction", r"\b(?:bullish|bearish)\s+(?:outlook|target|breakout|reversal|continuation)\b"),
    ("probability_claim", r"\b\d{1,3}(?:\.\d+)?\s*%\s*(?:chance|probability|likelihood|odds)\b"),
    ("probability_claim", r"\b(?:probability|likelihood|odds)\s+(?:of|that|is|are)\b"),
))


def violations(text: str) -> list[dict[str, str]]:
    """The rule names and matched words of every violation in one text."""
    out = []
    for name, rx in _RULES:
        for m in rx.finditer(text or ""):
            out.append({"rule": name, "match": m.group(0)[:80]})
    return out


def _strings(value: Any, path: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list | tuple):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")


def check(output: dict[str, Any]) -> list[dict[str, str]]:
    """Violations in every text field of a model output (with the field path)."""
    return [{"field": path, **v} for path, text in _strings(output) for v in violations(text)]
