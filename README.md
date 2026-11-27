# AI Futures Analyst Bot

Cryptocurrency futures **market analysis and signal system**. It will monitor
liquid USDT perpetual futures 24/7, combine technical, derivatives, news and
macro data, and eventually send LONG / SHORT / NO TRADE signals to Telegram.

> **Safety:** this project is analysis-only. There is no real-money trading and
> no order execution. Nothing here is financial advice, and no strategy is
> claimed to be profitable until it is verified by honest backtesting and paper
> trading.

## Status

- **Stage 1 — Foundation** (done): skeleton, configuration, logging, `GET /health`, tests.
- **Stage 2 — Database & Docker** (done): PostgreSQL + SQLAlchemy + Alembic migrations,
  Dockerfile, docker-compose, DB status in `/health`.

No market data, trading logic, AI or Telegram yet.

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
{"status": "ok", "version": "0.1.0", "app": "AI Futures Analyst Bot", "environment": "development", "database": "not_configured"}
```

Run the tests: `pytest` (they use in-memory/temporary SQLite; no Postgres needed).

## Run with Docker (app + PostgreSQL)

```bash
cp .env.example .env     # then set POSTGRES_PASSWORD in .env
docker compose up --build
```

Compose starts PostgreSQL, applies migrations (`alembic upgrade head`), then starts
the app on `127.0.0.1:8000`. The database port is not published to the host.
`/health` reports `"database": "ok" | "unavailable" | "not_configured"`;
status is `"degraded"` when a configured database is unreachable.

Migrations manually (with `AFA_DATABASE_URL` set): `alembic upgrade head`.

## Configuration and secrets

- All settings are environment variables with the `AFA_` prefix (see `.env.example`).
- Real `.env` files are git-ignored. **Never commit keys or tokens.**
- Secrets are typed as `SecretStr`, so they are masked in `repr()`, logs and
  API responses. Log output also redacts `key=value` secret patterns.
