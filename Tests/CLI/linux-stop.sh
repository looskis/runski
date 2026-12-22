#!/bin/bash
# A supervisor must end when it is told to, also before its guest has started.
# This one waits for a registration token that never comes, so it changes nothing.
set -euo pipefail
bin=${1:?Supply the path to the built runski executable}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkfifo "$tmp/token"
exec 3<>"$tmp/token"
"$bin" linux --url https://github.com/example/project --name stop-test --cache "$tmp/cache" <"$tmp/token" 3>&- &
pid=$!
for _ in {1..100}; do
  if [[ $(ps -o command= -p "$pid") == /bin/bash* ]]; then break; fi
  sleep 0.1
done
[[ $(ps -o command= -p "$pid") == /bin/bash* ]]
kill -TERM "$pid"
for _ in {1..50}; do
  if ! kill -0 "$pid" 2>/dev/null; then break; fi
  sleep 0.1
done
if kill -9 "$pid" 2>/dev/null; then
  echo 'The supervisor ignored the request to stop' >&2
  exit 1
fi
