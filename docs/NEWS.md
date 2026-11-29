# News intelligence (Stage 8)

News from a small set of **official, keyless sources**, stored with its history and analysed by
**deterministic rules** (no LLM, no AI classification, no paid service). Every category, symbol, score
and direction names its basis. Nothing here is a trading signal or a price prediction; a direction is the
conventional association of an event type with the named asset, and `unknown` is the default.

```bash
alembic upgrade head                                   # migration 0006 creates the news tables
export AFA_NEWS_ENABLED=true                           # collection is off by default
python -m app.news fetch                               # every approved source once
python -m app.news fetch --sources okx_announcements   # one source
python -m app.news sources                             # sources, terms, collection state, health
python -m app.news list --symbol BTC --hours 24        # news known now, as GET /news/items
python -m app.news summary                             # market-wide summary (last 24 h)
python -m app.news summary --symbol BTC-USDT-SWAP      # 1h / 4h / 24h summary of one instrument
python -m app.news analyze --since 2026-11-01T00:00:00Z
curl 'http://127.0.0.1:8000/news/items?symbol=BTC&hours=24'
curl 'http://127.0.0.1:8000/news/instrument/okx/BTC-USDT-SWAP/summary?as_of=2026-11-29T18:00:00Z'
```

## Sources

Only sources whose **access and terms were verified** (2026-11-29) are collected:

| id | Source | Publisher | Credibility | Poll floor | Terms / evidence |
|---|---|---|---|---|---|
| `okx_announcements` | `GET https://www.okx.com/api/v5/support/announcements` (20 per page, newest first) | OKX | 95 | 300 s | OKX public API v5, documented: 5 requests per 2 s per IP; keyless results "restricted based on your request IP" |
| `okx_system_status` | `GET https://www.okx.com/api/v5/system/status` (scheduled / ongoing / pre-open maintenance) | OKX | 95 | 300 s | OKX public API v5, documented: 1 request per 5 s |
| `fed_press_all` | `https://www.federalreserve.gov/feeds/press_all.xml` (RSS) | Federal Reserve | 95 | 600 s | "information on Board's website is in the public domain and may be copied and distributed without permission" |
| `fed_press_monetary` | `https://www.federalreserve.gov/feeds/press_monetary.xml` (RSS) | Federal Reserve | 95 | 600 s | as above |
| `cftc_press_general` | `https://www.cftc.gov/RSS/RSSGP/rssgp.xml` (RSS) | CFTC | 95 | 1800 s | "Government information at the CFTC website is in the public domain"; acknowledgement requested (every item carries its `attribution`); feed cache max-age 1800 s |
| `cftc_press_enforcement` | `https://www.cftc.gov/RSS/RSSENF/rssenf.xml` (RSS) | CFTC | 95 | 1800 s | as above |

Credibility 95 = "official primary source (the publisher announces its own decisions)". `robots.txt` allows
the feed paths on every host that serves one (the Fed has none).

**Not collected**, and why:

| Source | Reason |
|---|---|
| Cointelegraph | Its terms prohibit "automated scraping, or creation of independent content pipelines" without written authorization, and any AI use |
| Decrypt | Its terms (which cover its RSS feeds) allow noncommercial use only |
| CoinDesk, The Block | The feeds answered, but their terms pages could not be read by an automated client (429 / 403): not verified |
| Ethereum Foundation blog, Bitcoin Core | No verified content licence ("All rights reserved" / none found) |
| SEC press releases | SEC.gov's access policy needs a declared, contact-bearing User-Agent; none is configured |
| BLS | 403 "Access Denied" to automated clients |
| Bitcoin Magazine | Redirects to plain HTTP and was unreachable |
| Binance | No verified keyless announcement endpoint; Binance REST is region-blocked from the build environment |

**Limitations of the sources.** There is no general crypto-media coverage. OKX announcements are filtered by
the collector's IP: from the build environment OKX served its US/AUS set (4 announcement types, about 140
items); another region sees other announcements. OKX documents that `pTime` "may be delayed around 5 minutes".
The CFTC feeds carry headlines only (empty descriptions). Article pages are **never** fetched and article text
is never stored - only titles, short feed summaries (at most 500 characters), URLs and provenance.

## Collection

`python -m app.news fetch` runs once; `run --interval 600 [--duration S]` repeats in the foreground under a
single-instance lock (a PostgreSQL advisory lock; in-process on SQLite) until the duration elapses or Ctrl+C /
SIGTERM. Nothing is scheduled. Both need `AFA_NEWS_ENABLED=true`.

