#!/usr/bin/env bash
# Commit encrypted results only. Two analyses can finish together: rebuild the list on top of the other's.
set -euo pipefail
git config user.name  "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
for i in 1 2 3 4 5; do
  git add -A results index.enc.json
  git diff --cached --quiet && { echo "no change"; exit 0; }
  git commit -qm "analysis $(date -u +%Y-%m-%dT%H:%MZ)"
  git push -q && exit 0
  git fetch -q origin main && git reset -q --hard origin/main
  python scripts/analyze.py seal
  sleep $((i * 2))
done
exit 1
