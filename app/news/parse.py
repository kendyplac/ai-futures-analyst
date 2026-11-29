"""Feed and API parsing (Stage 8). Pure: no I/O.

XML is parsed with ``defusedxml`` with DTDs, entity declarations and external references forbidden, so
entity-expansion ("billion laughs"), external-entity and DTD-retrieval attacks are refused, never expanded.
RSS 2.0 and Atom 1.0 are supported; RSS 1.0 (RDF) and anything else is a format error. Element text is read
as plain strings (HTML inside a summary is reduced to text later, in ``normalize``).

OKX payloads are validated row by row: a row missing a required field is counted as invalid and skipped.
"""

import xml.etree.ElementTree as StdET
from dataclasses import dataclass, field
from typing import Any

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

_ATOM = "{http://www.w3.org/2005/Atom}"


class FeedFormatError(ValueError):
    """The response is not a feed this collector can read (unparsable, forbidden XML constructs, other format)."""


@dataclass(frozen=True, slots=True)
class RawEntry:
    """One entry as published: raw strings, nothing interpreted yet."""

    title: str | None
    link: str | None
    guid: str | None = None
    summary: str | None = None
    published: str | None = None
    updated: str | None = None
    categories: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ParsedFeed:
    entries: list[RawEntry]
    invalid: int = 0  # rows that could not even be read as entries
    total_pages: int | None = None  # OKX announcements


def _text(el: Any) -> str | None:
    if el is None:
        return None
    value = "".join(el.itertext())
    return value if value.strip() else None


def parse_feed(body: bytes) -> ParsedFeed:
    """RSS 2.0 or Atom 1.0 bytes -> entries. Forbidden XML constructs or another format: FeedFormatError."""
    try:
        root = SafeET.fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise FeedFormatError(f"forbidden XML construct ({type(exc).__name__})") from None
    except StdET.ParseError as exc:
        raise FeedFormatError(f"malformed XML ({exc.code if hasattr(exc, 'code') else 'parse error'})") from None
    if root.tag == "rss":
        channel = root.find("channel")
        if channel is None:
            raise FeedFormatError("RSS without a channel")
        return ParsedFeed([_rss_entry(item) for item in channel.findall("item")])
    if root.tag == f"{_ATOM}feed":
        return ParsedFeed([_atom_entry(entry) for entry in root.findall(f"{_ATOM}entry")])
    raise FeedFormatError(f"unsupported feed format (root element {root.tag[-40:]!r})")


def _rss_entry(item: Any) -> RawEntry:
    return RawEntry(title=_text(item.find("title")), link=_text(item.find("link")), guid=_text(item.find("guid")),
                    summary=_text(item.find("description")), published=_text(item.find("pubDate")),
                    categories=tuple(c for c in (_text(x) for x in item.findall("category")) if c))


def _atom_entry(entry: Any) -> RawEntry:
    link = None
    for candidate in entry.findall(f"{_ATOM}link"):
        if candidate.get("rel", "alternate") == "alternate" and candidate.get("href"):
            link = candidate.get("href")
            break
    summary = entry.find(f"{_ATOM}summary")
    if summary is None:
        summary = entry.find(f"{_ATOM}content")
    return RawEntry(title=_text(entry.find(f"{_ATOM}title")), link=link, guid=_text(entry.find(f"{_ATOM}id")),
                    summary=_text(summary), published=_text(entry.find(f"{_ATOM}published")),
                    updated=_text(entry.find(f"{_ATOM}updated")),
                    categories=tuple(c.get("term") for c in entry.findall(f"{_ATOM}category") if c.get("term")))


def _str(row: dict[str, Any], key: str) -> str | None:
    value = row.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_okx_announcements(page: dict[str, Any]) -> ParsedFeed:
    """One ``fetch_announcements`` page -> entries (title, url and pTime are required)."""
    entries, invalid = [], 0
    for row in page.get("details") or []:
        if not isinstance(row, dict) or not all(_str(row, k) for k in ("title", "url", "pTime")):
            invalid += 1
            continue
        entries.append(RawEntry(title=_str(row, "title"), link=_str(row, "url"), published=_str(row, "pTime"),
                                extra={"ann_type": _str(row, "annType"), "business_p_time": _str(row, "businessPTime")}))
    total = page.get("totalPage")
    return ParsedFeed(entries, invalid, int(total) if isinstance(total, str) and total.isdigit() else None)


_STATUS_FIELDS = ("title", "state", "begin", "end", "preOpenBegin", "href", "serviceType", "system", "scheDesc",
                  "maintType", "env")


def parse_okx_status(rows: list[dict[str, Any]]) -> ParsedFeed:
    """``fetch_system_status`` rows -> entries; only production events (env 1); title and begin are required."""
    entries, invalid = [], 0
    for row in rows:
        if not isinstance(row, dict) or not _str(row, "title") or not _str(row, "begin"):
            invalid += 1
            continue
        if _str(row, "env") not in (None, "1"):
            continue  # demo-trading maintenance is not about the market
        extra = {k: _str(row, k) for k in _STATUS_FIELDS}
        entries.append(RawEntry(title=_str(row, "title"), link=_str(row, "href"), extra=extra))
    return ParsedFeed(entries, invalid)