Per source, in isolation (a failing source never stops the others):

* skipped while **backed off**, or if polled less than its minimum interval ago (max(poll floor,
  `AFA_NEWS_MIN_POLL_SECONDS`));
* **RSS**: conditional GET with the stored `ETag` / `Last-Modified` (`If-None-Match` / `If-Modified-Since`);
  304 = unchanged. All four feeds were verified to answer 304;
* **OKX announcements**: up to `AFA_NEWS_OKX_ANNOUNCEMENT_MAX_PAGES` pages, stopping at the first page that
  holds an already-known item, paced at most 1 request per 2 s. **OKX status**: one request; production
  events only (`env` 1);
* entries are parsed, normalised and validated (invalid ones are counted by reason, never stored), capped at
  `AFA_NEWS_MAX_ITEMS_PER_SOURCE`, stored, and every new revision is analysed immediately.

HTTP rules (`app/news/fetch.py`, reusing the market-data limiter, failure categories and cancellation):

* generic User-Agent `afa-news/1.0` (no personal or contact data; an e-mail address is refused by the settings);
* timeout `AFA_NEWS_REQUEST_TIMEOUT_SECONDS`; a body larger than `AFA_NEWS_MAX_RESPONSE_BYTES` is refused, never
  truncated; a non-XML content type (e.g. an HTML error page) is refused; **redirects are not followed**;
* per-host rate limit `AFA_NEWS_REQUESTS_PER_MINUTE_PER_HOST`;
* retries (`AFA_NEWS_MAX_RETRIES`, exponential backoff 1 s, 2 s, ... capped at 30 s) only for timeouts, network
  errors, 5xx and a 429 whose `Retry-After` is at most 30 s; 403, 418, 451 and other 4xx are **never** retried or
  worked around;
* XML is parsed with `defusedxml` with DTDs, entity declarations and external references forbidden.

A failed source is reported with its category (`access_denied`, `rate_limited`, `regional_restriction`,
`server_error`, `timeout`, `network`, `malformed_response`, `http_error`) and HTTP status. After
`AFA_NEWS_MAX_CONSECUTIVE_FAILURES` failures in a row it is backed off for `AFA_NEWS_FAILURE_BACKOFF_SECONDS`; a
longer `Retry-After` backs it off for that long at once. The run has a request budget
(`AFA_NEWS_REQUEST_BUDGET_PER_RUN`; sources after it are `not_attempted`) and a job timeout
(`AFA_NEWS_JOB_TIMEOUT_SECONDS`, honoured by every request and retry sleep). A database error stops the run.

## Storage (migration 0006)

