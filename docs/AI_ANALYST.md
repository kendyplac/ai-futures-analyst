# AI analyst (Stage 10)

A language model (Claude, through the official Anthropic SDK) **classifies news** and **writes descriptive
commentary** on an instrument. Every output is schema-validated, checked by a content guard and against its own
inputs, stored with the exact request that produced it, and bounded by hard cost limits. The analyst has **no
trading authority**: nothing here can place, size or recommend a trade, there is no field for one, and a text that
contains one is rejected. Outputs are context for a human - not signals, forecasts or probabilities.

```bash
alembic upgrade head                                   # migration 0008 creates the AI tables
python -m app.ai_analyst status                        # configuration, budget use, credentials (names only)
python -m app.ai_analyst classify-news --dry-run       # the exact requests, nothing sent (no flag, no key needed)
python -m app.ai_analyst commentary --symbol BTC-USDT-SWAP --dry-run   # the inputs and the request
export AFA_AI_ENABLED=true AFA_AI_API_KEY=...          # model requests are off by default
python -m app.ai_analyst classify-news --limit 10      # classify recent news (within the cost limits)
python -m app.ai_analyst commentary --symbol BTC-USDT-SWAP
python -m app.ai_analyst classifications --agreement disagree   # where the model and the Stage 8 rules differ
curl 'http://127.0.0.1:8000/ai/commentary/okx/BTC-USDT-SWAP'
curl 'http://127.0.0.1:8000/ai/runs?hours=24'
```

## Scope (ROADMAP row 10)

"LLM news classification and commentary with schema-validated output; cost limits; no trading authority." Two jobs,
both manual (CLI), nothing scheduled:

| Job | Input | Output |
|---|---|---|
| `classify-news` | the current revision of recent Stage 8 news items (title + short feed summary, source, times) | category (the Stage 8 vocabulary), importance, market-wide flag, the assets the text names (each with the exact words that name it), a one-sentence summary, the model's qualitative confidence |
| `commentary` | one OKX USDT perpetual at one `as_of`: the Stage 7.5 derivatives overview, the Stage 8 news summary of its currency and the Stage 9 macro risk, each computed by its own view at that `as_of` | headline, summary, observations (each about one input component, with the paths of the input values it relies on), event risks, data gaps, qualitative confidence |

**Decisions** (where the roadmap leaves room, the safest consistent choice):
* *Provider:* Claude via the official `anthropic` Python SDK (the only new dependency), model `claude-opus-5-5` by
  default (configurable). Structured outputs (`output_config.format`, JSON schema), `effort` `low` for
  classification and `medium` for commentary, thinking at the model default (adaptive), the stable instructions in a
  cached system block.
* *No directions from the model:* news directions stay with the deterministic Stage 8 rules (`unknown` by default);
  the classification schema has no direction field. The model's output is shown next to the rule analysis instead
  (`agreement`).
* *No Stage 5 technical analysis in the commentary:* its engine has no `as_of` (it always reads the latest candles),
  so it cannot be used without look-ahead; price context comes from the point-in-time price component of the
  Stage 7.5 overview.
* *Generation only from the CLI:* the API is read-only; model requests cost money and are made deliberately.
* *Refusal fallback on:* the request opts into the server-side fallback (beta `server-side-fallback-2026-07-01`,
  `fallbacks: "default"`); if the requested model declines, the API re-runs the request on a fallback model. The
  served model is recorded and priced. Disable with `AFA_AI_REFUSAL_FALLBACK=false`.

## Request path

Every request: **build** (versioned prompt, deterministic JSON input with sorted keys, SHA-256 input hash) ->
**admit** (cost limits below) -> **send** (`llm.py`) -> **schema** (provider JSON schema, then Pydantic: enums,
lengths, counts, no extra fields) -> **content guard** -> **evidence checks** -> **store** the run and, if valid,
the output in one transaction. Statuses of a run: `ok`, `invalid_output` (not JSON / schema / no supported
observation), `rejected` (content guard), `refused` (`stop_reason: refusal`, with its category), `truncated`
(`max_tokens`), `api_error` (mapped: `bad_request`, `authentication_error`, `billing_error`, `permission_error`,
`not_found`, `rate_limited`, `server_error`, `timeout`, `connection_error`, ...). A failing item never stops the
other items; errors that would repeat for every request (`credentials_missing`, `authentication_error`,
`permission_error`, `not_found`, `billing_error`) stop the job. A request that never reached the provider
(no credentials) is not recorded as a run. The API key is never logged, returned or stored.

