"""Normalisation and validation of feed entries (Stage 8). Pure: no I/O.

* Text: HTML is reduced to plain text (``html.parser``; script/style content dropped), character references
  are decoded, control and format characters (including bidirectional overrides) are removed, whitespace is
  collapsed and the length is capped (titles 500, summaries ``news_summary_max_chars``). Only short feed
  summaries are kept - article pages are never fetched.
* URLs: only absolute ``http`` / ``https`` URLs with a host, without credentials, whitespace or control
  characters and at most 2048 characters are accepted. The canonical form (https, lower-case host, default
  port, trailing slash and fragment removed, tracking parameters dropped, remaining query sorted) is used for
  comparison only; the URL as published is kept.
* Timestamps: RFC 822 (RSS), ISO 8601 (Atom) and epoch milliseconds (OKX). A timestamp without a timezone, out
  of the range 2000..2100 or unparsable is treated as MISSING (never guessed).
* Effective time: the source's publication time, but never later than when this bot first saw the item; a
  missing time or one more than ``CLOCK_SKEW`` after first sight ("future") gives first sight instead.
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TITLE_MAX_CHARS = 500
URL_MAX_CHARS = 2048
ID_MAX_CHARS = 255
CLOCK_SKEW = timedelta(minutes=5)
_MIN_TIME = datetime(2000, 1, 1, tzinfo=UTC)
_MAX_TIME = datetime(2100, 1, 1, tzinfo=UTC)
_TRACKING = frozenset({"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "igshid", "ref_src", "_hsenc", "_hsmi"})
_WS = re.compile(r"\s+")


class InvalidEntry(ValueError):
    """An entry that cannot be stored (the reason is counted per source, the entry is skipped)."""


@dataclass(frozen=True, slots=True)
class NormalizedItem:
    source: str
    source_item_id: str
    url: str
    canonical_url: str
    url_hash: str
    title: str
    summary: str
    content_hash: str
    title_fingerprint: str
    published_at: datetime | None
    source_updated_at: datetime | None
    source_tags: dict[str, Any] = field(default_factory=dict)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def clean_text(raw: str | None, max_chars: int) -> str:
    """Plain, single-line text of at most ``max_chars`` characters ("" for nothing)."""
    if not raw:
        return ""
    parser = _TextExtractor()
    parser.feed(raw)
    parser.close()
    text = "".join(parser.parts)
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in text)
    text = _WS.sub(" ", text).strip()
    if len(text) > max_chars:
        cut = text[: max_chars - 1]
        text = (cut.rsplit(" ", 1)[0] if " " in cut[max_chars // 2:] else cut).rstrip() + "…"
    return text


def safe_url(raw: str | None) -> str | None:
    """The URL if it is an absolute http(s) URL that is safe to store and show, else None."""
    if not raw:
        return None
    url = raw.strip()
    if not url or len(url) > URL_MAX_CHARS or any(unicodedata.category(ch)[0] in "CZ" for ch in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return None
    return url


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    netloc = host if parts.port in (None, 80, 443) else f"{host}:{parts.port}"
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if not k.lower().startswith("utm_") and k.lower() not in _TRACKING)
    return urlunsplit(("https", netloc, path, urlencode(query), ""))


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def title_tokens(title: str) -> list[str]:
    text = unicodedata.normalize("NFKC", title).lower()
    return re.findall(r"[0-9a-z]+", text)


def title_fingerprint(title: str) -> str:
    """Hash of the normalised title words (case, punctuation and spacing ignored)."""
    return sha256(" ".join(title_tokens(title)))


def _in_range(value: datetime) -> datetime | None:
    if value.tzinfo is None or value.utcoffset() is None:
        return None  # no timezone: never guessed
    value = value.astimezone(UTC)
    return value if _MIN_TIME <= value < _MAX_TIME else None


def parse_timestamp(raw: str | None) -> datetime | None:
    """RFC 822 or ISO 8601 with a timezone -> aware UTC datetime; anything else -> None."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        value = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        value = None
    if value is None:
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
    return _in_range(value)


def parse_epoch_ms(raw: Any) -> datetime | None:
    if isinstance(raw, bool) or raw is None:
        return None
    text = str(raw).strip()
    if not text.isdigit() or len(text) > 15:
        return None
    return _in_range(datetime.fromtimestamp(int(text) / 1000, UTC))


def effective_time(published: datetime | None, first_seen: datetime) -> tuple[datetime, str]:
    """(time used for windows and freshness, timestamp_quality) - never later than first sight."""
    if published is None:
        return first_seen, "missing"
    if published > first_seen + CLOCK_SKEW:
        return first_seen, "future"
    return min(published, first_seen), "source"


def _bounded_id(value: str) -> str:
    return value if len(value) <= ID_MAX_CHARS else "sha256:" + sha256(value)


def item_id(identity: str, *, guid: str | None, link: str | None, published: datetime | None,
            extra: dict[str, Any]) -> str:
    """The stable id of an entry within its source (see sources.py, ``identity``)."""
    if identity == "okx_status":
        parts = [str(extra.get(k) or "") for k in ("system", "serviceType", "begin")]
        if not parts[2]:
            raise InvalidEntry("maintenance event without a begin time")
        return _bounded_id("|".join(parts))
    if identity == "url":
        if not link:
            raise InvalidEntry("no url")
        return _bounded_id(link)
    base = (guid or "").strip() or link
    if not base:
        raise InvalidEntry("no guid and no link")
    return _bounded_id(base)


def normalize(source_id: str, identity: str, *, title: str | None, link: str | None, guid: str | None,
              summary: str | None, published: datetime | None, updated: datetime | None,
              tags: dict[str, Any], summary_max_chars: int) -> NormalizedItem:
    clean_title = clean_text(title, TITLE_MAX_CHARS)
    if not clean_title:
        raise InvalidEntry("no title")
    url = safe_url(link)
    if url is None:
        raise InvalidEntry("missing or unsafe url")
    clean_summary = clean_text(summary, summary_max_chars)
    if clean_summary == clean_title:
        clean_summary = ""  # feeds that repeat the headline as the summary carry no extra text
    sid = item_id(identity, guid=guid, link=url, published=published, extra=tags)
    canon = canonical_url(url)
    return NormalizedItem(source_id, sid, url, canon, sha256(canon), clean_title, clean_summary,
                          sha256(clean_title + "\x1f" + clean_summary), title_fingerprint(clean_title),
                          published, updated, dict(tags))
