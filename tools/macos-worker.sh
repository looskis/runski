#!/bin/bash
# Installed on a trusted operator Mac, outside every job checkout.
# Save the untouched registration pipe on fd 3. Only the guest config step gets it.
set -eu
umask 077
exec /usr/bin/python3 -I -B - "$@" 3<&0 <<'PY'
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import time


def require(condition):
    if not condition:
        raise SystemExit("Invalid macOS worker configuration or host")


require(len(sys.argv) == 9 and not os.isatty(3) and os.getuid() != 0)
require(platform.system() == "Darwin" and platform.machine() == "arm64")
repo, name, extra, cpus, memory, profile, lifetime, image = sys.argv[1:]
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
prepare = guest + r"""
brew --version
xcodebuild -version
python3 --version
git --version
mkdir "$runner"
cd "$runner"
fetch() {
    curl --proto '=https' --proto-redir '=https' --max-time 600 --retry 2 -fsSL "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | shasum -a 256 -c -
}
if [[ $1 == rust ]]; then
    if ! python3 -c 'import tomllib' >/dev/null 2>&1; then
        HOMEBREW_NO_AUTO_UPDATE=1 brew install python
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
fi
fetch https://github.com/actions/runner/releases/download/v2.339.1/actions-runner-osx-arm64-2.339.1.tar.gz \
      runner.tgz 7858ee3f0b31047857e4d2a5ab1858ac57dc585152033cc3c806434376826962
tar -xzf runner.tgz
rm runner.tgz
[[ -x ./config.sh && -x ./run.sh ]]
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


def supervise():
    process = None
    signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        signal.signal(sig, interrupted)
    # Never overwrite an existing clone or delete one after a failed clone attempt.
    control("clone", image, vm, timeout=1800)
    try:
        control("set", vm, "--cpu", cpus, "--memory", str(int(memory) * 1024))
        process = subprocess.Popen([tart, "run", "--no-graphics", "--no-audio", "--no-clipboard",
                                    "--no-usb-accessories", vm], stdin=subprocess.DEVNULL, **quiet)
        deadline = time.monotonic() + 300
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if control("exec", vm, "/usr/bin/true", timeout=10, check=False).returncode == 0:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(2)
        else:
            raise RuntimeError("Guest agent unavailable")
        control("exec", vm, "/bin/bash", "-c", prepare, "_", profile, timeout=1200)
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
        if process and process.poll() is None:
            try:
                control("stop", vm, "--timeout", "10", timeout=30, check=False)
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
        control("delete", vm)
        if os.path.lexists(disk):
            raise RuntimeError("Clone still exists")
        print("RUNSKI_MACOS_CLEAN=1", flush=True)


try:
    sys.exit(supervise())
except (OSError, RuntimeError, subprocess.SubprocessError):
    # A guest failure is never proof of lease expiry. Do not relay guest output.
    sys.exit(1)
PY
