#!/bin/bash
# Installed on a trusted operator Mac, outside every job checkout.
# Save the untouched registration pipe on fd 3. Only the guest config step gets it.
set -eu
umask 077
exec /usr/bin/python3 -I -B - "$@" 3<&0 <<'PY'
import array
import fcntl
import hashlib
import json
import os
import secrets
import select
import stat
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import termios
import time


def require(condition):
    if not condition:
        raise SystemExit("Invalid macOS worker configuration or host")


require(platform.system() == "Darwin" and platform.machine() == "arm64" and os.getuid() != 0)
standby = len(sys.argv) == 10 and sys.argv[-1] == "--standby"
if standby:
    sys.argv.pop()
    require(stat.S_ISFIFO(os.fstat(3).st_mode))
unpack = len(sys.argv) == 6 and sys.argv[1] == "--extend-rust-image" and sys.argv[-1] == "--unpack"
if unpack:
    sys.argv.pop()
extend = len(sys.argv) == 5 and sys.argv[1] == "--extend-rust-image"
baking = extend or (len(sys.argv) == 4 and sys.argv[1] == "--prepare-image")
if baking:
    os.close(3)
    pool, image = sys.argv[2:4]
    name = pool + "." + secrets.token_hex(10)
    repo, extra, cpus, memory, profile, lifetime = "https://github.com/local/prepare", "", "6", "12", "rust", "30"
else:
    require(len(sys.argv) == 9 and not os.isatty(3))
    repo, name, extra, cpus, memory, profile, lifetime, image = sys.argv[1:]
    pool = name.split(".", 1)[0]
require(re.fullmatch(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo)
        and repo.split("/")[-1] not in {".", ".."})
require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}\.[0-9a-f]{20}", name))
require(re.fullmatch(r"ghcr\.io/cirruslabs/macos-[a-z0-9._-]+@sha256:[0-9a-f]{64}", image))
require(profile in ("base", "rust") and 2 <= int(cpus) <= 128 and 4 <= int(memory) <= 1024
        and 10 <= int(lifetime) <= 1440)
labels = ["runski-macos", "runski-macos-arm64"]
if profile == "rust":
    labels.append("runski-rust")
for label in extra.split(",") if extra else []:
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", label)
            and label.lower() not in {"self-hosted", "linux", "macos", "windows", "arm64", "arm",
                                      "x86", "x64", "runski-linux", "runski-linux-arm64", "runski-rust", "runski-web"})
    labels.append(label)

home = Path.home()
root = home / ".local/share/runski"
tart = root / "tart.app/Contents/MacOS/tart"
storage = root / "tart"
require(tart.is_file() and storage.is_dir() and not storage.is_symlink()
        and storage.stat().st_uid == os.getuid() and not storage.stat().st_mode & 0o077)
vm = "runski-" + name
disk = storage / "vms" / vm
require(not os.path.lexists(disk))
env = dict(HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8",
           TART_HOME=str(storage), TART_NO_AUTO_PRUNE="1")