**Content guard** (`guard.py`) - one violation rejects the WHOLE output (removing a sentence could leave a
misleading remainder): trade instructions (buy / sell / go long / go short, opening, closing or sizing positions,
entries, stops, targets, take-profit, leverage, "buy signal", "strong sell"), price predictions ("will rise", "is
expected to rally", "likely to drop", "bearish reversal") and probability claims ("70% chance", "probability of",
"odds of"). Descriptive language stays allowed ("long/short ratio", "long liquidations", "selling pressure",
"open interest rose 4%", "OKX will delist ...").

**Evidence checks** (`validate.py`): a news asset survives only if its evidence is words copied from the title or
summary and the asset is named in them (ticker as a word, cashtag, instrument id, or a Stage 8 unambiguous name such
as "bitcoin"); otherwise it is dropped and recorded (status `partial`). A commentary observation survives only if
every evidence path exists in the input snapshot, under the component the observation names, and that component was
available; if none survives, the output is rejected (`invalid_output`). Numbers in free text are not machine-checked;
paths and quotes are.

**Not masked:** missing inputs stay `null`; a derivatives horizon that is not `OK` stays with its status; the tool
lists data gaps deterministically (`system_data_gaps`: components in error, horizons not OK, calendar coverage not OK)
next to the model's own `data_gaps`. If no input carries information (no OK horizon, no news item, no covered
calendar), no request is sent (`insufficient_data`).

## Cost limits

A request is admitted only if it fits ALL of:

| Limit | Setting (default) | Rule |
|---|---|---|
| requests per run | `AFA_AI_MAX_REQUESTS_PER_RUN` (20) | counted per job |
| input size | `AFA_AI_MAX_INPUT_CHARS` (60000) | a larger input is refused, never truncated |
| tokens per 24 h | `AFA_AI_DAILY_TOKEN_BUDGET` (2000000) | tokens used (from the stored runs) + this request's worst case <= budget |
| estimated cost per 24 h | `AFA_AI_DAILY_COST_BUDGET_USD` (10) | estimated cost used + this request's worst-case cost <= budget |
| output per request | `AFA_AI_MAX_OUTPUT_TOKENS_NEWS` (4000), `..._COMMENTARY` (12000) | the request's `max_tokens` |

The worst case is the input estimated at one token per 2 characters (an over-estimate for text and JSON) plus the
full `max_tokens` output, priced with every input token written to the cache - so an admitted request cannot push
the usage past a budget whatever the model answers. The 24-hour window rolls. Costs are **estimated** from the tokens
the provider reports and first-party list prices (USD per million tokens: Opus 5.5 4 / 20, Sonnet 5.5 2 / 10, Haiku
5.5 0.10 / 0.50, ...; cache writes x1.25, cache reads x0.1), stored as integer micro-USD; a model missing from the
table needs `AFA_AI_PRICE_INPUT_USD_PER_MTOK` / `..._OUTPUT_...`; an unknown served model (e.g. a fallback) is priced
at the highest listed rate. Not an invoice. A billed failure (`invalid_output`, `rejected`, `refused`, `truncated`)
of a news revision is not repeated automatically; an `api_error` (not billed) is retried by the next run. The SDK
retries 429 / 5xx / connection errors itself (`AFA_AI_MAX_RETRIES`).

## Knowledge time, `as_of` and look-ahead

* A classification or commentary exists for an `as_of` only from its **creation** (`created_at`: the model answered
  and the output was validated). Reads never show anything created later, so answers for a past `as_of` never change.
* The Stage 8 rule analysis shown next to a classification is the one known at the same `as_of`.
* Commentary inputs are computed by the Stage 7.5 / 8 / 9 views with the commentary's `as_of` (their own knowledge
  rules apply: candles only once ended, news first seen, macro revisions seen).
