# Roadmap

Each stage is built, tested and approved before the next one starts.

| # | Stage | Completion criteria |
|---|---|---|
| 1 | **Foundation** ✅ | Package skeleton, settings with masked secrets, JSON logging, `GET /health`, passing tests |
| 2 | **Database & Docker** ✅ | Dockerfile + compose with PostgreSQL; SQLAlchemy base, migrations (Alembic); health check reports DB status; tests on a test DB |
| 3 | **Market data (Binance public)** ✅ code complete, live verification pending | REST candles for 20–30 USDT perpetuals, 6 timeframes, stored in DB; handles regional blocks gracefully (fallback source documented); rate limits; gap detection; tests with recorded fixtures |
| 3.1 | **OKX second source** ✅ verified on the real OKX API | OKX adapter reusing the common architecture; live instrument universe (active USDT crypto swaps); candles, ticker, funding, open interest, mark/index price; exchange selection in the API; real candles stored in PostgreSQL |
| 4 | **Live streaming** ✅ OKX | WebSocket ticker/candle streaming with reconnect, heartbeat, REST gap recovery, freshness/health status; verified on the live OKX WebSocket (Binance streaming not done: region-blocked) |
| 5 | **Technical analysis** ✅ read-only analytical core | Indicators (EMA, RSI, ATR, MACD, VWAP, etc.), multi-timeframe features, market structure (swings, trend, support/resistance); unit-tested against known values |
| 6 | **Market scanner** ✅ | Live OKX USDT-perpetual universe with exclusion reasons; descriptive conditions; transparent attention ranking (not a signal); bounded concurrency, REST-fill budget, rate limits, single-scan lock, cancellation; `/scanner/*` API, CLI; live scans of 10 and 50 instruments |
| 7 | Derivatives metrics (7.0 foundation ✅, 7.1 funding ✅, 7.2 open interest ✅, 7.3 long/short ✅, 7.4 liquidations ✅, 7.5 horizon analytics & overview ✅) | Open interest, funding rate, long/short ratio, liquidations where available; missing data explicit. 7.0: units, time model (no lookahead), tables (migration 0005), repository, freshness, settings. 7.5: read-only 1h/4h/24h changes, price vs OI with strict candle alignment, liquidation windows with coverage, an overview with isolated components; six GET routes and an `overview` CLI command; no new tables |
| 8 | **News intelligence** ✅ | Six approved official keyless sources (OKX announcements + system status, Federal Reserve and CFTC press RSS); conditional GET, rate/size/retry limits, failure isolation; dedupe, revisions, stories (migration 0006); deterministic rule-based categories, symbols, 0-100 scores and direction (`unknown` by default) with evidence; point-in-time `as_of` reads; read-only `/news/*` API and CLI; no AI, no signals |
| 9 | **Macro calendar & event risk** ✅ | Verified official sources only (Federal Reserve Board calendar JSON and FOMC target range changes; BLS / BEA / DOL / FRED / ISM documented as unavailable); conditional GET, rate/size/retry limits, budgets, failure isolation; events with revisions, unlisting guard and FOMC decision values (migration 0007); exact US Eastern -> UTC (DST); versioned taxonomy (category, importance, BTC relevance); configurable before/during/after risk windows with explainable scores, status and `unknown` direction; point-in-time `as_of` reads; read-only `/macro/*` API (risk contract v1) and CLI; no AI, no signals |
| 10 | **AI analyst** ✅ | LLM news classification and commentary with schema-validated output; cost limits; no trading authority. Claude via the official Anthropic SDK (structured outputs re-validated with Pydantic, refusal fallback, mapped errors), off by default with `--dry-run`; content guard (trade instructions, price predictions, probability claims), evidence checks against the inputs; per-run, size, rolling 24 h token and estimated-cost limits on the worst case; commentary from point-in-time Stage 7.5 / 8 / 9 inputs with isolated components and no old `as_of` (model-knowledge look-ahead); migration 0008; read-only `/ai/*` API and CLI |
| 11 | Signals & scoring | Explainable scoring → LONG / SHORT / NO TRADE; every signal stores its inputs |
| 12 | Risk management | Veto rules, stop/target, position-size proposals, event-risk blocks |
| 13 | Backtesting | Historical replay of stages 11–12 with fees/slippage, no look-ahead; reports with out-of-sample split |
| 14 | Paper trading | Simulated positions on live data, PnL tracking, run for a meaningful period |
| 15 | Telegram | Signal notifications and commands (`/status`, `/signals`, …); token via env only |
| 16 | Dashboard & monitoring | Read-only web dashboard, alerts on stale data and errors, production Docker deploy |
| 17 | Hardening | Load/failure testing, log review, documented runbook |
| 18 | Optional execution | **Only** after verified paper/backtest results and separate explicit approval |

Stage numbers may shift; the order and the approval gate between stages will not.