quiet = dict(env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def control(*args, timeout=60, stdin=subprocess.DEVNULL, check=True):
    return subprocess.run([tart, *args], stdin=stdin, timeout=timeout, check=check, **quiet)


# These scripts are arguments to the guest agent. Never execute a job on the host.
guest = r"""
set -euo pipefail
umask 077
[[ $(uname -s) == Darwin && $(uname -m) == arm64 && $(id -u) != 0 ]]
[[ $(/usr/sbin/sysctl -n hw.model) == VirtualMac* ]]
unset SSH_AUTH_SOCK
export PATH="$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
runner="$HOME/.runski-runner"
"""
tools = guest + r"""
brew --version
xcodebuild -version
python3 --version
git --version
[[ ! -e "$runner" && ! -L "$runner" ]]
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1
runner_sha=7858ee3f0b31047857e4d2a5ab1858ac57dc585152033cc3c806434376826962
runner_url=https://github.com/actions/runner/releases/download/v2.339.1/actions-runner-osx-arm64-2.339.1.tar.gz
bundle="$HOME/.runski-image"
fetch() {
    curl --proto '=https' --proto-redir '=https' --max-time 600 --retry 2 -fsSL "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | shasum -a 256 -c -
}
rust_tools() {
    if ! python3 -c 'import tomllib' >/dev/null 2>&1; then
        brew install python
        hash -r
        python3 -c 'import tomllib'
    fi
    if ! command -v rustup >/dev/null; then
        fetch https://static.rust-lang.org/rustup/archive/1.29.3/aarch64-apple-darwin/rustup-init \
              rustup-init 63752a1919a3a4793173ec70f8f212621a7ce38ba6a246095984482f4de20f9f
        chmod 700 rustup-init
        ./rustup-init -y --no-modify-path --default-toolchain none
        rm rustup-init
    fi
    rustup --version
}
verify_tools() {
    export PATH="/opt/homebrew/opt/node@24/bin:$PATH"
    [[ $(node -p 'process.versions.node.split(".")[0]') == 24 ]]
    npm --version
    dpkg-deb --version
    rg --version
    xcrun --sdk iphoneos --show-sdk-version
    python3 -c 'import tomllib'
    rustc +1.95.0 -V
    cargo +1.95.0 clippy --version
    rustfmt +1.95.0 --version
    rustup component list --toolchain 1.95.0 --installed | grep -E '^rustc-dev(-|$)'
    rustup target list --toolchain 1.95.0 --installed | grep -Fx aarch64-apple-ios
    [[ -f "$bundle/runner.tgz" && ! -L "$bundle/runner.tgz" ]]
    printf '%s  %s\n' "$runner_sha" "$bundle/runner.tgz" | shasum -a 256 -c -
}
"""

# Only the pristine build receives this script. No runner registration, jobs,
# repository contents or host directories are present in the prepared image.
bake = tools + r"""
mkdir "$bundle"
cd "$bundle"
rust_tools
brew install dpkg ripgrep node@24
rustup toolchain install 1.95.0 --profile minimal --component rustfmt,clippy,rustc-dev \
       --target aarch64-apple-ios --no-self-update
fetch "$runner_url" runner.tgz "$runner_sha"
verify_tools
"""

# Consume only a trusted operator-built bundle, never a job checkout or
# the registration pipe. Refreshing an existing seed affects only this clone.
install_rust = tools + r"""
verify_tools
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mv "$bundle/seed.tgz" "$stage/bundle.tgz"
printf '%s  %s\n' "$1" "$stage/bundle.tgz" | shasum -a 256 -c -
tar -xzf "$stage/bundle.tgz" -C "$stage"
area="$HOME/.local/share/runski"
mkdir -p "$area/rust"
if [[ -e "$area/rust/1.95.0" ]]; then mv "$area/rust/1.95.0" "$stage/previous"; fi
if [[ -e "$area/rust/1.95.0-source" ]]; then mv "$area/rust/1.95.0-source" "$stage/old-source"; fi
if [[ -e "$area/cargo-seed" ]]; then mv "$area/cargo-seed" "$stage/old-cargo"; fi
mv "$stage/cargo" "$area/cargo-seed"
mkdir -p "$area/cargo-seed/registry/cache"
mv "$stage/driver" "$area/rust/1.95.0-source"
python3 -IB "$area/rust/1.95.0-source/build.py" --version 1.95.0 --prepare-image
# Flush the new files and directory entries before the hypervisor stops
# this VM. The second boot below must find the exact same manifest.
test -s "$area/rust/1.95.0/manifest.json"
sync
shasum -a 256 "$area/rust/1.95.0/manifest.json"
sync
"""
verify_rust = tools + r"""
verify_tools
area="$HOME/.local/share/runski"
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
shasum -a 256 "$area/rust/1.95.0/manifest.json"
# Validate the stopped image's own files first, then exercise the normal
# job-local copy path. A successful rebuild is not proof of a cache hit.
python3 -IB - "$area/rust/1.95.0-source/build.py" <<'CHECK'
import json, runpy, sys
driver = runpy.run_path(sys.argv[1])
version = "1.95.0"
image = driver["image_dir"](version)
rustc, host = driver["toolchain"](version, driver["environment"]())
base = rustc.parent.parent / "lib/rustlib/rustc-src/rust/compiler/rustc_monomorphize"
expected = json.loads((image / driver["MANIFEST"]).read_bytes())
observed = json.loads(driver["manifest"](version, rustc, host, base, image))
if observed != expected:
    raise SystemExit("Driver image mismatch in " + ", ".join(
        k for k in observed if observed[k] != expected.get(k)))
CHECK
python3 -IB "$area/rust/1.95.0-source/build.py" --version 1.95.0 --prebuilt --out "$out" |
    tee "$out/reuse.log"
grep -q 'Reused verified Runski Rust driver' "$out/reuse.log"
expected=$(cat "$area/cargo-seed/.runski-seed")
[[ $expected =~ ^[0-9]+$ ]] || exit 1
count=$(find "$area/cargo-seed/registry/cache" -type f -name '*.crate' | wc -l)
[[ $count -eq $expected ]] || exit 1
echo "Verified $expected public crates"
"""

# Let the pinned Cargo unpack its own cache offline. Do not import a host
# source tree, execute a crate's build script, or synthesize cache markers.
warm_registry = guest + r"""
export CARGO_HOME="$HOME/.local/share/runski/cargo-seed"
cd "$CARGO_HOME"
python3 -IB - "$1" "$(rustup which --toolchain 1.95.0 cargo)" <<'UNPACK'
from pathlib import Path
import re
import subprocess
import sys

mode, cargo = sys.argv[1:]
root = Path("registry")
cache = root / "cache/index.crates.io-1949cf8c6b5b557f"
packages = sorted(cache.glob("*.crate"))
if len(packages) != int(Path(".runski-seed").read_text()):
    raise SystemExit("Incomplete public crate archive set")
index = Path(".runski-unpacked")
ready = set() if mode == "prepare" else set(index.read_text().splitlines())
if not ready.issubset({p.name for p in packages}):
    raise SystemExit("Unrecognized entry in prepared crate list")
for archive in packages:
    match = re.fullmatch(r"([a-zA-Z0-9_-]+?)-(\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?)", archive.stem)
    if not match:
        raise SystemExit("Unexpected crate file name")
    if mode == "prepare":
        # A yanked version can still be in a reviewed lockfile. Leave its
        # verified archive to the locked build without selecting a substitute.
        result = subprocess.run([cargo, "info", "--offline", "--registry", "crates-io",
                                 "@".join(match.groups())], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
        if result.returncode == 101 and b"could not find" in result.stderr:
            continue
        result.check_returncode()
        ready.add(archive.name)
    if archive.name not in ready:
        continue
    source = root / "src" / cache.name / archive.stem
    if not all((source / name).is_file() for name in ("Cargo.toml", ".cargo-ok")):
        raise SystemExit("Incomplete Cargo extraction")
if not ready:
    raise SystemExit("No crates could be unpacked")
if mode == "prepare":
    index.write_text("\n".join(sorted(ready)) + "\n")
print(f"Verified {len(ready)} unpacked crates, {len(packages)-len(ready)} archive-only")
UNPACK
if [[ $1 == prepare ]]; then sync; fi
"""

prepare = tools + r"""
mkdir "$runner"
cd "$runner"
if [[ $2 == prepared ]]; then
    verify_tools
    tar -xzf "$bundle/runner.tgz"
else
    if [[ $1 == rust ]]; then rust_tools; fi
    fetch "$runner_url" runner.tgz "$runner_sha"
    tar -xzf runner.tgz
    rm runner.tgz
fi
[[ -x ./config.sh && -x ./run.sh && ! -e .runner && ! -e .credentials ]]
"""
register = guest + r"""
cd "$runner"
IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN
[[ -n $ACTIONS_RUNNER_INPUT_TOKEN && $ACTIONS_RUNNER_INPUT_TOKEN != *[[:space:]]* ]]
export ACTIONS_RUNNER_INPUT_TOKEN
exec ./config.sh --unattended --ephemeral --disableupdate --url "$1" --name "$2" --labels "$3" --work _work
"""
listen = guest + r"""
cd "$runner"
exec ./run.sh
"""


def interrupted(*_):
    raise SystemExit(130)


def prepared_source():
    # Select only a local, operator-owned base matching this exact incoming
    # registry pin. Pool configuration still requires the original digest.
    marker = root / ("prepared-" + pool + ".json")
    if profile != "rust" or not os.path.lexists(marker):
        return image
    require(marker.resolve() == marker and not root.stat().st_mode & 0o022
            and root.stat().st_uid == os.getuid())
    with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and
                not st.st_mode & 0o077 and st.st_size < 1024 and st.st_nlink == 1)
        data = json.load(f)
    require(isinstance(data, dict) and set(data) == {"pool", "source", "base"}
            and data["pool"] == pool and isinstance(data["base"], str)
            and re.fullmatch(r"runski-base-[0-9a-f]{24}", data["base"]))
    if data["source"] != image:
        return image
    directory = storage / "vms" / data["base"]
    require(directory.is_dir() and directory.resolve() == directory
            and directory.stat().st_uid == os.getuid() and not directory.stat().st_mode & 0o022)
    return data["base"]


