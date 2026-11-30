"""Event taxonomy (Stage 9): deterministic, explainable rules that give every event a category, an importance,
a BTC relevance and whether it is market-wide. No model, no learning, no price data.

Rules are tried in order; the first match wins, and the evidence names the rule and its stated basis. The
importance and relevance values are fixed editorial judgements of how much attention an event type usually
draws across markets - they are NOT measured from price reactions and say nothing about the direction of any
move. BTC relevance is a category weight (``CATEGORY_RELEVANCE``) expressed in percent.

Rules for releases no verified source supplies yet (CPI, PCE, employment, GDP, ISM, fiscal) are defined so that
a future source classifies consistently; with the current sources they never match.
"""

import re
from dataclasses import dataclass
from typing import Any

RULES_VERSION = "macro-rules-1"
CATEGORIES = ("inflation", "employment", "monetary_policy", "growth", "manufacturing", "consumer_activity",
              "government_fiscal", "other")
IMPORTANCE = ("low", "medium", "high", "critical")
CATEGORY_RELEVANCE = {"monetary_policy": 1.0, "inflation": 0.9, "employment": 0.8, "growth": 0.6,
                      "manufacturing": 0.5, "consumer_activity": 0.5, "government_fiscal": 0.5, "other": 0.2}


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    category: str
    importance: str
    market_wide: bool
    basis: str
    name: re.Pattern[str] | None = None  # matched against the canonical name
    speaker_role: str | None = None  # matched against the event's speaker role
    release_code: str | None = None

    def matches(self, name: str, meta: dict[str, Any]) -> bool:
        if self.release_code is not None:
            return meta.get("release_code") == self.release_code
        if self.speaker_role is not None:
            return meta.get("speaker_role") == self.speaker_role
        return bool(self.name and self.name.search(name))


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


RULES: tuple[Rule, ...] = (
    Rule("fomc_meeting", "monetary_policy", "critical", True,
         "FOMC meeting: the policy statement and target range decision are released at the listed time",
         name=_rx(r"^FOMC Meeting$")),
    Rule("fomc_press_conference", "monetary_policy", "high", True,
         "FOMC Chair press conference after the policy decision", name=_rx(r"^FOMC Press Conference$")),
    Rule("fomc_minutes", "monetary_policy", "high", True,
         "minutes of the previous FOMC meeting", name=_rx(r"^FOMC Minutes$")),
    Rule("chair_remarks", "monetary_policy", "high", True,
         "public remarks or testimony by the Federal Reserve Chair", speaker_role="chair"),
    Rule("vice_chair_remarks", "monetary_policy", "medium", False,
         "public remarks or testimony by the Vice Chair (an FOMC voter)", speaker_role="vice_chair"),
    Rule("vice_chair_supervision_remarks", "monetary_policy", "medium", False,
         "public remarks or testimony by the Vice Chair for Supervision (an FOMC voter)",
         speaker_role="vice_chair_supervision"),
    Rule("governor_remarks", "monetary_policy", "medium", False,
         "public remarks or testimony by a Board governor (an FOMC voter)", speaker_role="governor"),
    Rule("beige_book", "monetary_policy", "medium", False,
         "Beige Book: regional economic conditions prepared for the FOMC", name=_rx(r"^Beige Book$")),
    Rule("monetary_policy_report", "monetary_policy", "medium", False,
         "semiannual Monetary Policy Report to the Congress", name=_rx(r"^Monetary Policy Report\b")),
    Rule("release_h41", "monetary_policy", "low", False,
         "H.4.1 weekly Federal Reserve balance sheet", release_code="H.4.1"),
    Rule("release_h15", "monetary_policy", "low", False, "H.15 daily selected interest rates", release_code="H.15"),
    Rule("release_h3", "monetary_policy", "low", False, "H.3 reserves and monetary base", release_code="H.3"),
    Rule("release_h6", "monetary_policy", "low", False, "H.6 money stock measures", release_code="H.6"),
    Rule("release_g17", "manufacturing", "medium", False,
         "G.17 industrial production and capacity utilization (monthly)", release_code="G.17"),
    Rule("release_g19", "consumer_activity", "low", False, "G.19 consumer credit (monthly)", release_code="G.19"),
    Rule("sloos", "other", "medium", False, "Senior Loan Officer survey on bank lending (quarterly)",
         name=_rx(r"\(SLOOS\)")),
    # --- releases without a verified source today (see docs/MACRO.md); kept for future sources
    Rule("cpi", "inflation", "critical", True, "consumer price index", name=_rx(r"\bconsumer price index\b|^CPI\b")),
    Rule("employment_situation", "employment", "critical", True, "monthly employment report (payrolls, unemployment)",
         name=_rx(r"\bemployment situation\b|\bnon-?farm payrolls?\b")),
    Rule("pce", "inflation", "high", True, "personal income and outlays (PCE price index)",
         name=_rx(r"\bpersonal income and outlays\b|\bPCE\b")),
    Rule("ppi", "inflation", "high", False, "producer price index", name=_rx(r"\bproducer price index\b|^PPI\b")),
    Rule("gdp", "growth", "high", True, "gross domestic product", name=_rx(r"\bgross domestic product\b|^GDP\b")),
    Rule("jobless_claims", "employment", "medium", False, "weekly unemployment insurance claims",
         name=_rx(r"\b(?:jobless|unemployment insurance)(?: weekly)? claims\b")),
    Rule("ism_manufacturing", "manufacturing", "medium", False, "ISM manufacturing survey",
         name=_rx(r"\bISM\b.*\bmanufacturing\b")),
    Rule("retail_sales", "consumer_activity", "medium", False, "retail sales", name=_rx(r"\bretail sales\b")),
    Rule("treasury_statement", "government_fiscal", "low", False, "federal budget / Treasury statement",
         name=_rx(r"\btreasury statement\b|\bfederal budget\b")),
    # --- everything else the Board lists
    Rule("holiday", "other", "low", False,
         "federal holiday: the Federal Reserve is closed (US markets may close or trade thinly)",
         name=_rx(r"^Holiday - ")),
)
DEFAULT = Rule("default", "other", "low", False, "no specific rule: a scheduled Federal Reserve calendar item")


@dataclass(frozen=True, slots=True)
class Classification:
    rules_version: str
    canonical_name: str
    category: str
    importance: str
    btc_relevance: int  # 0..100
    market_wide: bool
    evidence: dict[str, Any]


def classify(name: str, meta: dict[str, Any]) -> Classification:
    rule = next((r for r in RULES if r.matches(name, meta)), DEFAULT)
    weight = CATEGORY_RELEVANCE[rule.category]
    evidence = {"rule": rule.id, "basis": rule.basis, "market_wide": rule.market_wide,
                "btc_relevance_basis": f"category weight {weight:.2f} for {rule.category}",
                "speaker_role": meta.get("speaker_role"), "release_code": meta.get("release_code")}
    return Classification(RULES_VERSION, name, rule.category, rule.importance, round(weight * 100),
                          rule.market_wide, evidence)
