"""Stage 8: feed fetching - conditional GET, status mapping, retries, Retry-After, size and type limits, redirects,
per-host rate limit and cancellation. httpx.MockTransport only: no network."""

import httpx
import pytest

from app.market_data.cancellation import (
    CancelToken,
    OperationCancelled,
    cancellation_scope,
)
from app.market_data.errors import FailureCategory as F
from app.news.fetch import FeedFetcher, FetchError
from tests.news_helpers import fixture_bytes

URL = "https://www.federalreserve.gov/feeds/press_all.xml"
RSS = {"content-type": "text/xml"}


def make(handler, *, max_bytes=2_000_000, per_minute=60, retries=2, clock=None):
    sleeps: list[float] = []
    calls: list[httpx.Request] = []

    def recording(request):
        calls.append(request)
        return handler(request)

    fetcher = FeedFetcher(user_agent="afa-news/1.0", timeout_seconds=5, max_bytes=max_bytes,
                          requests_per_minute_per_host=per_minute, max_retries=retries, jitter=0.0,
                          client=httpx.Client(transport=httpx.MockTransport(recording), follow_redirects=False),
                          sleep=sleeps.append, limiter_clock=clock or (lambda: 0.0))
    return fetcher, calls, sleeps


def test_200_returns_the_body_and_validators():
    body = fixture_bytes("news_fed_press_all.xml")
    fetcher, calls, _ = make(lambda r: httpx.Response(200, headers={**RSS, "ETag": 'W/"1"', "Last-Modified": "LM"},
                                                      content=body))
    res = fetcher.get(URL)
    assert (res.status, res.body, res.etag, res.last_modified, res.attempts) == (200, body, 'W/"1"', "LM", 1)
    assert calls[0].headers["User-Agent"] == "afa-news/1.0" and "if-none-match" not in calls[0].headers


def test_conditional_get_sends_validators_and_304_has_no_body():
    fetcher, calls, _ = make(lambda r: httpx.Response(304, headers={"ETag": 'W/"1"'}))
    res = fetcher.get(URL, etag='W/"1"', last_modified="Wed, 25 Nov 2026 20:00:15 GMT")
    assert res.not_modified and res.body is None
    assert calls[0].headers["If-None-Match"] == 'W/"1"'
    assert calls[0].headers["If-Modified-Since"] == "Wed, 25 Nov 2026 20:00:15 GMT"


@pytest.mark.parametrize("status,category", [(403, F.ACCESS_DENIED), (451, F.REGIONAL_RESTRICTION),
                                             (418, F.IP_BANNED), (404, F.HTTP_ERROR)])
def test_restrictions_and_client_errors_are_never_retried(status, category):
    fetcher, calls, sleeps = make(lambda r: httpx.Response(status))
    with pytest.raises(FetchError) as exc:
        fetcher.get(URL)
    assert exc.value.category is category and exc.value.http_status == status and len(calls) == 1 and sleeps == []


def test_a_short_retry_after_is_honoured_and_retried():
    answers = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, headers=RSS, content=b"<rss/>")]
    fetcher, calls, sleeps = make(lambda r: answers.pop(0))
    assert fetcher.get(URL).status == 200 and len(calls) == 2 and sleeps == [7.0]


def test_a_long_retry_after_is_reported_not_waited_for():
    fetcher, calls, sleeps = make(lambda r: httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(FetchError) as exc:
        fetcher.get(URL)
    assert exc.value.category is F.RATE_LIMITED and exc.value.retry_after == 3600 and len(calls) == 1 and sleeps == []


def test_server_errors_are_retried_with_backoff_then_reported():
    fetcher, calls, sleeps = make(lambda r: httpx.Response(503))
    with pytest.raises(FetchError) as exc:
        fetcher.get(URL)
    assert exc.value.category is F.SERVER_ERROR and exc.value.attempts == 3 and len(calls) == 3
    assert sleeps == [1.0, 2.0]  # exponential backoff, no jitter in tests
    answers = [httpx.Response(500), httpx.Response(200, headers=RSS, content=b"<rss/>")]
    fetcher, calls, _ = make(lambda r: answers.pop(0))
    assert fetcher.get(URL).attempts == 2


def test_timeouts_and_transport_errors_are_retried_and_reported_without_details():
    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    fetcher, calls, _ = make(timeout, retries=1)
    with pytest.raises(FetchError) as exc:
        fetcher.get(URL)
    assert exc.value.category is F.TIMEOUT and len(calls) == 2

    def refused(request):
        raise httpx.ConnectError("proxy at http://secret-host:3128 refused", request=request)

    fetcher, calls, _ = make(refused, retries=0)
    with pytest.raises(FetchError) as exc:
        fetcher.get(URL)
    assert exc.value.category is F.NETWORK and "secret-host" not in str(exc.value) and exc.value.detail == "ConnectError"


def test_an_oversized_body_is_refused_not_truncated():
    fetcher, calls, _ = make(lambda r: httpx.Response(200, headers=RSS, content=b"x" * 20_001), max_bytes=20_000)
    with pytest.raises(FetchError, match="larger than 20000 bytes") as exc:
        fetcher.get(URL)
    assert exc.value.category is F.MALFORMED_RESPONSE and len(calls) == 1


def test_a_non_xml_content_type_is_refused():
    fetcher, _, _ = make(lambda r: httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html/>"))
    with pytest.raises(FetchError, match="unexpected content type") as exc:
        fetcher.get(URL)
    assert exc.value.category is F.MALFORMED_RESPONSE


def test_redirects_are_not_followed():
    fetcher, calls, _ = make(lambda r: httpx.Response(301, headers={"Location": "https://elsewhere.example/feed"}))
    with pytest.raises(FetchError, match="redirect not followed") as exc:
        fetcher.get(URL)
    assert exc.value.http_status == 301 and len(calls) == 1 and calls[0].url.host == "www.federalreserve.gov"


def test_the_per_host_rate_limit_waits_and_hosts_are_independent():
    now = [0.0]
    fetcher, calls, sleeps = make(lambda r: httpx.Response(304), per_minute=2, clock=lambda: now[0])

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    fetcher._sleep = sleep
    for limiter in fetcher._limiters.values():
        limiter._sleep = sleep
    fetcher.get(URL)
    fetcher.get(URL)
    fetcher.get("https://www.cftc.gov/RSS/RSSGP/rssgp.xml")  # another host: its own budget
    assert sleeps == []
    fetcher._limiters[calls[0].url.host]._sleep = sleep
    fetcher.get(URL)  # third request to the same host within 60 s must wait
    assert len(sleeps) == 1 and 59 <= sleeps[0] <= 60


def test_a_cancelled_run_sends_nothing():
    fetcher, calls, _ = make(lambda r: httpx.Response(200, headers=RSS, content=b"<rss/>"))
    token = CancelToken()
    token.cancel("job_timeout")
    with cancellation_scope(token), pytest.raises(OperationCancelled):
        fetcher.get(URL)
    assert calls == []