| Table | Content |
|---|---|
| `news_items` | one row per (`source`, `source_item_id`): publisher, URL, canonical URL + hash, title fingerprint, story, `published_at` (the source's claim), `effective_at`, `timestamp_quality`, `first_seen_at`, `last_seen_at`, current revision, source tags (OKX announcement type, publisher categories, maintenance fields) |
| `news_item_revisions` | every version of title and summary with `seen_at` and a content hash; analysis status (`pending` / `done` / `failed`) |
| `news_stories` | groups of items reporting one release |
| `news_analyses` | one analysis per (revision, rules version), with `analyzed_at`, category and basis, scores, evidence, explanation |
| `news_item_symbols` | the currencies an analysis names: match type, location, relevance, confidence, direction and its basis |
| `news_source_state` | per source: last attempt / success, status, HTTP status, last error, consecutive failures, back-off, ETag, Last-Modified |

The migration only creates tables; it matches the models exactly on SQLite and PostgreSQL (tested). Retention:
everything is kept (`AFA_NEWS_RETENTION_DAYS` is reserved; only 0 is accepted).

**Identity.** RSS items are identified by their guid (verified: one unique guid per release, equal to its URL;
a release in both Fed feeds has the same guid in both). OKX announcements by their URL (there is no id field).
OKX maintenance events by system + service type + begin time.

**Revisions.** A changed title or summary of a known item adds a revision; nothing is overwritten. An unchanged
item only updates `last_seen_at`. The publication time and the story are fixed at first sight.

**Stories (deduplication across sources).** A new item joins an existing story only if its normalised title is
identical, the story started within `AFA_NEWS_STORY_WINDOW_HOURS` of it, AND either another publisher reported it
or the same publisher used the same canonical URL (e.g. one Fed release listed in both Fed feeds). Otherwise it
starts its own story: an identical generic title alone, or a shared URL with a different title, never merges.
Corroboration counts other **publishers**, not other feeds of the same publisher.

## Knowledge time and `as_of`

News sources cannot be verified to have published at their stated time, so knowledge time is when **this bot**
saw something: an item is known from `first_seen_at`, a revision from its `seen_at`, an analysis from its
`analyzed_at`, and story corroboration only from items first seen by `as_of`. A read at `as_of` returns the
latest revision and the newest analysis known by then; later collection or re-analysis never changes the answer
for an earlier `as_of` (tested). An item published before `as_of` but first collected after it is not shown for
that `as_of`.

`published_at` is kept as the source's claim. `effective_at` (used for time windows and freshness) is
`published_at`, but never later than `first_seen_at`; a missing or unparsable time, a time without a timezone, or
one more than 5 minutes after first sight gives `first_seen_at` (`timestamp_quality` `missing` / `future`).
OKX maintenance events have no publication time (`missing`). An item can be visible a moment before its
analysis exists (`analysis: null`).

## Analysis (rules version `news-rules-1`)

**Category** (first that applies, with its strength): the OKX announcement type (95: new listings -> `listing`,
delistings -> `delisting`, API / trading updates -> `exchange_operations`), the feed's own scope (90: Fed monetary
policy -> `macro_policy`, CFTC enforcement -> `regulation_enforcement`, OKX status -> `exchange_operations`), the
publisher's category tag (85: Fed "Monetary Policy", "Enforcement Actions", ...), keyword rules in the title (90 for
two or more terms, 70 for one) or only in the summary (55), otherwise `other` (30). Categories: `listing`,
`delisting`, `exchange_operations`, `security_incident`, `regulation_enforcement`, `regulation_policy`,
`etf_institutional`, `macro_policy`, `stablecoin`, `protocol_network`, `market_commentary`, `other`.

**Symbols**: `instrument` (`BTC-USDT-SWAP`, `GRVT/USD`; strength 95), `cashtag` (`$SOL`, 95), `exchange_ticker`
(an upper-case ticker in the title of an OKX listing or delisting, 90), `name` ("bitcoin", 85; the longest name
wins: "bitcoin cash" is BCH), `ticker` (a bare upper-case ticker from a small fixed list, 70). **Ambiguous
tickers** (OP, LINK, NEAR, ONE, GAS, AI, ...) are never matched bare - only as a cashtag, an instrument or an OKX
listing ticker. Lower-case tickers are not matched. Relevance: title 100 (bare ticker 80), summary 50.

**Scores (0-100)**, stored per analysis unless time-dependent:

| Score | Rule |
|---|---|
| credibility | the source's static value (95 for every approved source) |
| impact | round(base(category) x credibility / 100) + 10 per other publisher in the story (max +20, from items known at `as_of`); bases: security incident 85, delisting 80, enforcement 75, macro 70, ETF 70, listing 65, regulation policy / stablecoin 55, operations 50, protocol 45, other 20, commentary 15 |
| confidence | item: round(rule strength x credibility / 100); per symbol additionally x match strength / 100 |
| relevance | item: strongest symbol relevance; without symbols the market-wide relevance (macro 40, OKX operations 50, crypto-related regulation 60), else 15 for regulator items and 5 otherwise. For one currency: the direct match, or for a market-wide item its market relevance (BTC / ETH) or 60 % of it (others) |
| freshness | round(100 x 0.5 ^ (age / half-life)) at `as_of`; half-life 6 h (operations, commentary), 48 h (regulation), 24 h (other); `stale` after 7 days |
| attention | round(relevance x impact x confidence x freshness / 100^3) - for sorting only |

Every response shows the components (`scores.components`) and the evidence (`analysis.evidence`: the fact or
the matched rule terms).

**Direction** (per symbol named in the title; `unknown` otherwise):

| Rule | Direction |
|---|---|
| listing category and a listing phrase ("to list", "will launch", ...) | `bullish` |
| delisting category and a delisting phrase, or a security incident ("hacked", "exploited", "drained") | `bearish` |
| an exchange-traded product approval / rejection phrase | `bullish` / `bearish` |
| both a listing and a delisting phrase, or an approval and a rejection phrase | `mixed` |
| an exchange operational notice | `neutral` |
| everything else - macro, regulation, commentary, a listing type without a listing phrase (e.g. a token migration), a market-wide association | `unknown` |