def stop_vm(name, process, *, clean_shutdown=False):
    if process and process.poll() is None:
        try:
            limit = 60 if clean_shutdown else 10
            control("stop", name, "--timeout", str(limit), timeout=limit + 20, check=clean_shutdown)
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=15)
            if clean_shutdown:
                raise


def start_vm(name):
    process = subprocess.Popen([tart, "run", "--no-graphics", "--no-audio", "--no-clipboard",
                                "--no-usb-accessories", name], stdin=subprocess.DEVNULL, **quiet)
    try:
        deadline = time.monotonic() + 300
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if control("exec", name, "/usr/bin/true", timeout=10, check=False).returncode == 0:
                    return process
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        raise RuntimeError("Guest agent unavailable")
    except BaseException:
        stop_vm(name, process)
        raise


def build_image():
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, interrupted)
    base = "runski-base-" + secrets.token_hex(12)
    require(not os.path.lexists(storage / "vms" / base))
    source = image
    if extend:
        source = prepared_source()
        require(source != image)
        bundle = Path(sys.argv[4])
        require(bundle.is_absolute() and bundle.resolve() == bundle)
        st = bundle.stat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and not st.st_mode & 0o077 and st.st_size > 0)
    print("Preparing", base, flush=True)
    control("clone", source, base, timeout=1800)
    try:
        control("set", base, "--cpu", cpus, "--memory", str(int(memory) * 1024))
        process = start_vm(base)
        try:
            if extend:
                # Bound stdin per guest-agent call. Passing the entire file
                # in one RPC can exceed the transport's message limit.
                control("exec", base, "/bin/bash", "-c", guest + '\n[[ ! -e "$HOME/.runski-image/seed.tgz" ]]')
                with bundle.open("rb") as stream:
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: stream.read(1048576), b""):
                        digest.update(chunk)
                        subprocess.run([tart, "exec", "-i", base, "/bin/bash", "-c",
                                        'umask 077; cat >> "$HOME/.runski-image/seed.tgz"'],
                                       input=chunk, timeout=45, check=True, **quiet)
                subprocess.run([tart, "exec", base, "/bin/bash", "-c", install_rust,
                                "_", digest.hexdigest()], env=env, timeout=900, check=True,
                               stdin=subprocess.DEVNULL)
                if unpack:
                    subprocess.run([tart, "exec", base, "/bin/bash", "-c", warm_registry, "_", "prepare"],
                                   env=env, timeout=900, check=True, stdin=subprocess.DEVNULL)
            else:
                subprocess.run([tart, "exec", base, "/bin/bash", "-c", bake],
                               env=env, timeout=2400, check=True, stdin=subprocess.DEVNULL)
        finally:
            stop_vm(base, process, clean_shutdown=True)
        # Validate a second boot. This unregistered probe alone extracts
        # the runner. The base stays stopped and clean for future clones.
        if extend:
            print("Verifying a disposable clone", flush=True)
        control("clone", base, vm, timeout=1800)
        try:
            process = start_vm(vm)
            try:
                if extend:
                    subprocess.run([tart, "exec", vm, "/bin/bash", "-c", verify_rust],
                                   env=env, timeout=180, check=True, stdin=subprocess.DEVNULL)
                    if unpack:
                        subprocess.run([tart, "exec", vm, "/bin/bash", "-c", warm_registry, "_", "verify"],
                                       env=env, timeout=180, check=True, stdin=subprocess.DEVNULL)
                control("exec", vm, "/bin/bash", "-c", prepare, "_", "rust", "prepared", timeout=300)
            finally:
                stop_vm(vm, process)
        finally:
            control("delete", vm)
        require(not os.path.lexists(disk))
        receipt = root / (base + ".json")
        with receipt.open("x") as f:
            json.dump(dict(pool=pool, source=image, base=base), f)
            f.flush()
            os.fsync(f.fileno())
        print("Verified", receipt, flush=True)
        return 0
    except BaseException:
        control("delete", base, check=False)
        raise


