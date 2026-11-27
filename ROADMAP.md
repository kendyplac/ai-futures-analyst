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
| 6 | Derivatives metrics | Open interest, funding rate, long/short ratio, liquidations where available; missing data explicit |
| 7 | News | Free RSS/public sources, dedupe, storage; no AI yet |
| 8 | Macro calendar | Event-risk windows (FOMC, CPI, etc.) from a public source |
| 9 | AI analyst | LLM news classification and commentary with schema-validated output; cost limits; no trading authority |
| 10 | Signals & scoring | Explainable scoring → LONG / SHORT / NO TRADE; every signal stores its inputs |
| 11 | Risk management | Veto rules, stop/target, position-size proposals, event-risk blocks |
| 12 | Backtesting | Historical replay of stages 10–11 with fees/slippage, no look-ahead; reports with out-of-sample split |
| 13 | Paper trading | Simulated positions on live data, PnL tracking, run for a meaningful period |
| 14 | Telegram | Signal notifications and commands (`/status`, `/signals`, …); token via env only |
| 15 | Dashboard & monitoring | Read-only web dashboard, alerts on stale data and errors, production Docker deploy |
| 16 | Hardening | Load/failure testing, log review, documented runbook |
| 17 | Optional execution | **Only** after verified paper/backtest results and separate explicit approval |

Stage numbers may shift; the order and the approval gate between stages will not.
