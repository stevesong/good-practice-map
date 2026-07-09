#!/usr/bin/env bash
# Refresh map data from Google Sheets in the live web directory.
#
# Server path: /var/www/opentelecomdata.org/htdocs/good-practice-map
# Public URL:  https://opentelecomdata.org/good-practice-map
#
# Cron example (on new.digitalunderstorey.com):
#   */10 * * * * /var/www/opentelecomdata.org/htdocs/good-practice-map/scripts/refresh_map.sh >> /var/log/good-practice-map.log 2>&1
#
# Optional: set PUSH_TO_GIT=1 to commit and push changes to GitHub after updating files.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

if [[ ! -d .venv ]]; then
  echo "Missing .venv in $REPO_DIR — create venv and pip install -r requirements.txt" >&2
  exit 1
fi

# shellcheck source=/dev/null
source .venv/bin/activate

python extract_and_build_map.py --data-only --capture-thumbnails

echo "Map data refreshed in $REPO_DIR"

if [[ "${PUSH_TO_GIT:-0}" != "1" ]]; then
  exit 0
fi

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "Not a git repo — skipping push." >&2
  exit 0
fi

git add data.json countries.geojson thumbnails/

if git diff --staged --quiet; then
  echo "No map data changes to commit."
  exit 0
fi

git commit -m "Update map data [cron]"
git push origin main
