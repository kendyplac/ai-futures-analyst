# Development environment: setup and recovery

This guide is for getting the project running again quickly - for example after the cloud
container was restarted or replaced. Everything here is for **development only**: public market
data, no API keys, no trading.

## TL;DR - one command

```bash
cd ai-futures-analyst            # the repository folder
scripts/restore_env.sh           # Python venv + PostgreSQL + OKX connectivity check
scripts/restore_env.sh --test    # same, plus the full test suite (SQLite + PostgreSQL)
```

It is safe to run as often as you like: nothing is reinstalled, recreated or deleted if it
already exists. Then, in every new terminal:

```bash
source .venv/bin/activate        # use the project's Python and tools
source .local/db.env             # export the local database URLs (no secrets are printed)
```

## What the scripts do

| Script | Purpose |
|---|---|
| `scripts/bootstrap_env.sh` | Finds Python >= 3.12, creates `.venv` if missing, installs `requirements-dev.txt` **only if the requirements changed** (checksum stored in the venv), then checks that the main modules import. `--force` reinstalls. |
| `scripts/dev_db.sh` | Starts the local PostgreSQL cluster if it is down, creates the role `afa_dev` and the databases `afa_dev` (development, migrated to the latest Alembic revision) and `afa_pytest` (used by the tests) **only if they are missing**, and writes the connection URLs to `.local/db.env`. Never drops or recreates a database. |
| `scripts/check_okx.py` | Read-only check of OKX REST (`www.okx.com`) and both WebSocket endpoints (`ws.okx.com` public + business). Exit code 0 = all OK. |
| `scripts/restore_env.sh` | Runs the three above in order; `--test` also runs pytest, `--no-net` skips the OKX check. |

`.venv/` and `.local/` are git-ignored. The database password is generated randomly on the
first run, stored only in `.local/db.env` (permissions 600) and never printed.

## Step by step (what the one command does)

1. **Python environment**
   ```bash
   scripts/bootstrap_env.sh
   source .venv/bin/activate     # your prompt now starts with (.venv)
   python --version              # must be 3.12 or newer
   deactivate                    # to leave the venv later
   ```
2. **PostgreSQL**
   ```bash
   scripts/dev_db.sh             # starts the server and prepares the databases
   pg_isready -h 127.0.0.1       # "accepting connections" = running
   pg_lsclusters                 # shows the cluster status (online/down)
   ```
   To stop it: `pg_ctlcluster 16 main stop`.
3. **Check the database**
   ```bash
   source .local/db.env
   alembic current               # expected: the latest revision, e.g. "0003 (head)"
   alembic heads                 # latest revision available in the code
   ```
   If `current` is older than `heads`, run `alembic upgrade head` (applies to `afa_dev` only).
4. **Run the tests**
   ```bash
   pytest -q                                     # SQLite only; PostgreSQL tests are skipped
   source .local/db.env && pytest -q             # SQLite + PostgreSQL (uses afa_pytest)
   ```
   The PostgreSQL tests delete and recreate tables in `afa_pytest`, never in other databases.
5. **Check OKX**
   ```bash
   python scripts/check_okx.py   # REST + WebSocket public + WebSocket business
   ```
   If a check fails, the most common cause in the cloud environment is the network policy: the
   hosts `www.okx.com` and `ws.okx.com` must be allowed in the environment's network settings.
6. **Run the app / stream (optional)**
   ```bash
   uvicorn app.main:app --reload                 # API on http://127.0.0.1:8000 (GET /health)
   python -m app.market_data.stream run          # real-time stream (Ctrl-C to stop)
   python -m app.market_data.stream status       # stream health
   ```

## After a container restart / a new container

In the Claude Code cloud environment `ai-futures-analyst`, a setup script runs
`scripts/bootstrap_env.sh` automatically whenever a **new** container is built, so the venv is
usually already there. PostgreSQL is not started automatically: run `scripts/restore_env.sh`.

| Situation | What survives | Do |
|---|---|---|
| Container restarted | repository files, `.venv`, `.local`, PostgreSQL data; running processes are gone | `scripts/restore_env.sh` (starts PostgreSQL again; venv install is skipped) |
| New container (fresh clone) | only what is in Git | `scripts/restore_env.sh` (creates the venv - about 15 s - and the databases from scratch) |

Committed work is never lost by a restart; **uncommitted** changes and local databases can be
lost when the container is replaced, so commit and push regularly.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Python >= 3.12 not found` | install Python 3.12+, or point `AFA_PYTHON` at it |
| `pg_ctlcluster not found` | no local PostgreSQL in this machine: use `docker compose up` or set `AFA_DATABASE_URL` to another server |
| `import check FAILED` | `scripts/bootstrap_env.sh --force` |
| `alembic upgrade failed` | check `source .local/db.env` was loaded and PostgreSQL is running (`pg_isready`) |
| Docker commands fail with "cannot connect to the docker API" | this cloud container has no Docker daemon; Docker is verified by GitHub Actions CI |
| OKX check fails | network policy / region; Binance is region-blocked (HTTP 451) and is expected to fail |
