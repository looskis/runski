#!/bin/bash
# Installed on a trusted operator Mac, outside every job checkout.
# Save the untouched registration pipe on fd 3. Only the guest config step gets it.
set -eu
umask 077
exec /usr/bin/python3 -I -B - "$@" 3<&0 <<'PY'
import array
import fcntl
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
baking = len(sys.argv) == 4 and sys.argv[1] == "--prepare-image"
if baking:
    os.close(3)
    pool, image = sys.argv[2:]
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
    print("Preparing", base, flush=True)
    control("clone", image, base, timeout=1800)
    try:
        control("set", base, "--cpu", cpus, "--memory", str(int(memory) * 1024))
        process = start_vm(base)
        try:
            subprocess.run([tart, "exec", base, "/bin/bash", "-c", bake],
                           env=env, timeout=2400, check=True, stdin=subprocess.DEVNULL)
        finally:
            stop_vm(base, process, clean_shutdown=True)
        # Validate a second boot. This unregistered probe alone extracts
        # the runner. The base stays stopped and clean for future clones.
        control("clone", base, vm, timeout=1800)
        try:
            process = start_vm(vm)
            try:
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