Adjectives ("surges", "crashes", "strong", "bullish") never set a direction. Every non-`unknown` direction
carries `direction_basis` (the rule, the named asset, the source) and the statement "Event association only - not
a price prediction or a trading signal"; its confidence is at most 70. A changed rule set gets a new rules
version; `python -m app.news analyze` adds analyses under the current version (older ones stay, and a read at an
earlier `as_of` keeps using what existed then).

## API

All `GET`, read-only, `/news`. Errors use the derivatives envelope `{"error": {"category", "message"}}`: 422
`invalid_parameter` / `invalid_symbol` / `invalid_as_of`, 404 `not_found` (an item not known at `as_of`), 503
`database_not_configured` / `database_error`; values outside a fixed list or a bound get FastAPI's own 422.

| Route | Parameters (default) |
|---|---|
| `/news/items` | `symbol` (currency `BTC` or instrument `BTC-USDT-SWAP`); `include_market_wide` (true); `hours` (24, 1..2160) or `start` (ISO with timezone, at most 90 days before `as_of`); `category`, `direction`, `source` (comma-separated); `min_relevance`, `min_impact`, `min_confidence` (0..100); `sort` (`newest` / `attention`); `limit` (50, 1..200); `offset` (0, 0..10000); `as_of` (now) |
| `/news/items/{item_id}` | `as_of`: the item with its revisions known at `as_of` and its story members |
| `/news/instrument/{exchange}/{symbol}` | `exchange` = `okx`, `symbol` an OKX USDT perpetual; the `/news/items` filters except `symbol` |
| `/news/instrument/{exchange}/{symbol}/summary` | `as_of`: per window 1h / 4h / 24h - items, direct / market-wide, by category, directions, max impact, top 5 |
| `/news/summary` | `hours` (24, 1..168), `as_of`: counts by category and source, currencies with their directions, top 10 |
| `/news/sources` | the registry with terms and attribution, current collection state and health (`OK` = last success within 3 minimum poll intervals, `STALE`, `FAILING`, `BACKED_OFF`, `NO_DATA`, `DISABLED`) |

List responses: `{as_of, window, filters, sort, offset, limit, count, total_matching, next_offset, items,
attribution, meaning, limitations}`. Sorting is deterministic (`newest`: effective time, then id; `attention`:
attention, then newest). With a fixed `as_of` paging by `offset` is stable, because nothing seen later can
appear; pass the returned `as_of` when paging without one. An item: `{id, story_id, source{id, publisher, name,
credibility, attribution}, title, summary, url, published_at, effective_at, timestamp_quality, first_seen_at,
revision, revisions_known, revision_seen_at, source_tags, age_seconds, stale, analysis{rules_version, analyzed_at,
category, category_basis, rule_strength, market_wide, market_relevance, evidence, explanation, symbols[...]},
association (with a symbol), scores{relevance, impact, confidence, freshness, attention, components},
corroborating_publishers}`.

## CLI

| Command | Does |
|---|---|
| `fetch [--sources a,b]` | one collection run; JSON report per source |
| `run --interval 600 [--duration S] [--sources a,b]` | foreground loop, single instance; JSON summary at the end |
| `sources` | `/news/sources` JSON |
| `list [--symbol] [--direct-only] [--hours 24 \| --start ISO] [--category] [--direction] [--source] [--min-relevance] [--min-impact] [--min-confidence] [--sort] [--rows 20] [--offset 0] [--as-of ISO]` | `/news/items` JSON |
| `summary [--symbol X] [--hours 24] [--as-of ISO]` | `/news/summary` or `/news/instrument/okx/{X}/summary` JSON |
| `analyze [--since ISO]` | analyses stored revisions that lack one under the current rules |

Exit codes: 0 ok; 1 a source failed (`fetch` / `run`) or another collector holds the lock; 2 invalid arguments or
`AFA_DATABASE_URL` not set; 3 collection disabled. Only `fetch` and `run` make network requests.

## Configuration (`AFA_NEWS_*`)

