"""Shared helpers for the Stage 9 macro tests: REAL recorded fixtures (tests/fixtures/macro_*), a fake fetcher
(no request ever leaves the process) and builders for synthetic calendar responses."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.macro.sources import SOURCES
from app.news.fetch import FetchError, FetchResult

FIXTURES = Path(__file__).parent / "fixtures"
# after the recording, before the wall clock (the API refuses a future as_of); the fixture's FOMC meeting of
# 2026-12-09 is still in the future at T0
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
CAL_URL = SOURCES["fed_calendar"].url
RATES_URL = SOURCES["fed_rate_decisions"].url
FIXTURE_FILES = {CAL_URL: "macro_fed_calendar_2026.json", RATES_URL: "macro_fed_openmarket.htm"}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{"macro_enabled": True, **overrides})


def calendar_body(rows: list[dict]) -> bytes:
    """A calendar response in the source's format (UTF-8 with a byte-order mark)."""
    return b"\xef\xbb\xbf" + json.dumps({"events": rows, "announcement": []}).encode()


def row(title: str, month: str, days: str, at: str = "2:00 p.m.", *, kind: str = "Stat", description: str = "",
        location: str = "") -> dict:
    return {"title": title, "month": month, "days": days, "time": at, "type": kind, "description": description,
            "location": location, "live": "", "link": ""}


def openmarket_body(rows_by_year: dict[int, list[tuple[str, str, str, str]]]) -> bytes:
    """A rate page in the source's layout: per year an <h4> and a table Date | Increase | Decrease | Level."""
    parts = ["<html><body>"]
    for year, rows in rows_by_year.items():
        parts.append(f"<h4>{year}</h4><table><tr><th>Date</th><th>Increase</th><th>Decrease</th><th>Level (%)</th></tr>")
        parts.extend(f"<tr><td>{d}</td><td>{i}</td><td>{dec}</td><td>{lvl}</td></tr>" for d, i, dec, lvl in rows)
        parts.append("</table>")
    parts.append("</body></html>")
    return "".join(parts).encode()


class FakeFetcher:
    """Serves the recorded responses; honours conditional GET; per-URL scripted failures or bodies."""

    def __init__(self, failures: dict | None = None, bodies: dict | None = None) -> None:
        self.failures = failures or {}  # url -> exception (or list of exceptions, consumed in order)
        self.bodies = bodies or {}  # url -> bytes
        self.calls: list[tuple[str, str | None, str | None, tuple[str, ...]]] = []

    def get(self, url, *, etag=None, last_modified=None, content_types=()):
        self.calls.append((url, etag, last_modified, tuple(content_types)))
        failure = self.failures.get(url)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if failure is not None:
            raise failure
        body = self.bodies.get(url) or fixture_bytes(FIXTURE_FILES[url])
        tag = f'"{hash(body)}"'
        if etag == tag:
            return FetchResult(304, None, tag, last_modified, 1)
        return FetchResult(200, body, tag, "Sun, 29 Nov 2026 11:00:00 GMT", 1)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> datetime:
        self.now += timedelta(**kw)
        return self.now


def fetch_error(category, status: int | None = None, retry_after: float | None = None) -> FetchError:
    return FetchError(category, http_status=status, retry_after=retry_after)
