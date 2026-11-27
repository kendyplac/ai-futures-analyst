#!/usr/bin/env bash
# One command to get a fresh/restarted container ready for development.
#
#   scripts/restore_env.sh            # venv + PostgreSQL + checks
#   scripts/restore_env.sh --test     # ... and run the full test suite (SQLite + PostgreSQL)
#   scripts/restore_env.sh --no-net   # skip the OKX network check
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${AFA_VENV:-$REPO/.venv}"
RUN_TESTS=0; NET=1
for a in "$@"; do
  case "$a" in --test) RUN_TESTS=1 ;; --no-net) NET=0 ;; *) echo "unknown option $a" >&2; exit 2 ;; esac
done

"$REPO/scripts/bootstrap_env.sh"
if command -v pg_ctlcluster >/dev/null; then
  "$REPO/scripts/dev_db.sh"
else
  echo "[restore] no local PostgreSQL server tools; skipping database setup"
fi
if [[ "$NET" == 1 ]]; then
  (cd "$REPO" && "$VENV/bin/python" scripts/check_okx.py) || echo "[restore] WARNING: OKX check failed (see above)"
fi
if [[ "$RUN_TESTS" == 1 ]]; then
  # shellcheck disable=SC1091
  [[ -s "$REPO/.local/db.env" ]] && source "$REPO/.local/db.env"
  (cd "$REPO" && "$VENV/bin/python" -m pytest -q -p no:cacheprovider)
fi
echo "[restore] ready. Next: source $VENV/bin/activate && source .local/db.env"
