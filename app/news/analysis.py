"""Deterministic, rule-based news analysis (Stage 8). Pure: no I/O, no LLM, no learned model.

Every output names its basis: a FACT taken from the source (the OKX announcement type, the feed's own scope,
the publisher's category tag), a deterministic RULE (a keyword rule or a symbol match), or an INFERENCE (impact,
direction) whose rule is stated. Nothing here predicts prices; a direction is the conventional association of
an event type with the named asset, never a forecast, and ``unknown`` is the default.

Category (first that applies): OKX announcement type (strength 95) -> the feed's own scope (90) -> the
publisher's category tag (85) -> keyword rules in the title (2+ terms 90, 1 term 70) or only in the summary
(55) -> ``other`` (30). Keyword rules are tried in ``PRECEDENCE`` order.

Scores (0-100, integers, reproducible):
* credibility = the source's static credibility (sources.py, with its reason);
* base_impact = round(BASE_IMPACT[category] x credibility / 100) - corroboration by other publishers is added
  when read (``scoring.impact``), from the items known at that as_of;
* confidence (item) = round(rule_strength x credibility / 100); per symbol additionally x match strength / 100;
* relevance (item) = the strongest symbol relevance; without symbols the market-wide relevance (macro 40, OKX
  operations 50, crypto regulation 60) or 15 for other regulatory items and 5 otherwise.
Direction per symbol (only symbols named in the TITLE): listing phrase in a listing -> bullish; delisting phrase
in a delisting or a security incident -> bearish; an ETF approval -> bullish, a rejection -> bearish; both, or a
listing and a delisting phrase together -> mixed; an operational notice -> neutral; everything else (macro,
regulation, commentary, ...) -> unknown. Adjectives ("surges", "crashes", "strong") never set a direction.
Direction confidence = min(70, symbol confidence).
"""

import re
from dataclasses import dataclass, field
from typing import Any

from app.news.entities import SymbolMatch, extract
from app.news.sources import Source

RULES_VERSION = "news-rules-1"
CATEGORIES = ("listing", "delisting", "exchange_operations", "security_incident", "regulation_enforcement",
              "regulation_policy", "etf_institutional", "macro_policy", "stablecoin", "protocol_network",
              "market_commentary", "other")
DIRECTIONS = ("bullish", "bearish", "neutral", "mixed", "unknown")
BASE_IMPACT = {"security_incident": 85, "delisting": 80, "regulation_enforcement": 75, "macro_policy": 70,
               "etf_institutional": 70, "listing": 65, "regulation_policy": 55, "stablecoin": 55,
               "exchange_operations": 50, "protocol_network": 45, "market_commentary": 15, "other": 20}
DISCLAIMER = "Event association only - not a price prediction or a trading signal."

OKX_ANN_TYPES = {"announcements-new-listings": "listing", "announcements-delistings": "delisting",
                 "announcements-api": "exchange_operations"}
OKX_ANN_PREFIXES = (("trading-updates", "exchange_operations"), ("announcements-deposit", "exchange_operations"),
                    ("announcements-withdrawal", "exchange_operations"))
PUBLISHER_TAGS = {"monetary policy": "macro_policy", "enforcement actions": "regulation_enforcement",
                  "banking and consumer regulatory policy": "regulation_policy",
                  "orders on banking applications": "regulation_policy", "other announcements": "other"}


def _rx(*terms: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(terms) + r")\b", re.IGNORECASE)


KEYWORD_RULES: dict[str, tuple[re.Pattern[str], ...]] = {
    "security_incident": (_rx(r"hack(?:ed|s|er|ers)?", r"exploit(?:ed|s)?", r"security breach", r"drained",
                              r"stolen", r"theft"),),
    "delisting": (_rx(r"delist(?:s|ed|ing)?"), _rx(r"cease trading", r"remove trading pairs?")),
    "listing": (_rx(r"to list", r"will list", r"lists", r"listing of", r"will launch", r"to launch", r"launches"),),
    "regulation_enforcement": (_rx(r"charges?", r"charged", r"sues", r"sued", r"lawsuit", r"settles?", r"settlement",
                                   r"penalt(?:y|ies)", r"fined?", r"fraud", r"sanctions?", r"sanctioned",
                                   r"court order", r"consent order", r"enforcement action", r"indict(?:ed|ment)?",
                                   r"whistleblower"),),
    "etf_institutional": (_rx(r"etfs?", r"exchange[- ]traded (?:fund|product)s?"),),
    "stablecoin": (_rx(r"stablecoins?", r"depeg(?:ged|s)?", r"tether"),),
    "macro_policy": (_rx(r"fomc", r"federal open market committee", r"interest rates?", r"federal funds",
                         r"monetary policy", r"discount rate", r"inflation", r"balance sheet"),),
    "regulation_policy": (_rx(r"proposed rules?", r"final rules?", r"rulemaking", r"guidance", r"advisory",
                              r"staff letter", r"no-action", r"framework", r"roundtable", r"request for comment",
                              r"comment period", r"regulation", r"regulatory"),),
    "protocol_network": (_rx(r"hard fork", r"mainnet", r"network upgrade", r"network outage", r"chain halt(?:ed)?",
                             r"testnet"),),
    "exchange_operations": (_rx(r"maintenance", r"system upgrade", r"deposits?", r"withdrawals?", r"suspend(?:s|ed)?",
                                r"resum(?:e|es|ed|ption)", r"api", r"websocket", r"fee update", r"order books?"),),
    "market_commentary": (_rx(r"price analysis", r"price prediction", r"technical analysis", r"market wrap"),),
}
PRECEDENCE = ("security_incident", "delisting", "listing", "regulation_enforcement", "etf_institutional",
              "stablecoin", "macro_policy", "regulation_policy", "protocol_network", "exchange_operations",
              "market_commentary")