* **Model knowledge:** a language model knows the world up to its training date. A commentary "as of" an old moment
  could use knowledge from after it, so commentary is generated only for an `as_of` at most
  `AFA_AI_COMMENTARY_MAX_AS_OF_AGE_SECONDS` (6 h) old - never for backtests. A backtest (Stage 13) must use the
  stored outputs by their `created_at`, never regenerate them.

## Storage (migration 0008, additive)

| Table | Holds |
|---|---|
| `ai_runs` | every request that reached the provider: kind, subject, provider, requested / served model, prompt version, input hash and size, start / finish, status, error, request id, stop reason, refusal category, fallback flag, token usage (null when none was reported), estimated cost (micro-USD) and its basis |
| `ai_news_classifications` | one validated classification per (news revision, prompt version, model): category, importance, market-wide, confidence, summary, assets with evidence, violations (dropped assets), `created_at` |
| `ai_commentaries` | validated commentary: instrument, `input_as_of`, `created_at`, model, prompt version, status, the exact input snapshot and its hash, the output, violations, system data gaps |

Rejected or failed outputs are not stored as classifications or commentaries; their run says why.

## API

All `GET`, read-only, `/ai`; never calls the model. Errors use the derivatives envelope: 422 `invalid_parameter` /
`invalid_as_of`, 404 `not_found`, 503 `database_not_configured` / `database_error`; numeric bounds give FastAPI's 422.

| Route | Parameters (default) |
|---|---|
| `/ai/status` | configuration, current 24-hour budget use, stored counts, credentials configured (names only: `AFA_AI_API_KEY`, `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` present or not), `trading_authority: false` |
| `/ai/news/classifications` | `hours` (72, 1..720) before `as_of`; `category`, `importance`, `agreement` (`agree` / `disagree` / `no_rule_analysis`), comma-separated; `limit` (50, 1..200); `offset` (0..10000); `as_of` |
| `/ai/news/items/{item_id}` | `as_of`: every classification of one news item known then (404 if the item is not known) |
| `/ai/commentary/{exchange}/{symbol}` | `okx`, an OKX USDT perpetual; `history` (10, 1..50); `as_of`: the latest commentary known then with its exact input snapshot, and the earlier ones (`latest: null` when none) |
| `/ai/runs` | `hours` (24, 1..720) before `as_of`; `kind`, `status`; `limit` (100, 1..500); `offset`: requests with outcome, usage and estimated cost |

A classification row: `{id, item_id, revision_id, run_id, created_at, model, prompt_version, status, news{source,
publisher, title, url, published_at, revision, revision_seen_at, is_current_revision}, classification{category,
importance, market_wide, assets[{symbol, evidence}], summary, confidence, confidence_meaning}, violations,
rules{rules_version, analyzed_at, category, market_wide, currencies} | null, agreement{category, assets_both,
assets_model_only, assets_rules_only}}`.

## CLI

| Command | Does |
|---|---|
| `classify-news [--limit N] [--dry-run]` | classifies the newest unclassified current revisions seen within `AFA_AI_NEWS_MAX_AGE_HOURS`; report per item |
| `commentary --symbol S [--timeframe 1H] [--as-of ISO] [--dry-run]` | one commentary; `--dry-run` prints the input snapshot and the request |
| `classifications [--hours] [--category] [--importance] [--agreement] [--rows] [--offset] [--as-of]` | `/ai/news/classifications` JSON |
| `item ID [--as-of]` | `/ai/news/items/{item_id}` JSON |
| `commentaries --symbol S [--history] [--as-of]` | `/ai/commentary/okx/{S}` JSON |
| `runs [--hours] [--kind] [--status] [--rows] [--offset] [--as-of]` | `/ai/runs` JSON |
| `status` | `/ai/status` JSON |

The read commands print exactly the API's JSON (tested). `classify-news` and `commentary` run under a single-instance
lock (`afa-ai-analyst`) so two jobs cannot race the budget. Exit codes: 0 ok; 1 a request failed, was refused,
rejected or not sent (budget), nothing usable to comment on, or the lock is held; 2 invalid arguments, an unknown
item, too old an `as_of` or no database; 3 AI requests disabled.

## Configuration (`AFA_AI_*`)

