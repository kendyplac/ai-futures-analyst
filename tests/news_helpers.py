"""Shared helpers for the Stage 8 news tests: REAL recorded fixtures (tests/fixtures/news_*), fakes for the
network (no request ever leaves the process) and small builders for synthetic items."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.market_data.errors import ExchangeError
from app.news.fetch import FetchError, FetchResult
from app.news.normalize import normalize
from app.news.sources import SOURCES

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)  # after every recorded fixture item was published, in the past
FEED_FIXTURES = {
    "https://www.federalreserve.gov/feeds/press_all.xml": "news_fed_press_all.xml",
    "https://www.federalreserve.gov/feeds/press_monetary.xml": "news_fed_press_monetary.xml",
    "https://www.cftc.gov/RSS/RSSGP/rssgp.xml": "news_cftc_press_general.xml",
    "https://www.cftc.gov/RSS/RSSENF/rssenf.xml": "news_cftc_press_enforcement.xml",
}
STATUS_EVENT = {  # the documented OKX system-status row format (the live response at recording time was empty)
    "title": "Trading account system upgrade (in batches of accounts)", "state": "scheduled",
    "begin": "1795000000000", "end": "1795003600000", "href": "", "preOpenBegin": "", "scheDesc": "",
    "serviceType": "8", "maintType": "1", "env": "1", "system": "unified"}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str):
    return json.loads(fixture_bytes(name))


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{"news_enabled": True, **overrides})


class FakeFetcher:
    """Serves the recorded feeds; honours conditional GET; per-URL scripted failures or bodies."""

    def __init__(self, failures: dict | None = None, bodies: dict | None = None) -> None:
        self.failures = failures or {}  # url -> exception (or list of exceptions, consumed in order)
        self.bodies = bodies or {}  # url -> bytes
        self.calls: list[tuple[str, str | None, str | None]] = []

    def get(self, url, *, etag=None, last_modified=None):
        self.calls.append((url, etag, last_modified))
        failure = self.failures.get(url)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if failure is not None:
            raise failure
        if etag == f'W/"{url}"':
            return FetchResult(304, None, etag, last_modified, 1)
        body = self.bodies.get(url) or fixture_bytes(FEED_FIXTURES[url])
        return FetchResult(200, body, f'W/"{url}"', "Wed, 25 Nov 2026 20:00:15 GMT", 1)


class FakeOkx:
    def __init__(self, pages: list[dict] | None = None, status: list[dict] | None = None,
                 error: ExchangeError | None = None) -> None:
        page = fixture_json("news_okx_announcements_page1.json")["data"][0]
        self.pages = pages if pages is not None else [page]
        self.status = status if status is not None else fixture_json("news_okx_system_status.json")["data"]
        self.error = error
        self.calls: list[str] = []

    def fetch_announcements(self, *, page=1, ann_type=None):
        self.calls.append(f"announcements:{page}")
        if self.error is not None:
            raise self.error
        return self.pages[min(page, len(self.pages)) - 1]

    def fetch_system_status(self):
        self.calls.append("status")
        if self.error is not None:
            raise self.error
        return self.status


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> datetime:
        self.now += timedelta(**kw)
        return self.now


def item(source_id: str, title: str, *, link: str = "https://www.example.org/a", guid: str | None = None,
         summary: str = "", published: datetime | None = None, tags: dict | None = None):
    source = SOURCES[source_id]
    return normalize(source.id, source.identity, title=title, link=link, guid=guid or link, summary=summary,
                     published=published, updated=None, tags=tags or {}, summary_max_chars=500)


def server_error(status: int = 500) -> FetchError:
    from app.market_data.errors import FailureCategory

    category = FailureCategory.SERVER_ERROR if status >= 500 else FailureCategory.ACCESS_DENIED
    return FetchError(category, http_status=status)
