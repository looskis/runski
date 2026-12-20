#!/usr/bin/env bash
set -euo pipefail
umask 077
case "$DRIVER_VERSION" in 1.95.0|1.100.0) ;; *) exit 2 ;; esac
[[ "$DRIVER_PACKAGE" =~ ^[a-zA-Z0-9_-]+$ ]] || exit 2
[[ "$DRIVER_CRATE" =~ ^[a-zA-Z0-9_]*$ ]] || exit 2
test_crates=${DRIVER_TEST_CRATES-}
test_threads=${DRIVER_TEST_THREADS-4}
if [[ -n $test_crates ]]; then
  [[ $test_crates =~ ^[a-zA-Z0-9_]+(\ [a-zA-Z0-9_]+)*$ ]] || exit 2
fi
for n in "$DRIVER_JOBS" "$DRIVER_THREADS" "$test_threads"; do
  [[ "$n" =~ ^[1-9][0-9]{0,2}$ && $n -le 128 ]] || exit 2
done
for flag in "$DRIVER_LLD" "$DRIVER_DEPS" "${DRIVER_PREBUILT:-false}" "${DRIVER_REGISTRY_SEED:-false}"; do
  [[ "$flag" == true || "$flag" == false ]] || exit 2
done
case "$(uname -sm)" in 'Darwin arm64'|'Linux aarch64') ;; *) echo 'Requires native ARM64' >&2; exit 1 ;; esac

case "${DRIVER_CACHE:-off}" in
  off) out=$(mktemp -d "$RUNNER_TEMP/runski-rust.XXXXXXXX") ;;
  local|read-only|read-write)
    # Cache fingerprints and build scripts can include both absolute paths.
    out="$RUNNER_TEMP/runski-rust-$DRIVER_VERSION"
    mkdir -m 700 "$out" "$out/cargo"
    ;;
  *) echo 'Invalid Rust cache mode' >&2; exit 2 ;;
esac
rustup toolchain install "$DRIVER_VERSION" --profile minimal --component rustc-dev,rustfmt,clippy --no-self-update
args=(--version "$DRIVER_VERSION" --out "$out")
if [[ ${DRIVER_PREBUILT:-false} == true ]]; then args+=(--prebuilt); fi
python3 -I -B "$GITHUB_ACTION_PATH/build.py" "${args[@]}"
if [[ "$DRIVER_DEPS" == true ]]; then
  mkdir -p "$out/cargo"
  cp "$GITHUB_ACTION_PATH/test-deps.toml" "$out/cargo/config.toml"
fi
if [[ ${DRIVER_CACHE:-off} == local ]]; then
  python3 -I -B "$GITHUB_ACTION_PATH/cache.py" local "$out/cargo"
elif [[ ${DRIVER_CACHE:-off} != off ]]; then
  key=$(python3 -I -B "$GITHUB_ACTION_PATH/cache.py" key "$out/cargo")
  echo "cache-key=$key" >> "$GITHUB_OUTPUT"
  echo "cargo-home=$out/cargo" >> "$GITHUB_OUTPUT"
fi
if [[ ${DRIVER_REGISTRY_SEED:-false} == true ]]; then
  # This is the disposable clone's private copy. Cargo still verifies
  # lockfile checksums and can fetch crates added since image preparation.
  seed="$HOME/.local/share/runski/cargo-seed"
  if [[ -d "$seed/registry" && ! -L "$seed/registry" && -f "$seed/.runski-seed" && -O "$seed" && ! -L "$seed" ]]; then
    if [[ "$DRIVER_DEPS" == true || ${DRIVER_CACHE:-off} != off ]]; then
      # Use the job's own Cargo configuration and stable cache paths.
      # Never import credentials or config files from the seed directory.
      cp -R "$seed/registry" "$out/cargo/"
    else
      echo "CARGO_HOME=$seed" >> "$GITHUB_ENV"
    fi
    echo "Using prepared Cargo registry"
  else
    echo "Prepared registry unavailable. Using normal Cargo resolution."
  fi
fi
{
  echo "RUSTUP_TOOLCHAIN=$DRIVER_VERSION"
  echo "RUSTC_WRAPPER=$out/rustc-wrapper"
  echo "RUNSKI_RUST_THREADS=$DRIVER_THREADS"
  echo "RUNSKI_RUST_PACKAGE=$DRIVER_PACKAGE"
  if [[ -n $test_crates ]]; then
    echo "RUNSKI_RUST_TEST_CRATES=$test_crates"
    echo "RUNSKI_RUST_TEST_THREADS=$test_threads"
  fi
  echo "RUNSKI_RUST_TRACE=1"
  if [[ -n "$DRIVER_CRATE" ]]; then echo "RUNSKI_RUST_CRATE=$DRIVER_CRATE"; fi
  if [[ "$DRIVER_LLD" == true ]]; then echo "RUNSKI_RUST_LLD=1"; else echo "RUNSKI_RUST_LLD=0"; fi
  if [[ "$DRIVER_DEPS" == true || ${DRIVER_CACHE:-off} != off ]]; then echo "CARGO_HOME=$out/cargo"; fi
  echo "CARGO_BUILD_JOBS=$DRIVER_JOBS"
  echo "CARGO_INCREMENTAL=0"
  echo "CARGO_PROFILE_TEST_DEBUG=0"
  echo "CARGO_PROFILE_DEV_DEBUG=0"
} >> "$GITHUB_ENV"
