#!/bin/bash
# Validate the migration guards before any vault access or GitHub mutation.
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
