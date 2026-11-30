"""Event risk (Stage 9): windows, status and explainable risk scores at a point in time. Pure: no I/O.

Windows - "before,during,after" in minutes around an event's scheduled time T:
  pre    [T - before, T)
  during [T, T + during)
  post   [T + during, T + during + after)
Each importance has a default window (``AFA_MACRO_WINDOW_<IMPORTANCE>``); ``AFA_MACRO_WINDOW_OVERRIDES`` maps a
canonical event name to its own window (e.g. the FOMC meeting). An event without a published time (date only) is
anchored at local midnight and its "during" phase covers at least the whole local day (23 / 24 / 25 hours across
DST changes) - its time is never guessed.

Status at ``as_of`` (first match):
  cancelled - the source's title says so;
  unknown   - the source no longer lists the event (moved or dropped: the source does not say which);
  delayed   - the title says "postponed", or the event is still ahead and is now scheduled LATER than when first
              seen;
  upcoming  - the scheduled time is still ahead;
  unknown   - a date-only event on its own day (the time is not published);
  released  - the scheduled time has passed. Publication itself is not verified - except where values from a
              source are attached (``values_source``), which the basis says.

Scores (0..100, integers; every component is returned):
  market_risk            = round(importance_base x phase_weight x status_factor)
  crypto_volatility_risk = round(market_risk x btc_relevance / 100)
  importance_base: critical 100, high 75, medium 50, low 20; phase_weight: pre 0.6, during 1.0, post 0.4,
  outside 0; status_factor: 0 when cancelled or no longer listed, else 1.
These measure how much scheduled attention an event carries around ``as_of`` - an editorial weighting, not a
measured volatility and NOT a forecast of price direction. Direction is always "unknown": no validated rule maps
a calendar event to a direction. The aggregate takes the MAXIMUM over events (overlapping events are not summed);
``market_wide_risk`` only counts events the taxonomy marks market-wide.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MAX_WINDOW_MINUTES = 10_080  # one week
CONTRACT_VERSION = 1
RISK_RULES_VERSION = "macro-risk-1"
IMPORTANCE_BASE = {"critical": 100, "high": 75, "medium": 50, "low": 20}
IMPORTANCE_ORDER = ("low", "medium", "high", "critical")
PHASE_WEIGHT = {"pre": 0.6, "during": 1.0, "post": 0.4, "outside": 0.0}
LEVELS = ((75, "critical"), (50, "high"), (25, "elevated"), (1, "low"), (0, "none"))
STATUSES = ("upcoming", "released", "delayed", "cancelled", "unknown")
DIRECTION = {"direction": "unknown",
             "basis": "no validated rule maps a scheduled macro event to a price direction; none is inferred"}
DATE_ONLY_MIN_DURING = 25 * 60  # the longest local day (autumn DST change), for query bounds


@dataclass(frozen=True, slots=True)
class Window:
    before: int
    during: int
    after: int

    def as_dict(self) -> dict[str, int]:
        return {"before_minutes": self.before, "during_minutes": self.during, "after_minutes": self.after}


def parse_window(text: str) -> Window:
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"window {text!r} must be 'before,during,after' in whole minutes")
    before, during, after = (int(p) for p in parts)
    if max(before, during, after) > MAX_WINDOW_MINUTES or during < 1:
        raise ValueError(f"window {text!r}: each part 0..{MAX_WINDOW_MINUTES}, during >= 1")
    return Window(before, during, after)


@dataclass(frozen=True, slots=True)
class WindowConfig:
    defaults: dict[str, Window]  # by importance
    overrides: dict[str, Window]  # by canonical name

    @classmethod
    def from_settings(cls, settings: Any) -> "WindowConfig":
        return cls({imp: parse_window(getattr(settings, f"macro_window_{imp}")) for imp in IMPORTANCE_ORDER},
                   {name: parse_window(text) for name, text in settings.macro_window_overrides.items()})

    def resolve(self, name: str, importance: str) -> tuple[Window, str]:
        if name in self.overrides:
            return self.overrides[name], f"event override for {name!r}"
        return self.defaults[importance], f"default window for {importance} importance"

    def max_before(self) -> int:
        return max(w.before for w in (*self.defaults.values(), *self.overrides.values()))

    def max_tail(self) -> int:
        """The longest during + after of any event (date-only events: at least a whole local day)."""
        return max(max(w.during, DATE_ONLY_MIN_DURING) + w.after
                   for w in (*self.defaults.values(), *self.overrides.values()))


@dataclass(frozen=True, slots=True)
class EventFacts:
    """What risk needs to know about one event, as known at ``as_of``."""

    name: str
    importance: str
    btc_relevance: int  # 0..100
    market_wide: bool
    scheduled_at: datetime  # UTC (local midnight for a date-only event)
    time_known: bool
    timezone: str
    listed: bool
    source_status: str | None  # "cancelled" / "postponed" from the source, else None
    first_scheduled_at: datetime  # the scheduled time in the earliest revision known at as_of
    values_source: str | None  # a source that attached values (e.g. the FOMC decision), else None


@dataclass(frozen=True, slots=True)
class Bounds:
    pre_start: datetime
    start: datetime  # T
    during_end: datetime
    post_end: datetime

    def as_dict(self) -> dict[str, datetime]:
        return {"pre_start": self.pre_start, "start": self.start, "during_end": self.during_end,
                "post_end": self.post_end}


def local_day_minutes(local_midnight_utc: datetime, timezone: str) -> int:
    """Length of the local day that starts at this instant (1380 / 1440 / 1500 minutes)."""
    tz = ZoneInfo(timezone)
    local = local_midnight_utc.astimezone(tz)
    nxt = datetime.combine(local.date() + timedelta(days=1), local.time(), tzinfo=tz)
    # aware datetimes sharing a tzinfo subtract as wall clocks: compare in UTC
    return int((nxt.astimezone(UTC) - local_midnight_utc.astimezone(UTC)).total_seconds() // 60)


def bounds(facts: EventFacts, window: Window) -> Bounds:
    during = window.during
    if not facts.time_known:
        during = max(during, local_day_minutes(facts.scheduled_at, facts.timezone))
    start = facts.scheduled_at
    during_end = start + timedelta(minutes=during)
    return Bounds(start - timedelta(minutes=window.before), start, during_end,
                  during_end + timedelta(minutes=window.after))


def phase(as_of: datetime, b: Bounds) -> str:
    if b.pre_start <= as_of < b.start:
        return "pre"
    if b.start <= as_of < b.during_end:
        return "during"
    if b.during_end <= as_of < b.post_end:
        return "post"
    return "outside"


def status_at(facts: EventFacts, as_of: datetime, b: Bounds) -> tuple[str, str]:
    if facts.source_status == "cancelled":
        return "cancelled", "the source lists the event as cancelled"
    if not facts.listed:
        return "unknown", "the source no longer lists this event (moved or dropped: the source does not say which)"
    if facts.source_status == "postponed":
        return "delayed", "the source lists the event as postponed"
    if as_of < b.start:
        if facts.scheduled_at > facts.first_scheduled_at:
            return "delayed", (f"rescheduled later: first seen for {facts.first_scheduled_at.isoformat()}, now "
                               f"{facts.scheduled_at.isoformat()}")
        return "upcoming", "the scheduled time is still ahead"
    if not facts.time_known and as_of < b.during_end:
        return "unknown", "date-only event on its own day: the source publishes no time"
    if facts.values_source:
        return "released", f"the scheduled time has passed; values attached from {facts.values_source}"
    return "released", "the scheduled time has passed (publication itself is not verified)"


def level(score: int) -> str:
    return next(name for floor, name in LEVELS if score >= floor)


def assess(facts: EventFacts, as_of: datetime, windows: WindowConfig) -> dict[str, Any]:
    """The risk of one event at ``as_of`` with every component and its basis."""
    window, window_basis = windows.resolve(facts.name, facts.importance)
    b = bounds(facts, window)
    ph = phase(as_of, b)
    status, status_basis = status_at(facts, as_of, b)
    status_factor = 0 if status == "cancelled" or not facts.listed else 1
    base = IMPORTANCE_BASE[facts.importance]
    market = round(base * PHASE_WEIGHT[ph] * status_factor)
    crypto = round(market * facts.btc_relevance / 100)
    return {
        "status": status, "status_basis": status_basis,
        "minutes_until": round((b.start - as_of).total_seconds() / 60, 1),
        "phase": ph,
        "window": {**window.as_dict(), "basis": window_basis, "date_only_covers_local_day": not facts.time_known,
                   **b.as_dict()},
        "market_risk": market, "market_risk_level": level(market),
        "crypto_volatility_risk": crypto, "crypto_volatility_risk_level": level(crypto),
        "market_wide": facts.market_wide,
        "components": {"importance": facts.importance, "importance_base": base, "phase": ph,
                       "phase_weight": PHASE_WEIGHT[ph], "status_factor": status_factor,
                       "btc_relevance": facts.btc_relevance,
                       "formula": "market_risk = round(importance_base x phase_weight x status_factor); "
                                  "crypto_volatility_risk = round(market_risk x btc_relevance / 100)"},
        "direction": dict(DIRECTION),
    }


def aggregate(assessed: list[tuple[dict[str, Any], dict[str, Any]]], *, top: int = 5) -> dict[str, Any]:
    """Market-level risk from (event summary, assessment) pairs: the maximum per measure, with contributors."""

    def measure(key: str, only_market_wide: bool) -> dict[str, Any]:
        rows = [(a[key], ev, a) for ev, a in assessed
                if a[key] > 0 and (a["market_wide"] or not only_market_wide)]
        rows.sort(key=lambda r: (-r[0], r[2]["window"]["start"], r[1]["id"]))
        score = rows[0][0] if rows else 0
        return {"score": score, "level": level(score),
                "basis": ("maximum over market-wide events in a risk window" if only_market_wide
                          else "maximum over all events in a risk window"),
                "contributors": [{**ev, key: s, "phase": a["phase"], "status": a["status"]}
                                 for s, ev, a in rows[:top]]}

    return {"market_wide_risk": measure("market_risk", True),
            "crypto_volatility_risk": measure("crypto_volatility_risk", False),
            "direction": dict(DIRECTION)}
