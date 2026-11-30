"""Normalisation (Stage 9): calendar rows -> events with a stable identity, a canonical name and UTC times. Pure.

* Text: HTML entities are decoded ("New Year&#39;s Day"), markup is dropped from descriptions, whitespace is
  collapsed and the separator variants the Board uses ("Speech--Chair ...", "Speech -- ...", "CP- Commercial
  Paper") become " - ". Words joined by a plain hyphen ("Charge-Off") are left alone.
* Canonical name: a statistical release is named by its release code (``CODES``; "Commercial Paper" without the
  code is CP), the FOMC entries by their fixed names whatever their capitalisation ("FOMC meeting"), remarks by
  format and speaker with the speaker's role normalised ("Chairman" -> "Chair", "Vice Chairman for Supervision"
  -> "Vice Chair for Supervision"). Anything else keeps its cleaned title.
* Identity: ``US|<key name>|<local date>|<ordinal>`` - the key name is the release code or the lower-cased
  canonical name; the ordinal numbers same-name entries on one day in time order (normally 1). A time change on
  the same day is a revision of the same event; a move to another day is a new event (and the old one is
  reported unlisted) - the source gives no identifier that would link the two. A row repeated verbatim is one
  event (counted as "duplicate entry").
* Time: the local date and time are US Eastern (``America/New_York``) and converted with the IANA database, so
  EST / EDT changes are exact. An entry without a time is anchored at local midnight with ``time_known=False``:
  its whole local day is treated as the event window (never a guessed time).
* Status from the source: only an explicit word in the TITLE ("Cancelled", "Postponed") is read; free-text
  descriptions (e.g. a speech called "...has the world economy changed") are never mined for status.
"""

import hashlib
import html
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from app.macro.parse import CalendarEntry

COUNTRY = "US"
MAX_TEXT = 2000
MAX_TITLE = 500

CODES: dict[str, str] = {
    "CP": "CP - Commercial Paper",
    "G.5": "G.5 - Foreign Exchange Rates",
    "G.17": "G.17 - Industrial Production and Capacity Utilization",
    "G.19": "G.19 - Consumer Credit",
    "G.20": "G.20 - Finance Companies",
    "H.3": "H.3 - Aggregate Reserves of Depository Institutions and the Monetary Base",
    "H.4.1": "H.4.1 - Factors Affecting Reserve Balances",
    "H.6": "H.6 - Money Stock Measures",
    "H.8": "H.8 - Assets and Liabilities of Commercial Banks in the U.S.",
    "H.10": "H.10 - Foreign Exchange Rates",
    "H.15": "H.15 - Selected Interest Rates",
    "Z.1": "Z.1 - Financial Accounts of the United States",
}
FIXED_NAMES = ("FOMC Meeting", "FOMC Press Conference", "FOMC Minutes", "Beige Book", "Open Board Meeting")
REMARK_KINDS = {"speech": "Speech", "discussion": "Discussion", "discussions": "Discussion",
                "panel discussion": "Panel Discussion", "lecture": "Lecture", "roundtable": "Roundtable",
                "virtual roundtable": "Roundtable",
                "testimony": "Testimony", "webstream": "Webstream"}
# longest first: "Vice Chair for Supervision" must win over "Vice Chair"
ROLES = (("vice chairman for supervision", "Vice Chair for Supervision", "vice_chair_supervision"),
         ("vice chair for supervision", "Vice Chair for Supervision", "vice_chair_supervision"),
         ("chair pro tempore", "Chair Pro Tempore", "chair"),
         ("vice chairman", "Vice Chair", "vice_chair"),
         ("vice chair", "Vice Chair", "vice_chair"),
         ("chairman", "Chair", "chair"),
         ("chair", "Chair", "chair"),
         ("governor", "Governor", "governor"))

_SEPARATOR = re.compile(r"\s*--\s*|\s+[-–—]\s*|\s*[-–—]\s+")
_CODE = re.compile(r"^(CP|[A-Z]\.\d+(?:\.\d+)?)\s*-\s*(.+)$")
_TAG = re.compile(r"<[^>]*>")
_STATUS = (("cancelled", re.compile(r"\bcancel(?:l)?ed\b", re.IGNORECASE)),
           ("postponed", re.compile(r"\bpostponed\b", re.IGNORECASE)))


class InvalidEvent(ValueError):
    """An entry that cannot be normalised (the message is the reason, used as a counter key)."""


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    event_key: str
    name: str  # canonical name
    key_name: str
    country: str
    original_timezone: str
    local_date: date
    scheduled_at: datetime  # UTC; local midnight when the time is unknown
    scheduled_local: str  # "2026-12-09T14:00" or "2026-12-09" (date only), source local time
    time_known: bool
    title: str  # the source's title, cleaned
    description: str
    location: str
    source_status: str | None  # "cancelled" / "postponed" read from the title, else None
    meta: dict[str, Any] = field(default_factory=dict)  # fixed at first sight (source type, code, speaker)