| Variable | Default | Meaning |
|---|---|---|
| `ENABLED` | false | gates collection only (`fetch`, `run`); reads always work |
| `SOURCES` | all six | ids from the table above |
| `USER_AGENT` | `afa-news/1.0` | 1..120 printable characters, no e-mail address |
| `REQUEST_TIMEOUT_SECONDS` | 10 | 1..60 |
| `MAX_RESPONSE_BYTES` | 2000000 | 10000..20000000 |
| `MAX_ITEMS_PER_SOURCE` | 200 | 1..1000 per response |
| `REQUESTS_PER_MINUTE_PER_HOST` | 6 | 1..60 (feeds) |
| `MIN_POLL_SECONDS` | 300 | 60..86400; a source's floor may be higher |
| `MAX_RETRIES` | 2 | 0..5 |
| `REQUEST_BUDGET_PER_RUN` | 30 | 1..500 |
| `JOB_TIMEOUT_SECONDS` | 300 | 10..3600 |
| `MAX_CONSECUTIVE_FAILURES` | 3 | 1..100, then back-off |
| `FAILURE_BACKOFF_SECONDS` | 1800 | 60..86400 |
| `OKX_ANNOUNCEMENT_MAX_PAGES` | 2 | 1..10 |
| `STORY_WINDOW_HOURS` | 48 | 1..168 |
| `SUMMARY_MAX_CHARS` | 500 | 50..2000 |
| `MAX_QUERY_ITEMS` | 20000 | rows one read may examine |
| `RETENTION_DAYS` | 0 | reserved; only 0 |

## Failure modes

| Situation | Behaviour |
|---|---|
| a source returns 403 / 451 / 418 | reported (`access_denied` / `regional_restriction` / `ip_banned`), not retried; the other sources continue |
| 429 | retried if `Retry-After` <= 30 s, otherwise reported and the source backed off for that long |
| 5xx, timeout, network error | retried with backoff, then reported; back-off after repeated failures |
| oversized, non-XML, malformed or forbidden XML | `malformed_response`; nothing from it is stored |
| a redirect | `http_error` "redirect not followed" |
| an entry without title, with an unsafe URL or without an id | counted under `invalid`, skipped |
| an analysis raises | the item is stored, its revision marked `failed`; `analyze` retries it |
| budget or job timeout reached | remaining sources `not_attempted` / run `stopped` |
| no database / missing tables | CLI exit 2 / API 503 |

## Integration with the derivatives analytics

News is an **independent** component with its own router, tables and settings; the Stage 7.5 derivatives routes,
the overview contract (`OVERVIEW_KEYS`, its five components) and all analytics are unchanged. A client can
request `/derivatives/overview/okx/{symbol}?as_of=T` and `/news/instrument/okx/{symbol}/summary?as_of=T` for the
same instant (the same `as_of` rules). News is not part of any signal.

## Limitations

* Coverage is limited to official exchange and regulator releases; general crypto news is not collected.
* OKX announcements depend on the collector's IP region.
* Items exist only for periods in which the collector ran; `as_of` reflects this bot's first sight.
* Keyword and symbol rules miss context, sarcasm and nuance; non-English text is not handled specially.
* Scores are heuristics for sorting and filtering, not probabilities.
* Story grouping is conservative (identical normalised titles only); differently worded reports of one event
  stay separate.

**Live check (2026-11-29, temporary SQLite, the six approved sources).** `alembic upgrade head`, then
`python -m app.news fetch`: every source `ok` in 7 requests (OKX announcements 2 pages / 40 items, OKX system
status 0 events, Fed 20 + 15, CFTC 10 + 10), 95 items stored and analysed, none invalid. Within 90 days 55
items were visible; the OKX delisting of DORA, ICX, STORJ, ZEUS and ELF was `bearish` for each named ticker by
the delisting rule, the VELODROME "crypto migration" notice stayed `unknown`, the order-book consolidation
notice was `neutral` for USDC, and none of the 48 Fed / CFTC items named a currency (no direction). The newest
OKX announcement served to the build environment was from
2026-10-23 (the US/AUS set). `list` and `summary --symbol` printed exactly the JSON of the running API for the
same `as_of`; `/derivatives/overview` kept its 10 keys. A second `fetch` three minutes later sent no request
(every source `skipped_poll_interval`). A third, ten minutes after the first, sent 4 requests: both Fed feeds
answered 304 to the conditional GET, OKX announcements stopped after page 1 (all 20 already known, unchanged),
OKX status had no events, and both CFTC feeds were still within their 1800 s floor. The six Fed releases listed
in both Fed feeds formed one story each (95 items, 89 stories).
