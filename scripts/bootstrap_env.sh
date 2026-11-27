#!/usr/bin/env bash
# Create/repair the project's Python virtual environment.
#
#   scripts/bootstrap_env.sh            # idempotent: installs only when needed
#   scripts/bootstrap_env.sh --force    # reinstall dependencies
#
# Venv location: $AFA_VENV (default: <repo>/.venv, git-ignored).
# Dependencies are reinstalled only if requirements*.txt changed since the last
# successful install (a checksum is stored inside the venv) or the venv is broken.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${AFA_VENV:-$REPO/.venv}"
STAMP="$VENV/.afa-requirements.sha256"
FORCE=0
[[ "${1:-}" == "--force" ]] && FORCE=1

log() { printf '[bootstrap] %s\n' "$*"; }
die() { printf '[bootstrap] ERROR: %s\n' "$*" >&2; exit 1; }

# 1. Compatible Python (>= 3.12, as required by pyproject.toml)
PY=""
for cand in "${AFA_PYTHON:-}" python3.13 python3.12 python3; do
  [[ -z "$cand" ]] && continue
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    PY="$(command -v "$cand")"; break
  fi
done
[[ -n "$PY" ]] || die "Python >= 3.12 not found (set AFA_PYTHON=/path/to/python)"
log "Python: $("$PY" --version 2>&1) ($PY)"

# 2. Virtual environment
if [[ ! -x "$VENV/bin/python" ]] || ! "$VENV/bin/python" -c 'import sys' 2>/dev/null; then
  if [[ -e "$VENV" ]]; then
    # Safety: only ever delete something that is clearly a (broken) virtual environment.
    if [[ -f "$VENV/pyvenv.cfg" ]]; then
      log "existing venv at $VENV is broken - recreating it"
      rm -rf -- "$VENV"
    elif [[ -d "$VENV" && -z "$(ls -A "$VENV")" ]]; then
      rmdir -- "$VENV"
    else
      die "$VENV exists but is not a virtual environment (no pyvenv.cfg); refusing to touch it. Set AFA_VENV to another path."
    fi
  fi
  log "creating venv at $VENV"
  "$PY" -m venv "$VENV"
  FORCE=1
fi

# 3. Dependencies (only when requirements changed)
WANT="$(cat "$REPO/requirements.txt" "$REPO/requirements-dev.txt" | sha256sum | cut -d' ' -f1)"
HAVE="$(cat "$STAMP" 2>/dev/null || true)"
if [[ "$FORCE" == 1 || "$WANT" != "$HAVE" ]]; then
  log "installing dependencies from requirements-dev.txt (includes requirements.txt)"
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r "$REPO/requirements-dev.txt"
  echo "$WANT" > "$STAMP"
else
  log "dependencies up to date (requirements unchanged) - skipping install"
fi

# 4. Import check of the main modules (no network, no database needed)
cd "$REPO"
AFA_LOG_LEVEL=ERROR "$VENV/bin/python" - <<'PY'
import importlib, sys
mods = ["fastapi", "uvicorn", "pydantic", "pydantic_settings", "sqlalchemy", "alembic",
        "psycopg", "httpx", "websockets", "pytest",
        "app.main", "app.market_data.okx", "app.market_data.binance_futures",
        "app.market_data.stream.service", "app.market_data.stream.__main__"]
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"{m}: {type(exc).__name__}: {exc}")
if bad:
    print("[bootstrap] import check FAILED:\n  " + "\n  ".join(bad), file=sys.stderr)
    sys.exit(1)
print(f"[bootstrap] import check OK ({len(mods)} modules)")
PY
log "done. Activate with: source $VENV/bin/activate"
