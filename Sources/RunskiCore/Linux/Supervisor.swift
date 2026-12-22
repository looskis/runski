extension LinuxWorker {
    // Kept in the executable so installing the CLI never requires finding a
    // companion script through PATH, a checkout or a job-controlled directory.
    static let supervisor = #"""
set -euo pipefail
umask 077
repo=$1 name=$2 labels=$3 cpus=$4 memory=$5 disk=$6 profile=$7 lifetime=$8 cache=$9 rust=${10:-}
# worker provisions one guest from Ubuntu's release. reuse starts that same
# guest from a prepared disk. prepare refreshes the disk and runs no job.
mode=$RUNSKI_MODE warm=$RUNSKI_WARM_DISK
[[ $mode == worker || $mode == reuse || $mode == prepare ]] || exit 2
registration=
if [[ $mode != prepare ]]; then
    IFS= read -r registration || [[ -n ${registration:-} ]]
    [[ -n $registration && $registration != *[[:space:]]* ]] || exit 2
fi
exec </dev/null
mkdir -p "$cache"
[[ -d $cache && ! -L $cache && -O $cache && $(stat -f %Lp "$cache") == 700 ]] || {
    echo "Use a private operator-owned 0700 cache directory" >&2
    exit 2
}
lab=$(mktemp -d /tmp/runski.XXXXXXXX)
# A restarted coordinator finds its guests here. Without a folder, a guest is gone.
echo "$name $$" >"$lab/guest"
export HOME="$lab/home" LIMA_HOME="$lab/lima" XDG_CACHE_HOME="$lab/cache" TMPDIR="$lab/tmp/"
mkdir "$HOME" "$lab/tmp" "$lab/cache" "$lab/tools"
suspect=
# Lima's background agent must not inherit the image lock on descriptor 9.
lima() { "$lab/tools/bin/limactl" "$@" 9>&-; }
remove_guest() {
    if [[ -e "$LIMA_HOME/ci/lima.yaml" ]]; then
        lima stop --force ci >/dev/null 2>&1 || true
        lima delete -y ci >/dev/null 2>&1
    fi
}
cleanup() {
    local rc=$?
    trap - EXIT HUP INT TERM
    # A disk that failed to start must not fail every later guest as well.
    # Being told to stop, by one of these signals, says nothing about the disk.
    if [[ -n $suspect && ! $rc =~ ^(0|129|130|143)$ ]]; then rm -f "$suspect"; fi
    if ! remove_guest; then
        echo "VM cleanup failed. Inspect private lab $lab" >&2
        exit 1
    fi
    if [[ $lab == /tmp/runski.???????? && -O $lab && ! -L $lab ]]; then
        rm -rf "$lab"
        if [[ ! -e $lab ]]; then echo RUNSKI_LINUX_CLEAN=1; fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
# Optional operator-owned, per-pool bundles. Rust also needs a matching toolchain pin.
# The supervisor runs with an empty environment and a temporary HOME. Without
# an output file, only read the pins, which are part of a prepared disk's key.
select_seed() {
    /usr/bin/python3 -IB - "$name" "$profile" "$rust" "$1" <<'SELECT_SEED'
import hashlib, os, pwd, re, stat, sys

name, profile, version, output = sys.argv[1:]
pool = name.split(".")[0]
kind = "yarn" if profile == "web" else "rust"
uid = os.getuid()
flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW

def check(ok):
    if not ok:
        raise SystemExit("Invalid " + kind + " prewarm pin or bundle")

def private(path):
    fd = os.open(path, flags | os.O_NONBLOCK, dir_fd=directory)
    meta = os.fstat(fd)
    check(stat.S_ISREG(meta.st_mode) and meta.st_uid == uid and meta.st_nlink == 1
          and not meta.st_mode & 0o077)
    return os.fdopen(fd, "rb")

directory = None
try:
    for component in (pwd.getpwuid(uid).pw_dir, ".local", "share", "runski", "prewarm"):
        child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
        meta = os.fstat(child)
        check(meta.st_uid == uid and not meta.st_mode & (0o077 if component == "prewarm" else 0o022))
        if directory is not None:
            os.close(directory)
        directory = child
    selector = private(pool + "." + kind + "-bundle")
except FileNotFoundError:
    sys.exit(0)

with selector:
    match = re.fullmatch(rb"([a-f0-9]{64})(\nunpack)?\n?", selector.read(80))
    check(match and (kind == "rust" or not match[2]))
expected = match[1].decode("ascii")
if kind == "rust":
    with private(pool + ".rust-toolchain") as pin:
        check(version in ("1.95.0", "1.100.0") and pin.read(33) in (version.encode(), (version + "\n").encode()))
filename = kind + "-bundle-" + expected + (".tgz" if kind == "rust" else ".tar")
if output:
    with private(filename) as source, open(output, "xb") as destination:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1048576), b""):
            digest.update(block)
            destination.write(block)
        check(digest.hexdigest() == expected)
print(expected + (" unpack" if match[2] else " archives"))
SELECT_SEED
}
seed=
if [[ ( $profile == web || ( $profile == rust && -n $rust ) ) && $name =~ ^[a-z0-9][a-z0-9-]{0,23}\.[a-f0-9]{20}$ ]]; then
    seed=$(select_seed "")
