#!/usr/bin/env bash
# Local daily runner: fetch -> analyze -> build -> verify -> commit & push if changed.
# Usage: scripts/run_daily.sh   (safe to call from cron; overlapping runs are skipped)
set -euo pipefail

LOCK=/tmp/wow-forever-ah-dashboard.lock
LOG=/tmp/wow-forever-ah-dashboard.log
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

exec >>"$LOG" 2>&1
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[$(date -Is)] another run holds $LOCK; skipping"
  exit 0
fi

cd "$REPO"
echo "[$(date -Is)] === run start ==="
export FAHD_BACKTEST_REFRESH=1  # analyze_with_gemini.py refreshes the honest backtest (once per data day) in the background

python3 scripts/fetch_ah_data.py
python3 scripts/analyze_with_gemini.py
python3 scripts/build_dashboard.py
python3 scripts/verify.py

if [[ -n "$(git status --porcelain -- data/ index.html)" ]]; then
  stamp="$(TZ=America/Chicago date '+%Y-%m-%d %H:%M') CT"
  git add -- data/ index.html
  git commit -m "Update AH data (${stamp})"
  git push origin main
  echo "[$(date -Is)] committed and pushed (${stamp})"
else
  echo "[$(date -Is)] no changes to commit"
fi

echo "[$(date -Is)] === run done ==="
