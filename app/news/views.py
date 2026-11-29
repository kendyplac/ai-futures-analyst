"""Read side of the news intelligence (Stage 8): point-in-time item lists, summaries and source health.
Shared by the API and the CLI. Reads the database only.

Everything is "as known at ``as_of``" (``NewsRepository.snapshot``): items first seen by then, their latest
revision seen by then, the newest analysis computed by then, and story corroboration from items first seen
by then. Scores that depend on time are computed here, from ``as_of``:
* freshness = round(100 x 0.5 ^ (age / half-life)), age = as_of - effective_at; STALE after 7 days;
* impact = min(100, base_impact + 10 per other publisher in the story, at most +20);
* attention (sorting only) = round(relevance x impact x confidence x freshness / 100^3).
For one currency (instrument endpoints, ``symbol`` filter) an item is associated DIRECTLY (the currency is
named) or MARKET-WIDE (a market-wide event: macro, OKX operations, crypto regulation): relevance
market_relevance for BTC / ETH and 60 % of it for other currencies, direction always ``unknown``.
"""

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.news.analysis import CATEGORIES, DIRECTIONS, DISCLAIMER, RULES_VERSION
from app.news.repository import ItemSnapshot, NewsRepository
from app.news.sources import SOURCES

HOUR = 3600
HALF_LIFE_SECONDS = {"exchange_operations": 6 * HOUR, "market_commentary": 6 * HOUR, "regulation_enforcement": 48 * HOUR,
                     "regulation_policy": 48 * HOUR}
DEFAULT_HALF_LIFE = 24 * HOUR
STALE_AFTER = timedelta(days=7)
MAX_WINDOW = timedelta(days=90)  # official sources are sparse: OKX may announce rarely per region
MAX_HOURS = 24 * 90
SORTS = ("newest", "attention")
MAJORS = ("BTC", "ETH")
CORROBORATION_STEP, CORROBORATION_MAX = 10, 20
SUMMARY_WINDOWS = {"1h": 3600, "4h": 4 * 3600, "24h": 24 * 3600}
_USDT_SWAP = re.compile(r"([A-Z0-9]{1,30})-USDT-SWAP")
_CURRENCY = re.compile(r"[A-Z0-9]{1,20}")

MEANING = ("News from approved official sources as known at as_of, with deterministic rule-based categories, "
           "symbols and scores (0-100). " + DISCLAIMER)
LIMITATIONS = [
    ("Only official sources whose access and terms were verified are collected (OKX announcements and system "
     "status, Federal Reserve and CFTC press releases); general crypto media is not covered."),
    "OKX announcements are restricted by the collector's IP: another region sees other announcements.",
    ("Items exist only for periods in which the collector ran; as_of reflects when THIS bot first saw an item, "
     "not when the source says it was published (published_at is shown as the source's claim)."),
    ("Categories, symbols and directions come from fixed keyword and symbol rules (rules version "
     f"{RULES_VERSION}); they miss context and nuance. Direction is 'unknown' unless an explicit event rule applies."),
    "Scores are heuristics for sorting and filtering, not probabilities and not predictions of price.",
]


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


@dataclass(frozen=True, slots=True)
class Query:
    as_of: datetime
    start: datetime
    currency: str | None = None
    include_market_wide: bool = True
    categories: tuple[str, ...] = ()
    directions: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    min_relevance: int = 0
    min_impact: int = 0
    min_confidence: int = 0
    sort: str = "newest"
    limit: int = 50
    offset: int = 0


# ------------------------------------------------------------------ parameter parsing (API + CLI)


def parse_currency(text: str | None) -> str | None:
    """'BTC', 'btc' or 'BTC-USDT-SWAP' -> 'BTC'."""
    if text is None or not text.strip():
        return None
    value = text.strip().upper()
    if m := _USDT_SWAP.fullmatch(value):
        return m.group(1)
    if _CURRENCY.fullmatch(value):
        return value
    raise ParamError("invalid_symbol", "symbol must be a currency (e.g. BTC) or an OKX USDT perpetual (BTC-USDT-SWAP)")


