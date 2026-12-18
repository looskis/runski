#!/bin/bash
# Exercise input validation without a credential, vault creation or network request.
set -euo pipefail
umask 077
bin=${1:?Supply the path to the built runski executable}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
reject() {
  local reason=$1
  shift
  if "$bin" register --home "$tmp/home" --url https://github.com/example/project "$@" \
      </dev/null >"$tmp/result" 2>&1; then
    echo 'Unexpected registration success' >&2
    exit 1
  fi
  grep -Fq "$reason" "$tmp/result"
  test ! -e "$tmp/home"
}
reject 'Choose exactly one'
reject 'Choose exactly one' --token-stdin --token dummy
reject 'Choose exactly one' --token-stdin --pat dummy
reject 'Pipe a registration token' --token-stdin
