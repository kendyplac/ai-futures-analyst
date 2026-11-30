"""Parsing of the Federal Reserve sources (Stage 9). Pure: no I/O.

``parse_calendar`` (https://www.federalreserve.gov/json/calendar.json, UTF-8 with a byte-order mark): every event
row has ``title``, ``type``, ``month`` ("YYYY-MM"), ``days`` (one day or a comma-separated list - a weekly release
is one row per month) and ``time`` ("2:00 p.m." or empty). A row becomes one entry per listed day. A row without a
month (the file holds undated legacy entries), with an impossible day, an unreadable time or no title is counted
by reason and skipped - never repaired or guessed.

``parse_openmarket`` (https://www.federalreserve.gov/monetarypolicy/openmarket.htm): one table per year (an
``<h4>`` with the year, then rows "Date | Increase | Decrease | Level (%)", e.g. "September 17 | 25 | 0 |
3.75-4.00"). Only changes of the target range are listed, each under its EFFECTIVE date - the day after the
announcement (the 2025-09-17 decision is listed as "September 18"; the page notes that the March 2020 action "was
corrected from March 3, 2020, to March 4, 2020"). "..." means no change in that column; a basis-point range ("75-100",
December 2008) cannot be one number, so that row's change is ``None``; a footnote mark ("March 4*") is dropped.
"""

import calendar as _calendar
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any

MAX_ROWS = 20_000
_TIME = re.compile(r"^(\d{1,2}):(\d{2})\s*([ap])\.?m\.?$", re.IGNORECASE)
_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
_MONTHS = {name: i for i, name in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                              "september", "october", "november", "december"), start=1)}
_LEVEL = re.compile(r"^(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?$")


class SourceFormatError(ValueError):
    """The response is not in the documented format (unparsable, wrong shape)."""


@dataclass(frozen=True, slots=True)
class CalendarEntry:
    title: str
    event_type: str
    local_date: date
    local_time: time | None  # None: the source gives no time
    description: str
    location: str
    link: str | None


@dataclass
class ParsedCalendar:
    entries: list[CalendarEntry] = field(default_factory=list)
    invalid: Counter = field(default_factory=Counter)


@dataclass(frozen=True, slots=True)
class RateChange:
    effective_date: date
    increase_bp: int | None  # None: published as a range (ambiguous)
    decrease_bp: int | None
    level: str  # as published, normalised: "3.75-4.00" or "1.00"

    @property
    def change_bp(self) -> int | None:
        if self.increase_bp is None or self.decrease_bp is None:
            return None
        return self.increase_bp - self.decrease_bp


def parse_time(text: str) -> time | None:
    """'2:00 p.m.' -> 14:00; '' -> None; anything else: ValueError."""
    text = (text or "").strip()
    if not text:
        return None
    m = _TIME.fullmatch(text)
    if not m:
        raise ValueError(f"unreadable time {text[:20]!r}")
    hour, minute, half = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    if not 1 <= hour <= 12 or minute > 59:
        raise ValueError(f"impossible time {text[:20]!r}")
    return time(hour % 12 + (12 if half == "p" else 0), minute)


def _str(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def parse_calendar(body: bytes) -> ParsedCalendar:
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise SourceFormatError("the calendar is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise SourceFormatError("the calendar has no 'events' list")
    rows = data["events"]
    if len(rows) > MAX_ROWS:
        raise SourceFormatError(f"the calendar has more than {MAX_ROWS} rows")
    out = ParsedCalendar()
    for row in rows:
        if not isinstance(row, dict) or not row:
            out.invalid["empty row"] += 1
            continue
        title, month = _str(row, "title"), _str(row, "month")
        if not title:
            out.invalid["no title"] += 1
            continue
        m = _MONTH.fullmatch(month)
        if not m:
            out.invalid["no month"] += 1
            continue
        year, mon = int(m.group(1)), int(m.group(2))
        if not 1 <= mon <= 12:
            out.invalid["impossible month"] += 1
            continue
        try:
            local_time = parse_time(_str(row, "time"))
        except ValueError:
            out.invalid["unreadable time"] += 1
            continue
        days_text = [d.strip() for d in _str(row, "days").split(",") if d.strip()]
        last = _calendar.monthrange(year, mon)[1]
        if not days_text or not all(d.isdigit() and 1 <= int(d) <= last for d in days_text):
            out.invalid["impossible day"] += 1
            continue
        for day in sorted({int(d) for d in days_text}):
            out.entries.append(CalendarEntry(
                title=title, event_type=_str(row, "type"), local_date=date(year, mon, day), local_time=local_time,
                description=_str(row, "description"), location=_str(row, "location"),
                link=_str(row, "link") or _str(row, "live") or None))
    return out


class _OpenMarketParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[int | None, list[str]]] = []
        self._year: int | None = None
        self._in_h4 = self._in_cell = False
        self._h4 = ""
        self._row: list[str] | None = None
        self._cell = ""

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "h4":
            self._in_h4, self._h4 = True, ""
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._in_cell, self._cell = True, ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "h4" and self._in_h4:
            self._in_h4 = False
            text = self._h4.strip()
            self._year = int(text) if re.fullmatch(r"\d{4}", text) else None
        elif tag in ("td", "th") and self._in_cell and self._row is not None:
            self._in_cell = False
            self._row.append(re.sub(r"\s+", " ", self._cell).strip())
        elif tag == "tr" and self._row is not None:
            self.rows.append((self._year, self._row))
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._in_h4:
            self._h4 += data
        if self._in_cell:
            self._cell += data


def _month_day(text: str, year: int) -> date:
    """'September 17' / 'March 4*' -> a date (English month names, independent of the process locale)."""
    m = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2})\s*\**", text.strip())
    month = _MONTHS.get(m.group(1).lower()) if m else None
    if month is None:
        raise ValueError(f"date {text[:20]!r}")
    return date(year, month, int(m.group(2)))  # ValueError for an impossible day


def _bp(text: str) -> int | None:
    text = text.strip()
    if text in ("", "...", "\u2026"):
        return 0
    if text.isdigit():
        return int(text)
    if re.fullmatch(r"\d+\s*-\s*\d+", text):
        return None  # a range of basis points: not one number
    raise ValueError(f"basis points {text[:20]!r}")


def _level(text: str) -> str:
    m = _LEVEL.fullmatch(re.sub(r"[^\d.\-]", "", text))
    if not m:
        raise ValueError(f"level {text!r}")
    try:
        parts = [Decimal(g) for g in m.groups() if g is not None]
    except InvalidOperation:
        raise ValueError(f"level {text!r}") from None
    if len(parts) == 2 and parts[0] > parts[1]:
        raise ValueError(f"inverted range {text!r}")
    return "-".join(f"{p:.2f}" for p in parts)


def parse_openmarket(body: bytes) -> tuple[list[RateChange], Counter]:
    parser = _OpenMarketParser()
    try:
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
    except Exception:  # noqa: BLE001 - html.parser raises assorted errors on broken markup
        raise SourceFormatError("the rate page is not readable HTML") from None
    changes, invalid = [], Counter()
    for year, cells in parser.rows:
        if len(cells) != 4 or cells[0].lower() == "date":
            continue  # header rows and other tables
        if year is None:
            invalid["row without a year"] += 1
            continue
        try:
            when = _month_day(cells[0], year)
            changes.append(RateChange(when, _bp(cells[1]), _bp(cells[2]), _level(cells[3])))
        except ValueError:
            invalid["unreadable row"] += 1
    if not changes:
        raise SourceFormatError("no target range rows found")
    return sorted(set(changes), key=lambda c: c.effective_date), invalid