def parse_instrument(symbol: str) -> str:
    m = _USDT_SWAP.fullmatch(symbol.strip().upper())
    if not m:
        raise ParamError("invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    return m.group(1)


def parse_list(text: str | None, allowed: Sequence[str], name: str) -> tuple[str, ...]:
    if text is None or not text.strip():
        return ()
    values = tuple(dict.fromkeys(v.strip().lower() if name != "source" else v.strip() for v in text.split(",")
                                 if v.strip()))
    bad = [v for v in values if v not in allowed]
    if bad:
        raise ParamError("invalid_parameter", f"unknown {name} {bad[:5]}; allowed: {list(allowed)}")
    return values


def window_start(as_of: datetime, hours: int | None, start: datetime | None) -> datetime:
    if start is not None:
        if start.tzinfo is None:
            raise ParamError("invalid_parameter", "start needs a timezone, e.g. 2026-11-28T12:00:00Z")
        if start > as_of:
            raise ParamError("invalid_parameter", "start must not be after as_of")
        if as_of - start > MAX_WINDOW:
            raise ParamError("invalid_parameter", "the window may span at most 90 days")
        return start
    if hours is None or not 1 <= hours <= MAX_HOURS:
        raise ParamError("invalid_parameter", f"hours must be 1..{MAX_HOURS}")
    return as_of - timedelta(hours=hours)


# ------------------------------------------------------------------ scoring at as_of


def freshness(category: str | None, effective_at: datetime, as_of: datetime) -> dict[str, Any]:
    age = max(0.0, (as_of - effective_at).total_seconds())
    half_life = HALF_LIFE_SECONDS.get(category or "", DEFAULT_HALF_LIFE)
    return {"score": round(100 * 0.5 ** (age / half_life)), "age_seconds": age, "half_life_seconds": half_life,
            "stale": age > STALE_AFTER.total_seconds()}


def _association(snap: ItemSnapshot, currency: str) -> dict[str, Any] | None:
    a = snap.analysis
    if a is None:
        return None
    for s in snap.symbols:
        if s.currency == currency:
            return {"currency": currency, "association": "direct", "match_type": s.match_type, "location": s.location,
                    "matched_text": s.matched_text, "relevance": s.relevance, "confidence": s.confidence,
                    "direction": s.direction, "direction_basis": s.direction_basis,
                    "direction_confidence": s.direction_confidence}
    if a.market_wide:
        relevance = a.market_relevance if currency in MAJORS else round(a.market_relevance * 0.6)
        return {"currency": currency, "association": "market_wide", "match_type": None, "location": None,
                "matched_text": None, "relevance": relevance, "confidence": a.confidence, "direction": "unknown",
                "direction_basis": None, "direction_confidence": None}
    return None


def _scores(snap: ItemSnapshot, as_of: datetime, association: dict[str, Any] | None) -> dict[str, Any] | None:
    a = snap.analysis
    if a is None:
        return None
    others = len(snap.story_publishers - {snap.item.publisher})
    bonus = min(CORROBORATION_MAX, CORROBORATION_STEP * others)
    impact = min(100, a.base_impact + bonus)
    relevance = association["relevance"] if association else a.relevance
    confidence = association["confidence"] if association else a.confidence
    fresh = freshness(a.category, snap.item.effective_at, as_of)
    attention = round(relevance * impact * confidence * fresh["score"] / 1_000_000)
    return {"relevance": relevance, "impact": impact, "confidence": confidence, "freshness": fresh["score"],
            "attention": attention,
            "components": {"credibility": a.credibility, "base_impact": a.base_impact, "rule_strength": a.rule_strength,
                           "corroborating_publishers": others, "corroboration_bonus": bonus,
                           "age_seconds": fresh["age_seconds"], "half_life_seconds": fresh["half_life_seconds"],
                           "attention_formula": "relevance x impact x confidence x freshness / 100^3"}}


def item_dict(snap: ItemSnapshot, as_of: datetime, currency: str | None = None) -> dict[str, Any]:
    item, rev, a = snap.item, snap.revision, snap.analysis
    source = SOURCES.get(item.source)
    association = _association(snap, currency) if currency else None
    fresh = freshness(a.category if a else None, item.effective_at, as_of)
    analysis = None
    if a is not None:
        analysis = {"rules_version": a.rules_version, "analyzed_at": a.analyzed_at, "category": a.category,
                    "category_basis": a.category_basis, "rule_strength": a.rule_strength, "market_wide": a.market_wide,
                    "market_relevance": a.market_relevance, "evidence": a.evidence, "explanation": a.explanation,
                    "symbols": [{"currency": s.currency, "match_type": s.match_type, "location": s.location,
                                 "matched_text": s.matched_text, "relevance": s.relevance, "confidence": s.confidence,
                                 "direction": s.direction, "direction_basis": s.direction_basis,
                                 "direction_confidence": s.direction_confidence} for s in snap.symbols]}
    return {"id": item.id, "story_id": item.story_id,
            "source": {"id": item.source, "publisher": item.publisher, "name": source.name if source else item.source,
                       "credibility": source.credibility if source else None,
                       "attribution": source.attribution if source else None},
            "title": rev.title, "summary": rev.summary, "url": item.url,
            "published_at": item.published_at, "effective_at": item.effective_at,
            "timestamp_quality": item.timestamp_quality, "first_seen_at": item.first_seen_at,
            "revision": rev.revision, "revisions_known": snap.revisions_known, "revision_seen_at": rev.seen_at,
            "source_tags": item.source_tags, "age_seconds": fresh["age_seconds"], "stale": fresh["stale"],
            "analysis": analysis, "association": association, "scores": _scores(snap, as_of, association),
            "corroborating_publishers": sorted(snap.story_publishers - {item.publisher})}


def _directions(d: dict[str, Any]) -> set[str]:
    if d["association"] is not None:
        return {d["association"]["direction"]}
    symbols = (d["analysis"] or {}).get("symbols") or []
    return {s["direction"] for s in symbols} or {"unknown"}


def _matches(d: dict[str, Any], q: Query) -> bool:
    if q.currency is not None:
        assoc = d["association"]
        if assoc is None or (assoc["association"] == "market_wide" and not q.include_market_wide):
            return False
    if q.categories and (d["analysis"] is None or d["analysis"]["category"] not in q.categories):
        return False
    if q.directions and (d["analysis"] is None or not _directions(d) & set(q.directions)):
        return False
    if q.min_relevance or q.min_impact or q.min_confidence:
        s = d["scores"]
        if s is None or s["relevance"] < q.min_relevance or s["impact"] < q.min_impact or s["confidence"] < q.min_confidence:
            return False
    return True


def _sort_key(d: dict[str, Any], sort: str) -> tuple:
    newest = (-d["effective_at"].timestamp(), -d["id"])
    if sort == "attention":
        return (-(d["scores"]["attention"] if d["scores"] else -1), *newest)
    return newest


# ------------------------------------------------------------------ views


def _envelope_sources(dicts: list[dict[str, Any]]) -> list[str]:
    return sorted({d["source"]["attribution"] for d in dicts if d["source"]["attribution"]})


def items_view(repo: NewsRepository, settings: Any, q: Query) -> dict[str, Any]:
    snaps = repo.snapshot(as_of=q.as_of, start=q.start, sources=q.sources or None,
                          max_items=settings.news_max_query_items)
    dicts = [item_dict(s, q.as_of, q.currency) for s in snaps]
    matching = sorted((d for d in dicts if _matches(d, q)), key=lambda d: _sort_key(d, q.sort))
    page = matching[q.offset:q.offset + q.limit]
    next_offset = q.offset + q.limit if q.offset + q.limit < len(matching) else None
    return {"as_of": q.as_of, "window": {"start": q.start, "end": q.as_of},
            "filters": {"currency": q.currency, "include_market_wide": q.include_market_wide,
                        "categories": list(q.categories), "directions": list(q.directions), "sources": list(q.sources),
                        "min_relevance": q.min_relevance, "min_impact": q.min_impact, "min_confidence": q.min_confidence},
            "sort": q.sort, "offset": q.offset, "limit": q.limit, "count": len(page), "total_matching": len(matching),
            "next_offset": next_offset, "items": page, "attribution": _envelope_sources(page),
            "meaning": MEANING, "limitations": LIMITATIONS}


def item_view(repo: NewsRepository, settings: Any, item_id: int, as_of: datetime) -> dict[str, Any] | None:
    snaps = repo.snapshot(as_of=as_of, item_ids=[item_id], max_items=1)
    if not snaps:
        return None
    snap = snaps[0]
    out = item_dict(snap, as_of)
    out["revisions"] = [{"revision": r.revision, "title": r.title, "summary": r.summary, "seen_at": r.seen_at,
                         "source_updated_at": r.source_updated_at} for r in repo.revisions_known(item_id, as_of)]
    out["story"] = [{"id": m.id, "source": m.source, "publisher": m.publisher, "url": m.url,
                     "first_seen_at": m.first_seen_at} for m in repo.story_members(snap.item.story_id, as_of)]
    return {"as_of": as_of, "item": out, "meaning": MEANING, "limitations": LIMITATIONS}


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    a, s = d["analysis"] or {}, d["scores"] or {}
    return {"id": d["id"], "title": d["title"], "url": d["url"], "source": d["source"]["id"],
            "effective_at": d["effective_at"], "category": a.get("category"),
            "direction": (d["association"] or {}).get("direction"), "scores": {k: s.get(k) for k in (
                "relevance", "impact", "confidence", "freshness", "attention")} if s else None}


def _window_stats(dicts: list[dict[str, Any]], top: int) -> dict[str, Any]:
    analyzed = [d for d in dicts if d["analysis"] is not None]
    ranked = sorted(dicts, key=lambda d: _sort_key(d, "attention"))
    out: dict[str, Any] = {"items": len(dicts), "analyzed": len(analyzed),
                           "by_category": dict(sorted(Counter(d["analysis"]["category"] for d in analyzed).items())),
                           "max_impact": max((d["scores"]["impact"] for d in analyzed), default=None),
                           "top_items": [_compact(d) for d in ranked[:top]]}
    if dicts and dicts[0]["association"] is not None:
        out["direct"] = sum(1 for d in dicts if d["association"]["association"] == "direct")
        out["market_wide"] = len(dicts) - out["direct"]
        out["directions"] = dict(sorted(Counter(d["association"]["direction"] for d in dicts).items()))
    return out


def instrument_summary_view(repo: NewsRepository, settings: Any, *, exchange: str, symbol: str, currency: str,
                            as_of: datetime) -> dict[str, Any]:
    start = as_of - timedelta(seconds=max(SUMMARY_WINDOWS.values()))
    snaps = repo.snapshot(as_of=as_of, start=start, max_items=settings.news_max_query_items)
    dicts = [d for d in (item_dict(s, as_of, currency) for s in snaps) if d["association"] is not None]
    windows = {}
    for name, seconds in SUMMARY_WINDOWS.items():
        cut = as_of - timedelta(seconds=seconds)
        windows[name] = _window_stats([d for d in dicts if d["effective_at"] >= cut], top=5)
    return {"as_of": as_of, "exchange": exchange, "symbol": symbol, "currency": currency, "windows": windows,
            "meaning": MEANING, "limitations": LIMITATIONS}


def market_summary_view(repo: NewsRepository, settings: Any, *, as_of: datetime, hours: int) -> dict[str, Any]:
    start = window_start(as_of, hours, None)
    snaps = repo.snapshot(as_of=as_of, start=start, max_items=settings.news_max_query_items)
    dicts = [item_dict(s, as_of) for s in snaps]
    stats = _window_stats(dicts, top=10)
    currencies: dict[str, Counter] = {}
    for d in dicts:
        for s in (d["analysis"] or {}).get("symbols") or []:
            currencies.setdefault(s["currency"], Counter())[s["direction"]] += 1
    ranked = sorted(currencies.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))[:20]
    stats["by_source"] = dict(sorted(Counter(d["source"]["id"] for d in dicts).items()))
    stats["currencies"] = [{"currency": c, "items": sum(n.values()), "directions": dict(sorted(n.items()))}
                           for c, n in ranked]
    return {"as_of": as_of, "window": {"start": start, "end": as_of, "hours": hours}, **stats,
            "meaning": MEANING, "limitations": LIMITATIONS}


def sources_view(repo: NewsRepository, settings: Any, *, now: datetime) -> dict[str, Any]:
    """The registry with each source's CURRENT collection state (not point-in-time)."""
    states = repo.states()
    out = []
    for source in SOURCES.values():
        state = states.get(source.id, {})
        enabled = source.id in settings.news_sources
        min_poll = max(source.min_poll_seconds, settings.news_min_poll_seconds)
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
    return {"now": now, "collection_enabled": settings.news_enabled, "scheduled_collection": False,
            "health_rule": "OK = last success within 3 minimum poll intervals; STALE = older; FAILING = last attempt "
                           "failed; BACKED_OFF = paused after failures or a Retry-After; NO_DATA = never collected",
            "sources": out, "rules_version": RULES_VERSION, "categories": list(CATEGORIES),
            "directions": list(DIRECTIONS)}
