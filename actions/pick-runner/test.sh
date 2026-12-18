#!/usr/bin/env bash
# Run from any directory. API responses are simulated locally.
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export GITHUB_ACTION_PATH="$PWD" GITHUB_OUTPUT="$tmp/output"
export PICK_PROVIDER=github PICK_REQUIRE_IDLE=false PICK_MIN_IDLE=0 PICK_SCOPE=repo
export PICK_LABELS=runski PICK_FALLBACK=ubuntu-latest PICK_TOKEN=''
python3 -I -B "$GITHUB_ACTION_PATH/pick.py"
grep -Fxq 'runs-on=["ubuntu-latest"]' "$GITHUB_OUTPUT"
grep -Fxq 'reason=forced-github' "$GITHUB_OUTPUT"
grep -Fxq 'provider=github' "$GITHUB_OUTPUT"
grep -Fxq 'self-hosted=false' "$GITHUB_OUTPUT"
grep -Fxq 'runner=' "$GITHUB_OUTPUT"
PICK_PROVIDER=auto GITHUB_API_URL=https://api.github.com GITHUB_REPOSITORY='sample/project' \
  python3 -I -B "$GITHUB_ACTION_PATH/pick.py" | grep -q '::warning::.*missing-token'
grep -Fxq 'reason=missing-token' "$GITHUB_OUTPUT"
if PICK_PROVIDER=unknown python3 -I -B "$GITHUB_ACTION_PATH/pick.py" >"$tmp/log"; then
  echo "Invalid provider accepted" >&2
  exit 1
fi
python3 -I -B test_pick.py