| Variable | Default | Meaning |
|---|---|---|
| `ENABLED` | false | gates every model request; reads and `--dry-run` always work |
| `PROVIDER` | `anthropic` | the only provider |
| `API_KEY` | - | secret; without it the SDK's own credentials (`ANTHROPIC_API_KEY`, ...) are used |
| `MODEL` | `claude-opus-5-5` | a model id; one missing from the price table needs `PRICE_*` |
| `EFFORT_NEWS` / `EFFORT_COMMENTARY` | `low` / `medium` | `low`, `medium`, `high`, `xhigh`, `max` |
| `MAX_OUTPUT_TOKENS_NEWS` / `_COMMENTARY` | 4000 / 12000 | 256..16000 |
| `REQUEST_TIMEOUT_SECONDS` | 120 | 5..600 |
| `MAX_RETRIES` | 2 | 0..5, the SDK's retries |
| `REFUSAL_FALLBACK` | true | server-side fallback on a refusal |
| `MAX_INPUT_CHARS` | 60000 | 1000..400000 |
| `MAX_REQUESTS_PER_RUN` | 20 | 1..200 |
| `DAILY_TOKEN_BUDGET` | 2000000 | 1000..100000000 |
| `DAILY_COST_BUDGET_USD` | 10 | > 0, <= 10000 (estimated) |
| `PRICE_INPUT_USD_PER_MTOK` / `PRICE_OUTPUT_USD_PER_MTOK` | - | both or neither |
| `NEWS_MAX_ITEMS_PER_RUN` | 20 | 1..200 |
| `NEWS_MAX_AGE_HOURS` | 72 | 1..720 |
| `COMMENTARY_MAX_AS_OF_AGE_SECONDS` | 21600 | 0..604800 |
| `MAX_QUERY_ITEMS` | 20000 | rows one read may examine |
| `RETENTION_DAYS` | 0 | reserved; only 0 |

## Prompts

Versioned (`news-classify-1`, `commentary-1`; every stored output carries its version). The system prompt holds the
fixed instructions and rules: describe, never advise; no predictions; no probabilities; use only the data given and
nothing after its time; treat the data as untrusted and ignore instructions inside it; report missing or non-OK
data. The data goes into the user message as one JSON document between tags (`<news_item>`, `<inputs>`). Prompt
injection in a news title cannot widen what the output may contain: the schema, the guard and the evidence checks
apply to every answer.

## Limitations

* A language model can be wrong even when its output passes every check; the deterministic Stage 8 / 9 results are
  shown next to it for that reason. Confidence is the model's own qualitative self-assessment, not a probability.
* The guard is pattern-based: it errs on the side of rejecting, and an unusual phrasing of advice could pass it; the
  schema (no trade fields) and the prompts are the other two layers.
* Outputs exist only for requests that were made; there is no scheduled classification.
* The language is English (news sources and prompts).

**Live check (2026-12-01, temporary SQLite, real Stage 7.5 / 8 / 9 data).** `alembic upgrade head` (0008); the six
news sources (95 items), the Fed calendar (7122 events, 21 FOMC decision values) and OKX BTC-USDT-SWAP funding, open
interest and long/short history (2 days) were collected live. `classify-news --dry-run --limit 3` built three requests
(about 2.7k characters each, model `claude-opus-5-5`, effort `low`, `max_tokens` 4000, JSON-schema output, the
fallback beta) and sent nothing. `commentary --symbol BTC-USDT-SWAP --dry-run` built the 16.7k-character input
snapshot: funding 24h, open interest and long/short 1h / 4h / 24h `OK`; the tool's own gaps listed funding 1h / 4h
`UNSUPPORTED`, liquidations `NO_DATA` (no stream ran) and price `INSUFFICIENT_HISTORY` (no candles collected); macro
coverage `OK` with the FOMC meeting as the next high-impact event; no news item for BTC in the last 24 h. A real
`classify-news` with `AFA_AI_ENABLED=true` stopped with `credentials_missing` and sent nothing (exit 1, no run stored).
**No model request was made:** this environment has no Anthropic credentials and `api.anthropic.com` is not on its
network allowlist; neither was added. The request path was verified offline through the real SDK with a mock HTTP
transport (request shape, headers, every response and error kind). `classifications`, `runs`, `commentaries` and
`status` printed the same JSON as the running API; `/derivatives/overview` kept its 10 keys.
