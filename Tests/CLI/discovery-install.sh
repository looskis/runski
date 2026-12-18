#!/bin/bash
# Validate installation and forecast guards before any vault access or GitHub mutation.
set -euo pipefail
umask 077
bin=${1:?Supply the path to the built runski executable}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat >"$tmp/gh" <<'FAKE'
#!/bin/bash
set -eu
case "$*" in
  'api --hostname github.com repos/example/app')
    echo '{"private":true,"archived":false,"full_name":"example/app"}' ;;
  'api --hostname github.com repos/example/app/actions/secrets?per_page=100 --paginate --jq .secrets[].name')
    echo "$SECRET_NAMES" ;;
  *) touch "$UNEXPECTED"; exit 1 ;;
esac
FAKE
chmod 700 "$tmp/gh"
export PATH="$tmp:$PATH" UNEXPECTED="$tmp/unexpected"
reject() {
  local reason=$1
  shift
  if "$bin" discovery install --repo example/app "$@" </dev/null >"$tmp/result" 2>&1; then
    echo "Unexpected installation success" >&2
    exit 1
  fi
  grep -Fq "$reason" "$tmp/result"
  test ! -e "$UNEXPECTED"
}
SECRET_NAMES=$'OTHER\nRUNSKI_DISCOVERY_KEY\nLAST' reject 'already exists'
SECRET_NAMES='ANOTHER_SECRET' reject 'does not exist' --replace-existing

reject_forecast() {
  local reason=$1 timestamp=$2 digest=$3
  if "$bin" discovery sign-forecast --repo example/app --timestamp "$timestamp" \
      --digest "$digest" </dev/null >"$tmp/stdout" 2>"$tmp/stderr"; then
    echo "Unexpected forecast signing success" >&2
    exit 1
  fi
  test ! -s "$tmp/stdout"
  grep -Fq "$reason" "$tmp/stderr"
  test ! -e "$UNEXPECTED"
}
now=$(date +%s)
digest=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
reject_forecast 'stale forecast timestamp' "$((now-91))" "$digest"
reject_forecast 'stale forecast timestamp' "$((now+120))" "$digest"
for invalid in "${digest:1}" "${digest}0" "F${digest:1}" "x${digest:1}" "$digest"$'\n'; do
  reject_forecast 'lowercase SHA-256' "$now" "$invalid"
done
