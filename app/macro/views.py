"""Read side of the macro calendar (Stage 9): point-in-time event lists, upcoming events, event risk, summaries
and source health. Shared by the API and the CLI (identical JSON). Reads the database only.

Everything is "as known at ``as_of``" (``MacroRepository.snapshot``): events first seen by then, their latest
revision seen by then and the newest analysis computed by then. Status, phase and risk are computed here from
``as_of`` (``app.macro.risk``). ``last_seen_at`` is not shown per event: it is the CURRENT latest sighting, which a
past ``as_of`` must not reveal; collection health is in ``/macro/sources``.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.macro.analysis import CATEGORIES, IMPORTANCE, RULES_VERSION
from app.macro.repository import EventSnapshot, MacroRepository
from app.macro.risk import (
    CONTRACT_VERSION,
    DIRECTION,
    IMPORTANCE_ORDER,
    RISK_RULES_VERSION,
    STATUSES,
    EventFacts,
    WindowConfig,
    aggregate,
    assess,
)
from app.macro.sources import SOURCES

COUNTRIES = ("US",)
DEFAULT_BACK = timedelta(days=7)
DEFAULT_AHEAD = timedelta(days=30)
MAX_SPAN = timedelta(days=366)
MAX_UPCOMING_HOURS = 2160  # 90 days
NEXT_EVENT_HORIZON = timedelta(days=30)
SHORT_HORIZON = timedelta(days=7)
HIGH_IMPACT = ("high", "critical")

MEANING = ("Scheduled macro events from verified official sources as known at as_of, with a rule-based taxonomy "
           "and explainable event-risk windows. Risk measures scheduled attention around as_of; it is not a "
           "forecast of price direction (always 'unknown') and not a trading signal.")
LIMITATIONS = [
    ("Only the Federal Reserve Board's own calendar and FOMC target range changes are collected. CPI, PPI, PCE, "
     "employment, GDP, jobless claims and ISM have no verified accessible source here (BLS answers 403 to automated "
     "clients; BEA / DOL / FRED are not reachable from this environment or need keys; ISM is proprietary)."),
    "No consensus forecasts exist from a free official source: 'forecast' is always null.",
    ("Values are attached only to FOMC meetings whose decision CHANGED the target range (the Fed lists changes "
     "only); a hold is never inferred, so 'actual' stays null for unchanged decisions."),
    ("Events exist only for periods in which the collector ran; as_of reflects when THIS bot first saw an event. "
     "The Fed's calendar.json holds no dated entries for 2023-2024 (undated legacy rows are skipped)."),
    ("Importance, BTC relevance and risk weights are fixed editorial rules (rules "
     f"{RULES_VERSION} / {RISK_RULES_VERSION}), not measured market reactions."),
]


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


@dataclass(frozen=True, slots=True)
class EventQuery:
    as_of: datetime
    start: datetime
    end: datetime
    categories: tuple[str, ...] = ()
    countries: tuple[str, ...] = ()
    importance: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    limit: int = 100
    offset: int = 0


# ------------------------------------------------------------------ parameter parsing (API + CLI)


def parse_list(text: str | None, allowed: Sequence[str], name: str) -> tuple[str, ...]:
    if text is None or not text.strip():
        return ()
    norm = str.upper if name == "country" else str.lower
    values = tuple(dict.fromkeys(norm(v.strip()) for v in text.split(",") if v.strip()))
    bad = [v for v in values if v not in allowed]
    if bad:
        raise ParamError("invalid_parameter", f"unknown {name} {bad[:5]}; allowed: {list(allowed)}")
    return values


def parse_importance(text: str | None) -> str:
    value = (text or "").strip().lower()
    if value not in IMPORTANCE_ORDER:
        raise ParamError("invalid_parameter", f"min_importance must be one of {list(IMPORTANCE_ORDER)}")
    return value


def event_window(as_of: datetime, start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    """[start, end) of scheduled times; default as_of - 7 days .. as_of + 30 days; at most 366 days."""
    for name, value in (("start", start), ("end", end)):
        if value is not None and value.tzinfo is None:
            raise ParamError("invalid_parameter", f"{name} needs a timezone, e.g. 2026-11-28T12:00:00Z")
    start = start or as_of - DEFAULT_BACK
    end = end or as_of + DEFAULT_AHEAD
    if start >= end:
        raise ParamError("invalid_parameter", "start must be before end")
    if end - start > MAX_SPAN:
        raise ParamError("invalid_parameter", "the window may span at most 366 days")
    return start, end


def check_page(limit: int, offset: int, max_limit: int = 500) -> None:
    if not 1 <= limit <= max_limit or not 0 <= offset <= 10_000:
        raise ParamError("invalid_parameter", f"limit must be 1..{max_limit} and offset 0..10000")


# ------------------------------------------------------------------ one event


def facts_of(snap: EventSnapshot) -> EventFacts | None:
    a, rev = snap.analysis, snap.revision
    if a is None:
        return None
    return EventFacts(name=snap.event.name, importance=a.importance, btc_relevance=a.btc_relevance,
                      market_wide=bool((a.evidence or {}).get("market_wide")), scheduled_at=rev.scheduled_at,
                      time_known=rev.time_known, timezone=snap.event.original_timezone, listed=rev.listed,
                      source_status=rev.source_status, first_scheduled_at=snap.revisions[0].scheduled_at,
                      values_source=rev.values_source)


def event_dict(snap: EventSnapshot, as_of: datetime, windows: WindowConfig) -> dict[str, Any]:
    ev, rev, a = snap.event, snap.revision, snap.analysis
    source = SOURCES.get(ev.source)
    facts = facts_of(snap)
    risk = assess(facts, as_of, windows) if facts is not None else None
    status, basis = (risk.pop("status"), risk.pop("status_basis")) if risk else ("unknown", "not analysed at as_of")
    analysis = None
    if a is not None:
        evidence = dict(a.evidence or {})
        analysis = {"rules_version": a.rules_version, "analyzed_at": a.analyzed_at, "rule": evidence.get("rule"),
                    "basis": evidence.get("basis"), "evidence": evidence}
    return {"id": ev.id, "event_key": ev.event_key, "name": ev.name, "title": rev.title, "country": ev.country,
            "source": {"id": ev.source, "publisher": source.publisher if source else None,
                       "name": source.name if source else ev.source,
                       "attribution": source.attribution if source else None},
            "category": a.category if a else None, "importance": a.importance if a else None,
            "btc_relevance": a.btc_relevance if a else None, "market_wide": facts.market_wide if facts else None,
            "scheduled_at": rev.scheduled_at, "scheduled_local": rev.scheduled_local,
            "original_timezone": ev.original_timezone, "local_date": ev.local_date, "time_known": rev.time_known,
            "status": status, "status_basis": basis, "listed": rev.listed, "source_status": rev.source_status,
            "values": {k: getattr(rev, k) for k in ("forecast", "previous", "actual", "unit", "change_bp",
                                                     "values_source")},
            "description": rev.description, "location": rev.location, "link": (ev.source_meta or {}).get("link"),
            "first_seen_at": ev.first_seen_at, "revision": rev.revision, "revisions_known": len(snap.revisions),
            "revision_seen_at": rev.seen_at, "revision_changed_by": rev.changed_by,
            "analysis": analysis, "risk": risk}


def compact(d: dict[str, Any]) -> dict[str, Any]:
    risk = d["risk"] or {}
    return {"id": d["id"], "name": d["name"], "category": d["category"], "importance": d["importance"],
            "scheduled_at": d["scheduled_at"], "scheduled_local": d["scheduled_local"], "status": d["status"],
            "minutes_until": risk.get("minutes_until"), "phase": risk.get("phase")}


def _matches(d: dict[str, Any], q: EventQuery) -> bool:
    if q.categories and d["category"] not in q.categories:
        return False
    if q.importance and d["importance"] not in q.importance:
        return False
    return not (q.statuses and d["status"] not in q.statuses)


def _page(rows: list[dict[str, Any]], limit: int, offset: int) -> dict[str, Any]:
    page = rows[offset:offset + limit]
    return {"offset": offset, "limit": limit, "count": len(page), "total_matching": len(rows),
            "next_offset": offset + limit if offset + limit < len(rows) else None, "events": page}


def _attribution(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({d["source"]["attribution"] for d in rows if d["source"]["attribution"]})


# ------------------------------------------------------------------ views


def events_view(repo: MacroRepository, settings: Any, q: EventQuery) -> dict[str, Any]:
    windows = WindowConfig.from_settings(settings)
    snaps = repo.snapshot(as_of=q.as_of, start=q.start, end=q.end, countries=q.countries or None,
                          max_items=settings.macro_max_query_items)
    rows = [d for d in (event_dict(s, q.as_of, windows) for s in snaps) if _matches(d, q)]
    page = _page(rows, q.limit, q.offset)
    return {"as_of": q.as_of, "window": {"start": q.start, "end": q.end},
            "filters": {"categories": list(q.categories), "countries": list(q.countries),
                        "importance": list(q.importance), "statuses": list(q.statuses)},
            **page, "attribution": _attribution(page["events"]), "meaning": MEANING, "limitations": LIMITATIONS}


def event_view(repo: MacroRepository, settings: Any, event_id: int, as_of: datetime) -> dict[str, Any] | None:
    snaps = repo.snapshot(as_of=as_of, event_ids=[event_id], max_items=1)
    if not snaps:
        return None
    snap = snaps[0]
    out = event_dict(snap, as_of, WindowConfig.from_settings(settings))
    out["revisions"] = [{"revision": r.revision, "seen_at": r.seen_at, "changed_by": r.changed_by, "title": r.title,
                         "scheduled_at": r.scheduled_at, "scheduled_local": r.scheduled_local,
                         "time_known": r.time_known, "listed": r.listed, "source_status": r.source_status,
                         "values": {k: getattr(r, k) for k in ("forecast", "previous", "actual", "unit", "change_bp",
                                                               "values_source")}}
                        for r in snap.revisions]
    return {"as_of": as_of, "event": out, "meaning": MEANING, "limitations": LIMITATIONS}


def upcoming_view(repo: MacroRepository, settings: Any, *, as_of: datetime, hours: int, min_importance: str,
                  categories: tuple[str, ...] = (), countries: tuple[str, ...] = (), limit: int = 100,
                  offset: int = 0) -> dict[str, Any]:
    """Events still ahead (status upcoming or delayed) scheduled in [as_of, as_of + hours), soonest first."""
    if not 1 <= hours <= MAX_UPCOMING_HOURS:
        raise ParamError("invalid_parameter", f"hours must be 1..{MAX_UPCOMING_HOURS}")
    floor = IMPORTANCE_ORDER.index(min_importance)
    windows = WindowConfig.from_settings(settings)
    end = as_of + timedelta(hours=hours)
    snaps = repo.snapshot(as_of=as_of, start=as_of, end=end, countries=countries or None,
                          max_items=settings.macro_max_query_items)
    rows = [d for d in (event_dict(s, as_of, windows) for s in snaps)
            if d["status"] in ("upcoming", "delayed") and d["importance"] is not None
            and IMPORTANCE_ORDER.index(d["importance"]) >= floor
            and (not categories or d["category"] in categories)]
    page = _page(rows, limit, offset)
    return {"as_of": as_of, "window": {"start": as_of, "end": end, "hours": hours},
            "filters": {"min_importance": min_importance, "categories": list(categories), "countries": list(countries)},
            **page, "attribution": _attribution(page["events"]), "meaning": MEANING, "limitations": LIMITATIONS}


def _coverage(repo: MacroRepository, as_of: datetime) -> dict[str, Any]:
    cov = repo.coverage(as_of)
    if not cov["events_known"]:
        status, basis = "NO_DATA", "no calendar data was known at as_of: a risk of 0 means 'unknown', not 'calm'"
    elif cov["horizon_end"] is None or cov["horizon_end"] < as_of + SHORT_HORIZON:
        status, basis = "HORIZON_SHORT", "the known calendar ends within 7 days of as_of"
    else:
        status, basis = "OK", "calendar data known at as_of reaches at least 7 days ahead"
    return {**cov, "status": status, "basis": basis}


def _risk_rows(repo: MacroRepository, settings: Any, as_of: datetime,
               ahead: timedelta) -> tuple[WindowConfig, list[dict[str, Any]]]:
    windows = WindowConfig.from_settings(settings)
    start = as_of - timedelta(minutes=windows.max_tail())
    end = as_of + max(timedelta(minutes=windows.max_before() + 1), ahead)
    snaps = repo.snapshot(as_of=as_of, start=start, end=end, max_items=settings.macro_max_query_items)
    return windows, [event_dict(s, as_of, windows) for s in snaps]


def _next_high_impact(rows: list[dict[str, Any]], as_of: datetime) -> dict[str, Any] | None:
    ahead = [d for d in rows if d["importance"] in HIGH_IMPACT and d["status"] in ("upcoming", "delayed")
             and d["scheduled_at"] >= as_of]
    return compact(min(ahead, key=lambda d: (d["scheduled_at"], d["id"]))) if ahead else None


def risk_view(repo: MacroRepository, settings: Any, *, as_of: datetime) -> dict[str, Any]:
    """The macro event-risk contract (``contract_version``) for later consumers (Stage 10 AI analyst, Stage 11
    signals): the risk at as_of, its contributors with every component, the next high-impact event and the
    coverage that tells whether 'no risk' means 'no data'."""
    windows, rows = _risk_rows(repo, settings, as_of, NEXT_EVENT_HORIZON)
    active = [d for d in rows if d["risk"] is not None and d["risk"]["phase"] != "outside"]
    summaries = [({**compact(d), "importance": d["importance"], "market_wide": d["market_wide"]}, d["risk"])
                 for d in active]
    return {"contract_version": CONTRACT_VERSION, "as_of": as_of, "rules_version": RULES_VERSION,
            "risk_rules_version": RISK_RULES_VERSION, **aggregate(summaries),
            "active_events": [{**compact(d), "market_wide": d["market_wide"], "btc_relevance": d["btc_relevance"],
                               "status_basis": d["status_basis"], "risk": d["risk"]} for d in active],
            "next_high_impact_event": _next_high_impact(rows, as_of),
            "coverage": _coverage(repo, as_of),
            "windows": {"defaults": {k: w.as_dict() for k, w in windows.defaults.items()},
                        "overrides": {k: w.as_dict() for k, w in windows.overrides.items()}},
            "meaning": MEANING, "limitations": LIMITATIONS}


def summary_view(repo: MacroRepository, settings: Any, *, as_of: datetime, days: int) -> dict[str, Any]:
    if not 1 <= days <= 90:
        raise ParamError("invalid_parameter", "days must be 1..90")
    windows = WindowConfig.from_settings(settings)
    end = as_of + timedelta(days=days)
    snaps = repo.snapshot(as_of=as_of, start=as_of - timedelta(days=1), end=end,
                          max_items=settings.macro_max_query_items)
    rows = [event_dict(s, as_of, windows) for s in snaps]
    ahead = [d for d in rows if d["scheduled_at"] >= as_of]
    recent = [d for d in rows if d["scheduled_at"] < as_of and d["status"] == "released"]
    risk = risk_view(repo, settings, as_of=as_of)
    return {"as_of": as_of, "window": {"start": as_of, "end": end, "days": days},
            "events_ahead": len(ahead),
            "by_category": dict(sorted(Counter(d["category"] for d in ahead if d["category"]).items())),
            "by_importance": {imp: sum(1 for d in ahead if d["importance"] == imp) for imp in IMPORTANCE_ORDER},
            "by_status": dict(sorted(Counter(d["status"] for d in ahead).items())),
            "high_impact_ahead": [compact(d) for d in ahead if d["importance"] in HIGH_IMPACT][:20],
            "released_last_24h": [{**compact(d), "values": d["values"]} for d in recent
                                  if d["importance"] in HIGH_IMPACT or d["values"]["actual"] is not None],
            "risk_now": {"market_wide_risk": {k: risk["market_wide_risk"][k] for k in ("score", "level")},
                         "crypto_volatility_risk": {k: risk["crypto_volatility_risk"][k] for k in ("score", "level")},
                         "direction": dict(DIRECTION)},
            "next_high_impact_event": risk["next_high_impact_event"], "coverage": risk["coverage"],
            "meaning": MEANING, "limitations": LIMITATIONS}


BLOCKED_SOURCES = [
    {"publisher": "U.S. Bureau of Labor Statistics", "releases": ["CPI", "PPI", "Employment Situation"],
     "reason": "every bls.gov URL answers HTTP 403 to automated clients (BLS usage policy); not worked around"},
    {"publisher": "U.S. Bureau of Economic Analysis", "releases": ["GDP", "PCE / Personal Income and Outlays"],
     "reason": "host not allowed by this environment's network policy; the API needs a key"},
    {"publisher": "U.S. Department of Labor", "releases": ["Unemployment Insurance Weekly Claims"],
     "reason": "host not allowed by this environment's network policy"},
    {"publisher": "FRED (St. Louis Fed)", "releases": ["release calendars"],
     "reason": "host not allowed by this environment's network policy; the API needs a key"},
    {"publisher": "Institute for Supply Management", "releases": ["ISM Manufacturing / Services"],
     "reason": "proprietary data and terms"},
]


def sources_view(repo: MacroRepository, settings: Any, *, now: datetime) -> dict[str, Any]:
    """The registry with each source's CURRENT collection state (not point-in-time)."""
    states = repo.states()
    out = []
    for source in SOURCES.values():
        state = states.get(source.id, {})
        enabled = source.id in settings.macro_sources
        min_poll = max(source.min_poll_seconds, settings.macro_min_poll_seconds)
        last_ok = state.get("last_success_at")
        backoff = state.get("backoff_until")
        if not enabled:
            health = "DISABLED"
        elif backoff is not None and backoff > now:
            health = "BACKED_OFF"
        elif last_ok is None:
            health = "FAILING" if state.get("last_status") == "failed" else "NO_DATA"
        elif state.get("last_status") == "failed":
            health = "FAILING"
        else:
            health = "OK" if (now - last_ok).total_seconds() <= 3 * min_poll else "STALE"
        out.append({**source.as_dict(), "enabled": enabled, "effective_min_poll_seconds": min_poll, "health": health,
                    "last_success_age_seconds": (now - last_ok).total_seconds() if last_ok else None,
                    "state": {k: state.get(k) for k in ("last_attempt_at", "last_success_at", "last_status",
                                                        "last_http_status", "last_error", "consecutive_failures",
                                                        "backoff_until", "last_items_seen")}})
    return {"now": now, "collection_enabled": settings.macro_enabled, "scheduled_collection": False,
            "health_rule": "OK = last success within 3 minimum poll intervals; STALE = older; FAILING = last attempt "
                           "failed; BACKED_OFF = paused after failures or a Retry-After; NO_DATA = never collected",
            "sources": out, "unavailable_sources": BLOCKED_SOURCES, "rules_version": RULES_VERSION,
            "risk_rules_version": RISK_RULES_VERSION, "categories": list(CATEGORIES), "importance": list(IMPORTANCE),
            "statuses": list(STATUSES), "countries": list(COUNTRIES)}
