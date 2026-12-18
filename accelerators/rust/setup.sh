#!/usr/bin/env bash
set -euo pipefail
umask 077
case "$DRIVER_VERSION" in 1.95.0|1.100.0) ;; *) exit 2 ;; esac
[[ "$DRIVER_PACKAGE" =~ ^[a-zA-Z0-9_-]+$ ]]
[[ "$DRIVER_CRATE" =~ ^[a-zA-Z0-9_]*$ ]]
for n in "$DRIVER_JOBS" "$DRIVER_THREADS"; do
  [[ "$n" =~ ^[1-9][0-9]{0,2}$ && $n -le 128 ]]
done
for flag in "$DRIVER_LLD" "$DRIVER_DEPS"; do
  [[ "$flag" == true || "$flag" == false ]]
done
case "$(uname -sm)" in 'Darwin arm64'|'Linux aarch64') ;; *) echo 'Requires native ARM64' >&2; exit 1 ;; esac

case "${DRIVER_CACHE:-off}" in
  off) out=$(mktemp -d "$RUNNER_TEMP/runski-rust.XXXXXXXX") ;;
  read-only|read-write)
    # Cache fingerprints and build scripts can include both absolute paths.
    out="$RUNNER_TEMP/runski-rust-$DRIVER_VERSION"
    mkdir -m 700 "$out" "$out/cargo"
    ;;
  *) echo 'Invalid Rust cache mode' >&2; exit 2 ;;
esac
rustup toolchain install "$DRIVER_VERSION" --profile minimal --component rustc-dev,rustfmt,clippy --no-self-update
python3 -I -B "$GITHUB_ACTION_PATH/build.py" --version "$DRIVER_VERSION" --out "$out"
if [[ "$DRIVER_DEPS" == true ]]; then
  mkdir -p "$out/cargo"
  cp "$GITHUB_ACTION_PATH/test-deps.toml" "$out/cargo/config.toml"
fi
if [[ ${DRIVER_CACHE:-off} != off ]]; then
  key=$(python3 -I -B "$GITHUB_ACTION_PATH/cache.py" key "$out/cargo")
  echo "cache-key=$key" >> "$GITHUB_OUTPUT"
  echo "cargo-home=$out/cargo" >> "$GITHUB_OUTPUT"
fi
{
  echo "RUSTUP_TOOLCHAIN=$DRIVER_VERSION"
  echo "RUSTC_WRAPPER=$out/rustc-wrapper"
  echo "RUNSKI_RUST_THREADS=$DRIVER_THREADS"
  echo "RUNSKI_RUST_PACKAGE=$DRIVER_PACKAGE"
  echo "RUNSKI_RUST_TRACE=1"
  if [[ -n "$DRIVER_CRATE" ]]; then echo "RUNSKI_RUST_CRATE=$DRIVER_CRATE"; fi
  if [[ "$DRIVER_LLD" == true ]]; then echo "RUNSKI_RUST_LLD=1"; else echo "RUNSKI_RUST_LLD=0"; fi
  if [[ "$DRIVER_DEPS" == true || ${DRIVER_CACHE:-off} != off ]]; then echo "CARGO_HOME=$out/cargo"; fi
  echo "CARGO_BUILD_JOBS=$DRIVER_JOBS"
  echo "CARGO_INCREMENTAL=0"
  echo "CARGO_PROFILE_TEST_DEBUG=0"
  echo "CARGO_PROFILE_DEV_DEBUG=0"
} >> "$GITHUB_ENV"
