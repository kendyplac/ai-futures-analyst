"""Macro source registry (Stage 9): the verified official sources and how each is read. Plain data, no I/O.

Verified 2026-11-30 from the build environment (generic User-Agent, no keys):
* ``fed_calendar`` - https://www.federalreserve.gov/json/calendar.json: the Federal Reserve Board's own event
  calendar (FOMC meetings / press conferences / minutes, Beige Book, the Board's statistical releases, speeches,
  testimony, holidays) with dates and local times; ETag / Last-Modified honoured (304). Its times are US Eastern
  (the Board's own announcements in the same file read "The FOMC statement will be released as scheduled at
  2 p.m. EST" for meetings listed at "2:00 p.m.").
* ``fed_rate_decisions`` - https://www.federalreserve.gov/monetarypolicy/openmarket.htm: the FOMC's target
  federal funds range after each CHANGE (date, increase / decrease in basis points, level); Last-Modified honoured.
  Meetings without a change are not listed there, so a hold is never inferred.
Both: "information on Board's website is in the public domain and may be copied and distributed without
permission"; the host has no robots.txt (404).

Not available (documented in docs/MACRO.md): BLS (CPI, PPI, employment, unemployment - every bls.gov URL answers 403
"bot activity that doesn't conform to BLS usage policy is prohibited"), BEA (GDP, PCE), DOL (jobless claims) and
FRED (hosts not allowed by this environment's network policy; the APIs need keys), ISM (proprietary). No source of
consensus forecasts is free and official, so ``forecast`` is always empty.
"""

from dataclasses import dataclass

KINDS = ("fed_calendar_json", "fed_openmarket_html")
FED_TIMEZONE = "America/New_York"


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    kind: str
    publisher: str
    name: str
    url: str
    min_poll_seconds: int
    timezone: str
    content_types: tuple[str, ...]  # accepted response content types
    attribution: str
    terms: str

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"invalid source definition {self.id!r}")

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "publisher": self.publisher, "name": self.name, "url": self.url,
                "min_poll_seconds": self.min_poll_seconds, "timezone": self.timezone, "attribution": self.attribution,
                "terms": self.terms}


_FED_TERMS = ("Federal Reserve Board website: public domain, may be copied and distributed without permission; "
              "no robots.txt restrictions")
_FED = "Source: Board of Governors of the Federal Reserve System"

SOURCES: dict[str, Source] = {s.id: s for s in (
    Source("fed_calendar", "fed_calendar_json", "federal_reserve", "Federal Reserve Board calendar",
           "https://www.federalreserve.gov/json/calendar.json", 3600, FED_TIMEZONE, ("json",), _FED,
           _FED_TERMS + "; times are US Eastern"),
    Source("fed_rate_decisions", "fed_openmarket_html", "federal_reserve", "FOMC target range changes (open market)",
           "https://www.federalreserve.gov/monetarypolicy/openmarket.htm", 3600, FED_TIMEZONE, ("html",), _FED,
           _FED_TERMS + "; lists changes of the target range only"),
)}
