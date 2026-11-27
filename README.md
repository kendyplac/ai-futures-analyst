# AI Futures Analyst Bot

Cryptocurrency futures **market analysis and signal system**. It will monitor
liquid USDT perpetual futures 24/7, combine technical, derivatives, news and
macro data, and eventually send LONG / SHORT / NO TRADE signals to Telegram.

> **Safety:** this project is analysis-only. There is no real-money trading and
> no order execution. Nothing here is financial advice, and no strategy is
> claimed to be profitable until it is verified by honest backtesting and paper
> trading.

## Status

**Stage 1 — Foundation** (done): project skeleton, configuration, logging,
`GET /health`, tests. No market data, trading logic, AI or Telegram yet.

See [ROADMAP.md](ROADMAP.md) for all stages and [ARCHITECTURE.md](ARCHITECTURE.md)
for the module design.

## Quick start (needs Python 3.12+)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # optional; the app runs without it
uvicorn app.main:app --reload
```

Then open `http://127.0.0.1:8000/health`:

```json
{"status": "ok", "version": "0.1.0", "app": "AI Futures Analyst Bot", "environment": "development"}
```

Run the tests: `pytest`

## Configuration and secrets

- All settings are environment variables with the `AFA_` prefix (see `.env.example`).
- Real `.env` files are git-ignored. **Never commit keys or tokens.**
- Secrets are typed as `SecretStr`, so they are masked in `repr()`, logs and
  API responses. Log output also redacts `key=value` secret patterns.