_CRYPTO = _rx(r"crypto\w*", r"digital assets?", r"bitcoin", r"ether(?:eum)?", r"blockchains?", r"stablecoins?",
              r"virtual currenc(?:y|ies)", r"tokeni[sz]\w*", r"defi", r"web3")
_LISTING_PHRASE = _rx(r"to list", r"will list", r"lists", r"listing of", r"will launch", r"to launch", r"launches")
_DELISTING_PHRASE = _rx(r"delist(?:s|ed|ing)?", r"cease trading", r"remove trading pairs?")
_SECURITY_PHRASE = KEYWORD_RULES["security_incident"][0]
_APPROVE = _rx(r"approv(?:e|es|ed|al)")
_REJECT = _rx(r"reject(?:s|ed|ion)?", r"den(?:y|ies|ied)", r"disapprov(?:e|es|ed|al)")
REGULATORS = frozenset({"federal_reserve", "cftc", "sec"})

EXPLANATIONS = {
    "listing": "Exchange listing announcement. A new listing can change where and how much an asset trades.",
    "delisting": "Exchange delisting announcement. A delisting removes trading venues and can reduce liquidity "
                 "for the named assets.",
    "exchange_operations": "Exchange operational notice (maintenance, API, fee or trading-rule change). It can "
                           "affect order handling, deposits / withdrawals or API clients on that exchange.",
    "security_incident": "Security incident report. Hacks and exploits can affect the named assets and venues.",
    "regulation_enforcement": "Regulatory enforcement or legal action. It concerns the parties named in the release; "
                              "a wider market effect is not implied.",
    "regulation_policy": "Regulatory policy release (rules, guidance, advisories). It can change what market "
                         "participants may do; the effect depends on the details.",
    "etf_institutional": "Exchange-traded product or institutional access news for the named assets.",
    "macro_policy": "Monetary-policy release of the Federal Reserve. Rate and liquidity decisions can move risk "
                    "assets broadly; the direction depends on expectations and is not inferred.",
    "stablecoin": "Stablecoin news. Stablecoins carry much of crypto trading liquidity.",
    "protocol_network": "Protocol or network event (upgrade, fork, outage) for the named chain.",
    "market_commentary": "Market commentary. Opinions are not analysed for direction.",
    "other": "No specific market-relevant event type was recognised.",
}


@dataclass(frozen=True, slots=True)
class SymbolResult:
    currency: str
    match_type: str
    location: str
    matched_text: str
    relevance: int
    confidence: int
    direction: str
    direction_basis: str | None
    direction_confidence: int | None

    def as_dict(self) -> dict[str, Any]:
        return {"currency": self.currency, "match_type": self.match_type, "location": self.location,
                "matched_text": self.matched_text, "relevance": self.relevance, "confidence": self.confidence,
                "direction": self.direction, "direction_basis": self.direction_basis,
                "direction_confidence": self.direction_confidence}


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    rules_version: str
    category: str
    category_basis: str
    rule_strength: int
    credibility: int
    base_impact: int
    confidence: int
    relevance: int
    market_wide: bool
    market_relevance: int
    evidence: list[dict[str, Any]]
    explanation: str
    symbols: list[SymbolResult] = field(default_factory=list)


def _keyword_hits(text: str) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {}
    for category in PRECEDENCE:
        found = sorted({m.group(0).lower() for rx in KEYWORD_RULES[category] for m in rx.finditer(text)})
        if found:
            hits[category] = found
    return hits


def _okx_category(ann_type: str | None) -> str | None:
    if not ann_type:
        return None
    if ann_type in OKX_ANN_TYPES:
        return OKX_ANN_TYPES[ann_type]
    return next((cat for prefix, cat in OKX_ANN_PREFIXES if ann_type.startswith(prefix)), None)