def await_registration(process):
    # The coordinator holds the write end but sends no bytes until the old
    # guest is gone. EOF cancels this unused guest without running config.sh.
    # Leave the line in the pipe for the same single-use guest registration.
    deadline = time.monotonic() + int(lifetime) * 60
    while process.poll() is None and time.monotonic() < deadline:
        if select.select([3], [], [], 2)[0]:
            waiting = array.array("i", [0])
            fcntl.ioctl(3, termios.FIONREAD, waiting, True)
            return waiting[0] > 0
    raise RuntimeError("Unregistered guest expired or stopped")


def supervise():
    process = None
    signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        signal.signal(sig, interrupted)
    # Never overwrite an existing clone or delete one after a failed clone attempt.
    source = prepared_source()
    control("clone", source, vm, timeout=1800)
    try:
        control("set", vm, "--cpu", cpus, "--memory", str(int(memory) * 1024))
        process = start_vm(vm)
        kind = "stock" if source == image else "prepared"
        control("exec", vm, "/bin/bash", "-c", prepare, "_", profile, kind, timeout=1200)
        if standby:
            if not await_registration(process):
                return 0
            require(process.poll() is None and source == prepared_source())
        control("exec", "-i", vm, "/bin/bash", "-c", register, "_", repo, name, ",".join(labels),
                timeout=180, stdin=3)
        os.close(3)
        try:
            control("exec", vm, "/bin/bash", "-c", listen, timeout=int(lifetime) * 60)
        except subprocess.TimeoutExpired:
            return 124
        return 0
    finally:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        stop_vm(vm, process)
        control("delete", vm)
        if os.path.lexists(disk):
            raise RuntimeError("Clone still exists")
        print("RUNSKI_MACOS_CLEAN=1", flush=True)


try:
    sys.exit(build_image() if baking else supervise())
except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
    # A guest failure is never proof of lease expiry. Do not relay guest output.
    sys.exit(1)
PY