def clean_text(text: str, limit: int = MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()[:limit]


def html_to_text(text: str, limit: int = MAX_TEXT) -> str:
    """Escaped HTML ("&lt;p&gt;Two-day meeting&lt;/p&gt;") -> plain text: decoded once, tags dropped. No second
    decoding pass, so an escaped tag inside the text stays text."""
    return re.sub(r"\s+", " ", _TAG.sub(" ", html.unescape(text or ""))).strip()[:limit]


def clean_title(title: str) -> str:
    return _SEPARATOR.sub(" - ", clean_text(title, MAX_TITLE)).strip(" -")


def _speaker(text: str) -> tuple[str, str | None, str]:
    """'Chairman Kevin Warsh' -> ('Chair', 'chair', 'Kevin Warsh'); no known role -> ('', None, text)."""
    lower = text.lower()
    for prefix, title, role in ROLES:
        if lower.startswith(prefix + " "):
            return title, role, text[len(prefix):].strip()
    return "", None, text


def canonical(title: str, event_type: str) -> tuple[str, str, dict[str, Any]]:
    """(canonical name, key name, fixed metadata) for a cleaned title."""
    meta: dict[str, Any] = {"fed_type": event_type or None}
    lower = title.lower()
    for name in FIXED_NAMES:
        if lower == name.lower():
            return name, name.lower(), meta
    if lower == "commercial paper":
        return CODES["CP"], "CP", {**meta, "release_code": "CP"}
    m = _CODE.fullmatch(title)
    if m:
        code = m.group(1)
        return CODES.get(code, f"{code} - {m.group(2).strip()}"), code, {**meta, "release_code": code}
    head, sep, rest = title.partition(" - ")
    kind = REMARK_KINDS.get(head.strip().lower())
    if kind is not None:
        meta["remarks"] = kind.lower()
        if not sep:
            return kind, kind.lower(), meta
        role_title, role, person = _speaker(rest.strip())
        meta.update({"speaker_role": role or "other", "speaker": person[:120]})
        name = f"{kind} - {role_title} {person}" if role_title else f"{kind} - {person}"
        return name, name.lower(), meta
    if event_type == "Other" and lower.startswith("holiday - "):
        meta["holiday"] = True
    return title, lower, meta


def local_to_utc(day: date, at: time | None, tz: ZoneInfo) -> tuple[datetime, str]:
    """Local date (+ time) in ``tz`` -> (UTC instant, local text). A wall time that occurs twice (the autumn
    change) is read as its first occurrence; event times are business hours, far from the 01:00-03:00 change."""
    local = datetime.combine(day, at or time(0, 0), tzinfo=tz)
    text = f"{day.isoformat()}T{at.strftime('%H:%M')}" if at is not None else day.isoformat()
    return local.astimezone(UTC), text


def _key(key_name: str, day: date, ordinal: int) -> str:
    name = key_name if len(key_name) <= 160 else f"{key_name[:140]}~{hashlib.sha1(key_name.encode()).hexdigest()[:12]}"
    return f"{COUNTRY}|{name}|{day.isoformat()}|{ordinal}"


def normalize_calendar(entries: list[CalendarEntry], timezone: str) -> tuple[list[NormalizedEvent], Counter]:
    tz = ZoneInfo(timezone)
    invalid: Counter = Counter()
    staged: dict[tuple[str, date], list[tuple[CalendarEntry, str, str, dict[str, Any]]]] = defaultdict(list)
    for entry in entries:
        title = clean_title(entry.title)
        if not title:
            invalid["empty title"] += 1
            continue
        name, key_name, meta = canonical(title, entry.event_type)
        if entry.link:
            meta["link"] = entry.link[:500]
        staged[(key_name, entry.local_date)].append((entry, title, name, meta))
    out: list[NormalizedEvent] = []
    for (key_name, day), group in staged.items():
        group.sort(key=lambda g: (g[0].local_time is not None, g[0].local_time or time(0), g[1],
                                  g[0].description, g[0].location))
        unique, seen = [], set()
        for g in group:  # an identical row listed twice is one event (the Board has published duplicates)
            ident = (g[0].local_time, g[1], g[0].description, g[0].location, g[0].event_type)
            if ident in seen:
                invalid["duplicate entry"] += 1
                continue
            seen.add(ident)
            unique.append(g)
        for ordinal, (entry, title, name, meta) in enumerate(unique, start=1):
            scheduled_at, local_text = local_to_utc(day, entry.local_time, tz)
            status = next((s for s, rx in _STATUS if rx.search(title)), None)
            out.append(NormalizedEvent(
                event_key=_key(key_name, day, ordinal), name=name[:255], key_name=key_name, country=COUNTRY,
                original_timezone=timezone, local_date=day, scheduled_at=scheduled_at, scheduled_local=local_text,
                time_known=entry.local_time is not None, title=title, description=html_to_text(entry.description),
                location=clean_text(entry.location, 500), source_status=status, meta=meta))
    out.sort(key=lambda e: (e.scheduled_at, e.event_key))
    return out, invalid