def categorize(source: Source, title: str, summary: str, tags: dict[str, Any]) -> tuple[str, str, int, list[dict]]:
    """(category, basis, rule_strength, evidence)."""
    title_hits, summary_hits = _keyword_hits(title), _keyword_hits(summary)
    evidence: list[dict[str, Any]] = []
    for category, terms in title_hits.items():
        evidence.append({"basis": "keyword_rule", "category": category, "location": "title", "terms": terms})
    for category, terms in summary_hits.items():
        evidence.append({"basis": "keyword_rule", "category": category, "location": "summary", "terms": terms})
    ann = tags.get("ann_type") if source.kind == "okx_announcements" else None
    okx = _okx_category(ann)
    if okx is not None:
        evidence.insert(0, {"basis": "okx_announcement_type", "category": okx, "value": ann})
        return okx, "okx_announcement_type", 95, evidence
    if source.default_category is not None:
        evidence.insert(0, {"basis": "source_feed", "category": source.default_category, "value": source.name})
        return source.default_category, "source_feed", 90, evidence
    for tag in tags.get("categories") or ():
        mapped = PUBLISHER_TAGS.get(str(tag).strip().lower())
        if mapped is not None:
            evidence.insert(0, {"basis": "source_category", "category": mapped, "value": tag})
            return mapped, "source_category", 85, evidence
    for category in PRECEDENCE:
        if category in title_hits:
            return category, "keyword_rule", 90 if len(title_hits[category]) >= 2 else 70, evidence
    for category in PRECEDENCE:
        if category in summary_hits:
            return category, "keyword_rule", 55, evidence
    return "other", "default", 30, evidence


def _direction(category: str, match: SymbolMatch, title: str, source: Source) -> tuple[str, str | None]:
    """(direction, basis) for one symbol; unknown unless an explicit event rule applies."""
    if category == "exchange_operations":
        return "neutral", f"operational notice from {source.name}: no conventional price association"
    if match.location != "title":
        return "unknown", None
    named = f"naming {match.currency} in the title ({source.name})"
    if category in ("listing", "delisting"):
        listing, delisting = bool(_LISTING_PHRASE.search(title)), bool(_DELISTING_PHRASE.search(title))
        if listing and delisting:
            return "mixed", f"rule listing+delisting: the title has both a listing and a delisting phrase, {named}"
        if category == "listing" and listing:
            return "bullish", f"rule listing: listing announcement {named}; {DISCLAIMER}"
        if category == "delisting" and delisting:
            return "bearish", f"rule delisting: delisting announcement {named}; {DISCLAIMER}"
        return "unknown", None
    if category == "security_incident" and _SECURITY_PHRASE.search(title):
        return "bearish", f"rule security_incident: security incident report {named}; {DISCLAIMER}"
    if category == "etf_institutional":
        approve, reject = bool(_APPROVE.search(title)), bool(_REJECT.search(title))
        if approve and reject:
            return "mixed", f"rule etf: the title has both an approval and a rejection phrase, {named}"
        if approve:
            return "bullish", f"rule etf_approval: exchange-traded product approval {named}; {DISCLAIMER}"
        if reject:
            return "bearish", f"rule etf_rejection: exchange-traded product rejection {named}; {DISCLAIMER}"
    return "unknown", None


def analyze(source: Source, *, title: str, summary: str, tags: dict[str, Any]) -> AnalysisResult:
    category, basis, strength, evidence = categorize(source, title, summary, tags)
    credibility = source.credibility
    listing_like = source.kind == "okx_announcements" and category in ("listing", "delisting")
    matches = extract(title, summary, exchange_listing=listing_like)
    symbols = []
    for m in matches:
        confidence = round(m.strength * strength * credibility / 10_000)
        direction, direction_basis = _direction(category, m, title, source)
        symbols.append(SymbolResult(m.currency, m.match_type, m.location, m.matched_text, m.relevance, confidence,
                                    direction, direction_basis,
                                    None if direction == "unknown" else min(70, confidence)))
    crypto = bool(_CRYPTO.search(title) or _CRYPTO.search(summary)) or bool(symbols)
    market_relevance = 0
    if not symbols:
        if category == "macro_policy":
            market_relevance = 40
        elif category == "exchange_operations" and source.publisher == "okx":
            market_relevance = 50
        elif category in ("regulation_enforcement", "regulation_policy", "stablecoin", "etf_institutional") and crypto:
            market_relevance = 60
    market_wide = market_relevance > 0
    if symbols:
        relevance = max(s.relevance for s in symbols)
    elif market_wide:
        relevance = market_relevance
    else:
        relevance = 15 if source.publisher in REGULATORS else 5
    if crypto:
        evidence.append({"basis": "keyword_rule", "category": "crypto_related", "location": "title/summary",
                         "terms": sorted({m.group(0).lower() for m in _CRYPTO.finditer(f"{title} {summary}")})})
    explanation = f"{EXPLANATIONS[category]} Basis: {basis.replace('_', ' ')}. {DISCLAIMER}"
    return AnalysisResult(RULES_VERSION, category, basis, strength, credibility,
                          round(BASE_IMPACT[category] * credibility / 100), round(strength * credibility / 100),
                          relevance, market_wide, market_relevance, evidence, explanation, symbols)