fi
fetch() {
    local url=$1 file=$2 sha=$3 tmp="$lab/download"
    if [[ ! -f "$cache/$file" ]]; then
        curl --proto '=https' --proto-redir '=https' --max-time 900 -fsSL --retry 3 "$url" -o "$tmp"
        echo "$sha  $tmp" | shasum -a 256 -c - >/dev/null
        mv "$tmp" "$cache/$file"
    fi
    [[ ! -L "$cache/$file" && -O "$cache/$file" ]]
    (cd "$cache"; echo "$sha  $file" | shasum -a 256 -c - >/dev/null)
}
guest() { lima shell --workdir /tmp ci -- "$@"; }
# shellcheck disable=SC2016
worker() { guest sudo -n -u ciworker -H bash -ec 'umask go-w; cd /opt/actions-runner; export PATH="$HOME/.cargo/bin:/usr/local/go/bin:/usr/local/bin:$PATH"; exec "$@"' _ "$@"; }
# Start a guest from Ubuntu's verified release or from a stopped disk of ours,
# then check its boundary before any package, bundle, token or job enters it.
boot() {
    rm -f "$lab/base.img"
    ln -s "$1" "$lab/base.img"
    cat >"$lab/ci.yaml" <<VM
vmType: vz
arch: aarch64
images:
- location: "$lab/base.img"
  arch: aarch64
mounts: []
ssh:
  loadDotSSHPubKeys: false
  forwardAgent: false
containerd:
  system: false
  user: false
portForwards:
- guestIP: "0.0.0.0"
  guestIPMustBeZero: false
  guestPortRange: [1, 65535]
  ignore: true
VM
    if [[ $RUNSKI_ROSETTA == 1 ]]; then
        cat >>"$lab/ci.yaml" <<'ROSETTA'
vmOpts:
  vz:
    rosetta:
      enabled: true
      binfmt: true
ROSETTA
    fi
    if [[ -e "$LIMA_HOME/_disks/warm/datadisk" ]]; then
        printf 'additionalDisks:\n- name: warm\n  format: false\n' >>"$lab/ci.yaml"
    fi
    lima create -y --name ci --cpus "$cpus" --memory "$memory" --disk "$disk" --mount-none "$lab/ci.yaml"
    lima start -y ci
    guest bash -se -- "$RUNSKI_ROSETTA" <<'GUEST'
set -euo pipefail
test "$(uname -m)" = aarch64
test -z "${SSH_AUTH_SOCK:-}"
# Keep ordinary host shares disabled. VZ's synthetic translation share is
# the only exception, only when explicitly requested by the operator.
shares=$(findmnt -rn -o SOURCE,TARGET,FSTYPE | awk '$3 == "virtiofs" || $3 == "9p"')
if [[ $1 == 1 ]]; then
    test "$shares" = "vz-rosetta /mnt/lima-rosetta virtiofs"
    sudo -n mount -o remount,ro /mnt/lima-rosetta
    findmnt -rn -M /mnt/lima-rosetta -O ro >/dev/null
    handler=/proc/sys/fs/binfmt_misc/rosetta
    grep -Fxq enabled "$handler"
    grep -Fxq 'interpreter /mnt/lima-rosetta/rosetta' "$handler"
    grep -Eq '^flags: [A-Z]*F' "$handler"
else
    test -z "$shares"
fi
GUEST
}
provision() {
fetch https://github.com/actions/runner/releases/download/v2.339.1/actions-runner-linux-arm64-2.339.1.tar.gz runner-2.339.1.tgz e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0
fetch https://cloud-images.ubuntu.com/releases/noble/release-20261017/ubuntu-24.04-server-cloudimg-arm64.img noble-20261017.img 50e24e1fb79e89116e939d90aa7738f7af48c442fa1bc2510131e0b39c50348e
boot "$cache/noble-20261017.img"
guest bash -se <<'PACKAGES'
set -euo pipefail
# Unattended updates would compete with the only job for CPU and the dpkg lock.
sudo -n systemctl mask --now apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service
# Docker Hub limits how much one address can pull, and all guests share one.
# Google mirrors its popular images. Docker asks Docker Hub for every other.
sudo -n install -d /etc/docker
echo '{"registry-mirrors": ["https://mirror.gcr.io"]}' | sudo -n tee /etc/docker/daemon.json >/dev/null
sudo -n apt-get update -qq
sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
  ca-certificates curl git jq unzip zip zstd rsync libicu74 libssl3t64 libkrb5-3 \
  docker.io docker-buildx postgresql-client python3 python3-yaml build-essential libssl-dev pkg-config clang lld
sudo -n systemctl start docker
sudo -n useradd -m -s /bin/bash -G docker ciworker
sudo -n install -d -m 700 -o ciworker -g ciworker /opt/actions-runner
sudo -n -u ciworker -H docker info >/dev/null
PACKAGES
if [[ $profile == web ]]; then
    # Playwright's Ubuntu 24.04 ARM64 tools and Chromium libraries. Workflows
    # install their locked browser revision as the unprivileged runner user.
    guest bash -se <<'WEB'
set -euo pipefail
# Prevent the Redis package from starting a shared default instance.
sudo -n systemctl mask redis-server.service
sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
  redis-server redis-tools openssl iproute2 xvfb xauth fonts-noto-color-emoji fonts-unifont \
  libfontconfig1 libfreetype6 xfonts-cyrillic xfonts-scalable fonts-liberation fonts-ipafont-gothic \
  fonts-wqy-zenhei fonts-tlwg-loma-otf fonts-freefont-ttf libasound2t64 libatk-bridge2.0-0t64 \
  libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 \
  libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
  libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2
test "$(systemctl show -p LoadState --value redis-server.service)" = masked
test "$(systemctl show -p ActiveState --value redis-server.service)" = inactive
listeners=$(ss -H -ltn 'sport = :6379')
test -z "$listeners"
sudo -n -H -u ciworker redis-server --version
sudo -n -H -u ciworker redis-cli --version
sudo -n -H -u ciworker openssl version
WEB
fi
guest sudo -n -H -u ciworker tar -xzf - -C /opt/actions-runner <"$cache/runner-2.339.1.tgz"
# GitHub's own archive of its most used actions. The runner takes an action from
# it when the exact commit matches, instead of downloading it again for each job.
fetch https://github.com/actions/action-versions/releases/download/v1.0.60/action-versions.tar.gz actions-1.0.60.tgz bb91db696916cd1a675d3626481e59688f4a9b006a62f57250c88c96d8c4537e
# shellcheck disable=SC2016
guest sudo -n -H -u ciworker bash -ec 'cd /opt/actions-runner; mkdir archives; tar -xzf - -C archives; echo "ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=$PWD/archives" >>.env' \
    <"$cache/actions-1.0.60.tgz"
if [[ $profile == rust || $profile == web ]]; then
    fetch https://nodejs.org/dist/v22.23.0/node-v22.23.0-linux-arm64.tar.xz node-22.23.0.txz 4018815ac1bed4f18208901bbde524fee881253b591ee7bc952660e69bd057af
    fetch https://go.dev/dl/go1.27.5.linux-arm64.tar.gz go-1.27.5.tgz 6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb
    fetch https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-0.9.152/cargo-nextest-0.9.152-aarch64-unknown-linux-gnu.tar.gz nextest-0.9.152.tgz ca1f81a5b86533eb45ab97e0064aa88e925e53aab9a698ca6331a7cad1f85f07
    fetch https://static.rust-lang.org/rustup/archive/1.29.3/aarch64-unknown-linux-gnu/rustup-init rustup-1.29.3 9f608c142e0e38a78957d0661ba1dfaf0b6fb37184cfaa4b9a0aa57af6184282
    # Only verified immutable tools cross the boundary. No writable host mounts.
    # shellcheck disable=SC2016
    COPYFILE_DISABLE=1 tar -cf - -C "$cache" node-22.23.0.txz go-1.27.5.tgz nextest-0.9.152.tgz rustup-1.29.3 |
        guest bash -ec 'umask 077; mkdir "$HOME/packages"; tar -C "$HOME/packages" -xf -'
    guest bash -se -- "${rust:-stable}" <<'RUST'
set -euo pipefail
cd "$HOME/packages"
sudo -n tar -C /usr/local --strip-components=1 -xJf node-22.23.0.txz
sudo -n tar -C /usr/local -xzf go-1.27.5.tgz
sudo -n tar -C /usr/local/bin -xzf nextest-0.9.152.tgz cargo-nextest
sudo -n install -m 755 rustup-1.29.3 /usr/local/bin/rustup-init
components=rustfmt,clippy
if [[ $1 != stable ]]; then components+=,rustc-dev; fi
sudo -n -u ciworker -H /usr/local/bin/rustup-init -y --no-modify-path --default-toolchain "$1" --profile minimal --component "$components"
rm -rf "$HOME/packages"
RUST
fi
if [[ -n $seed && $(select_seed "$lab/seed.tgz") != "$seed" ]]; then
    echo "The prewarm bundle changed during provisioning" >&2
    exit 1
fi
if [[ -n $seed && $profile == web ]]; then
    # Only the outer archive is opened here. Yarn verifies individual
    # tarballs against the job's own lockfile. No guest can update the seed.
    # shellcheck disable=SC2016
    worker bash -ec 'umask 077; cat > "$HOME/mirror.tar"' <"$lab/seed.tgz"
    worker bash -se -- "${seed% *}" <<'PREPARE_YARN'
set -euo pipefail
umask 077
cd "$HOME"
echo "$1  mirror.tar" | sha256sum -c -
python3 -IB - <<'UNPACK_YARN'
import pathlib, re, shutil, tarfile

folder = pathlib.Path(".local/share/runski/yarn-mirror")
folder.mkdir(parents=True)
with tarfile.open("mirror.tar", "r:") as archive:
    for member in archive:
        if not member.isfile() or not re.fullmatch(r"@?[a-zA-Z0-9_.+-]+\.tgz", member.name):
            raise SystemExit("Unexpected Yarn mirror entry")
        with archive.extractfile(member) as source, (folder / member.name).open("xb") as dest:
            shutil.copyfileobj(source, dest)
UNPACK_YARN
rm -f mirror.tar
PREPARE_YARN
elif [[ -n $seed ]]; then
    # No host mount, source checkout, token or root shell in this step.
    # shellcheck disable=SC2016
    worker bash -ec 'umask 077; cat > "$HOME/seed.tgz"' <"$lab/seed.tgz"
    worker bash -se -- "$rust" "${seed% *}" "${seed#* }" <<'PREPARE_RUST'
set -euo pipefail
umask 077
cd "$HOME"
echo "$2  seed.tgz" | sha256sum -c -
area="$HOME/.local/share/runski"
mkdir -p "$area"
stage=$(mktemp -d)
trap 'rm -rf "$stage"; rm -f "$HOME/seed.tgz"' EXIT
tar --no-same-owner --no-same-permissions -xzf seed.tgz -C "$stage"
python3 -IB "$stage/driver/build.py" --version "$1" --prepare-image
mv "$stage/cargo" "$area/cargo-seed"
cd "$area/cargo-seed"
export CARGO_HOME="$PWD"
python3 -IB - "$3" "$(rustup which --toolchain "$1" cargo)" <<'PREPARE_REGISTRY'
from pathlib import Path
import re, subprocess, sys

mode, cargo = sys.argv[1:]
registry = "index.crates.io-1949cf8c6b5b557f"
packages = sorted((Path("registry/cache") / registry).glob("*.crate"))
if len(packages) != int(Path(".runski-seed").read_text()):
    raise SystemExit("Incomplete public crate archive set")
count = 0
if mode == "unpack":
    for package in packages:
        match = re.fullmatch(r"([a-zA-Z0-9_-]+?)-(\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?)", package.stem)
        if not match:
            raise SystemExit("Unexpected crate archive name")
        result = subprocess.run([cargo, "info", "--offline", "--registry", "crates-io",
                                 "@".join(match.groups())], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
        if result.returncode == 101 and b"could not find" in result.stderr:
            continue  # Keep locked, yanked versions as archives for Cargo.
        result.check_returncode()
        path = Path("registry/src") / registry / package.stem
        if not all((path / f).is_file() for f in ("Cargo.toml", ".cargo-ok")):
            raise SystemExit("Incomplete Cargo extraction")
        count += 1
print(f"Prepared {len(packages)} public crate archives, unpacked {count}")
PREPARE_REGISTRY
# Plain Cargo jobs use the default home. Copy only the registry, keeping
# rustup's tools and any action-specific Cargo settings separate.
mkdir -p "$HOME/.cargo/registry"
cp -a --reflink=auto registry/. "$HOME/.cargo/registry/"
PREPARE_RUST
fi
}
# Leave no machine identity, host key or login in a stopped disk.
seal() {
    guest sudo -n bash -se <<'SEAL'
set -euo pipefail
apt-get clean
rm -f /etc/ssh/ssh_host_* /home/*/.ssh/authorized_keys
cloud-init clean --logs --machine-id >/dev/null
journalctl -q --rotate
journalctl -q --vacuum-time=1s
fstrim -a
sync
SEAL
    lima stop ci
}
# Use a prepared disk for a week at most, so guests keep receiving updates
# even without a refresh. cp -c shares its blocks instead of copying them.
clone_image() {
    [[ -n $(find "$images" -name "$key.raw" -type f -mtime -7) ]] &&
        cp -c "$images/$key.raw" "$lab/start.raw"
}
build_image() {
    echo "Preparing a guest disk for profile $profile"
    provision
    seal
    cp -c "$LIMA_HOME/ci/disk" "$images/$key.new"
    touch "$images/$key.new"
    mv -f "$images/$key.new" "$images/$key.raw"
    remove_guest
    rm -f "$lab/seed.tgz"
    # Any older disk belongs to inputs or a version no longer in use.
    find "$images" -type f -mtime +8 -delete
}
# A pool's cache disk holds what its last verified job kept, or nothing yet.
# Each guest changes only its own copy.
attach_warm() {
    local saved="$cache/warm/${name%%.*}.raw" target="$LIMA_HOME/_disks/warm"
    mkdir -p "$target"
    if [[ -f $saved && $(stat -f %z "$saved") == $((warm * 1073741824)) ]]; then
        cp -c "$saved" "$target/datadisk"
    else
        mkfile -n "${warm}g" "$target/datadisk"
    fi
}
mount_warm() {
    guest sudo -n bash -se <<'MOUNT_WARM'
set -euo pipefail
disk=/dev/vdb store=/mnt/runski runner=/opt/actions-runner home=/home/ciworker
label=$(blkid -p -s LABEL -o value "$disk" || [[ $? == 2 ]])
if [[ -z $label ]]; then
    test -z "$(lsblk -nro FSTYPE "$disk" | tr -d '[:space:]')"
    mkfs.ext4 -q -m 0 -E nodiscard,lazy_itable_init=1,lazy_journal_init=1 -L runski-warm "$disk"
else
    test "$label" = runski-warm
fi
systemctl stop docker.socket docker containerd
install -d -m 700 "$store"
mount -o noatime "$disk" "$store"
# Docker keeps layers with its engine and pulled images with containerd.
install -d -m 710 "$store/docker"
install -d -m 711 "$store/containerd"
install -d -o ciworker -g ciworker "$store/work" "$store/work/_warm" "$store/work/_cache" "$runner/_work"
mount --bind "$store/docker" /var/lib/docker
mount --bind "$store/containerd" /var/lib/containerd
# The workspace shares this mount, so a job can rename kept folders into place.
mount --bind "$store/work" "$runner/_work"
if [[ -d $home/.cache ]]; then cp -an "$home/.cache/." "$runner/_work/_cache/"; fi
rm -rf "$home/.cache"
ln -s "$runner/_work/_cache" "$home/.cache"
echo "RUNSKI_WARM=$runner/_work/_warm" >>"$runner/.env"
chown -h ciworker:ciworker "$home/.cache" "$runner/.env"
systemctl start docker
MOUNT_WARM
}
# A job can ask to keep its cache disk. Asking grants nothing. The coordinator
# accepts the disk only after it finds this exact guest's successful job in the
# workflow and on the branch its operator chose, then replaces the pool's copy.
offer_warm() {
    local request offers="$cache/warm/offers"
    request=$(worker head -c 64 /opt/actions-runner/_work/_warm/.offer 2>/dev/null || true)
    [[ $request =~ ^[1-9][0-9]{0,18}\ [1-9][0-9]{0,3}$ ]] || return 0
    # Never offer a disk that was not completely cleaned and detached.
    guest sudo -n bash -se <<'SCRUB' || return 0
set -euo pipefail
work=/mnt/runski/work
pkill -KILL -u ciworker || true
# Containers, volumes and build records belong to the finished job. Pulled
# images and build layers are what the next job can reuse.
docker ps -aq | xargs -r docker rm -f >/dev/null
docker volume ls -q | xargs -r docker volume rm -f >/dev/null
docker network prune -f >/dev/null
docker buildx history rm --all >/dev/null 2>&1 || true
systemctl stop docker.socket docker containerd
find "$work" -mindepth 1 -maxdepth 1 ! -name _warm ! -name _tool ! -name _cache -exec rm -rf {} +
rm -f "$work/_warm/.offer"
fstrim /mnt/runski
umount /opt/actions-runner/_work /var/lib/containerd /var/lib/docker /mnt/runski
sync
SCRUB
    lima stop --force ci
    mkdir -p "$offers"
    mv "$LIMA_HOME/_disks/warm/datadisk" "$offers/$name.raw"
    echo "$request" >"$offers/$name.new"
    mv "$offers/$name.new" "$offers/$name.offer"
    echo "Offered the cache disk of $name"
}
# The actions of this repository's workflows, kept by tools/action-archives.py.
# The runner takes one only for the exact commit that GitHub names, and
# downloads whatever is missing here.
give_actions() {
    local list=${repo#https://github.com/}
    list="$cache/actions/${list/\//.}.list"
    [[ -s $list ]] || return 0
    # shellcheck disable=SC2016
    COPYFILE_DISABLE=1 tar -cf - -C "$cache/actions" -T "$list" |
        worker bash -ec 'mkdir new; tar -xf - -C new; cp -a new/. archives/; rm -rf new' ||
        echo "Some actions for $name are missing. Its job downloads them" >&2
}
echo "Preparing a disposable Ubuntu ARM64 guest for $name"
fetch https://github.com/lima-vm/lima/releases/download/v2.3.1/lima-2.3.1-Darwin-arm64.tar.gz lima-2.3.1.tgz 79d2b6c357cfd1c4a93ead440d7f545c5b5e159d1c2090c4a2b418cfa4198bc1
tar -xzf "$cache/lima-2.3.1.tgz" -C "$lab/tools"
if [[ $mode == worker ]]; then
    provision
else
    images="$cache/images"
    mkdir -p "$images"
    # Every input of the disk, including this script and its pinned downloads.
    key=$(printf '%s\0' "$BASH_EXECUTION_STRING" "$USER" "$disk" "$profile" "$RUNSKI_ROSETTA" "$rust" "$seed" |
        shasum -a 256 | cut -c1-40)
    if [[ $mode == prepare ]] || ! clone_image; then
        # One guest builds a missing disk while the others wait for it.
        exec 9>"$images/$key.lock"
        /usr/bin/python3 -IB -c '
import fcntl, sys, time
for _ in range(1200):
    try:
        sys.exit(fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB))
    except BlockingIOError:
        time.sleep(1)
sys.exit("Timed out waiting for another prepared disk")'
        if [[ $mode == prepare ]]; then
            [[ -n $(find "$images" -name "$key.raw" -type f -mmin -1200) ]] || build_image
            echo "The prepared disk is current"
            exit 0
        fi
        clone_image || { build_image; clone_image; }
        exec 9>&-
    fi
    suspect="$images/$key.raw"
    if [[ $warm != 0 ]]; then attach_warm; fi
    boot "$lab/start.raw"
    rm -f "$lab/start.raw"
    if [[ $warm != 0 ]]; then
        suspect="$cache/warm/${name%%.*}.raw"
        mount_warm
    fi
    # shellcheck disable=SC2016
    worker bash -ec 'for _ in {1..60}; do if docker info >/dev/null 2>&1; then exit 0; fi; sleep 0.5; done; exit 1'
    suspect=
fi
give_actions
# shellcheck disable=SC2016
printf '%s\n' "$registration" | worker bash -ec '
    IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN
    export ACTIONS_RUNNER_INPUT_TOKEN
    ./config.sh --unattended --ephemeral --url "$1" --name "$2" --labels "$3" --work _work
' _ "$repo" "$name" "$labels"
unset registration
echo "Registered $name for one job"
worker timeout --signal=INT --kill-after=60 "${lifetime}m" ./run.sh &
pid=$!
wait "$pid"
if [[ $warm != 0 ]]; then offer_warm; fi
"""#
}
