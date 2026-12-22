# Linux jobs on Apple Silicon

`runski linux` runs one GitHub Actions job in a new Ubuntu 24.04 ARM64
virtual machine. The Mac supervises the VM. GitHub's official Linux runner
registers from inside it, so GitHub delivers the original job and handles
its services, actions, caches and artifacts. No changes to the Linux job
commands are required if the toolchain and architecture are compatible.

## Start a worker

Use a dedicated non-root account on an Apple Silicon Mac with virtualization
support, sufficient disk space and network access. The GitHub CLI below runs
on the trusted coordinator. Keep SSH connected. The server must have the
compiled Runski executable installed under the operator's account.

```bash
set -o pipefail
gh api -X POST repos/acme/app/actions/runners/registration-token --jq .token |
  ssh -T -o StrictHostKeyChecking=yes -o ForwardAgent=no studio \
    '~/.local/bin/runski linux --url https://github.com/acme/app --name studio-linux-01 --profile rust'
```

Each invocation needs a unique name and a fresh short-lived repository
registration token on stdin. Only GitHub.com repository URLs are supported.
Use [the fleet coordinator](FLEET.md) to maintain a pool across several
machines. A single idle VM can accept one job. The next job requires a new VM.

Use one of these labels after registration. GitHub supplies the usual
self-hosted, Linux and ARM64 labels too.

```yaml
runs-on: runski-linux-arm64
```

For Rust jobs requiring the optional toolset, require all the labels.

```yaml
runs-on: [self-hosted, Linux, ARM64, runski-linux-arm64, runski-rust]
```

The `base` profile includes a guest Docker daemon with Buildx, Git,
OpenSSH client, PostgreSQL client, Python, jq, zstd, clang and basic build tools.
`--profile rust` adds rustup with stable Rust, Clippy, rustfmt, cargo-nextest,
Node and Go. Pin project toolchains in the workflow or repository. This is
an ARM64 machine, so select ARM-compatible service images and actions. For
native artifacts, use the same architecture and working directory for
every consumer, including partial reruns. Leave an x64-only job on a
compatible hosted runner. A Mac runner cannot claim a Linux job on its behalf.

## Start from a prepared disk

Installing Ubuntu's packages, Docker and the toolchain takes one to three
minutes for every guest. With `--prepared`, or `"prepared": true` in a
[fleet file](FLEET.md#configuration), the first guest builds a clean disk once
and every later guest starts from an instant copy of it.

```bash
runski linux --prepare-only --profile rust --name build.0123456789abcdef0123 \
  --url https://github.com/acme/app </dev/null
```

The disk contains no registration, repository, job or credential, and it is
never written again after its build. Its name covers everything that went
into it, including the Ubuntu image, the runner version, the profile and any
prewarm bundle, so a change builds a new disk. For security updates, a local
pool rebuilds its disk every night while it has no job. Otherwise the next
guest rebuilds a disk that is a week old. A disk that fails to start is
deleted, and the next guest builds a new one. Disks are in
`~/Library/Caches/dev.runski/linux/images`.

A prepared pool can also [keep caches between jobs](STUDIO.md#keep-caches-between-jobs).

## Actions and images that are already there

Every guest has GitHub's
[archive of its most used actions](https://github.com/actions/action-versions),
such as `actions/checkout` and `actions/cache`. A job that uses one of the
archived commits starts without downloading it. The runner still asks GitHub
which commit a tag means, so a moved tag is followed as usual.

For all other public actions, run
`python3 tools/action-archives.py --serve owner/repository` on the Mac. It
reads the workflows on the default branch every 20 minutes and keeps the
exact commits that they use, including those inside composite actions. Each
guest receives its own repository's part before it registers. A job downloads
only what is missing, such as a version that a pull request just introduced.
[One Mac for several repositories](STUDIO.md) runs this service for you.

Docker in a guest pulls the popular images of Docker Hub from
[Google's mirror](https://cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images),
because Docker Hub limits how much one address can pull. Every other image
comes from Docker Hub itself.

## Build amd64 images on Apple Silicon

Use a dedicated Linux pool for jobs that must execute amd64 binaries. On
a Mac with Rosetta for Linux already installed, pass `--rosetta` to
`runski linux` or set `"rosetta": true` in a Linux fleet configuration.
Check availability before starting the pool. This command should print
`true` on the operator Mac.

```bash
swift -e 'import Virtualization; print(VZLinuxRosettaDirectoryShare.availability == .installed)'
```

The option is off by default. Runski never installs Rosetta or accepts
its license. An opted-in worker requires the translation service and
checks the Linux binfmt handler before registration. Only Apple's
synthetic translator share is allowed, mounted read-only in the guest.
Host directories, credentials and SSH agents remain unavailable.

The guest is still Linux ARM64. Use its reserved `runski-rosetta` label
and explicitly select the image architecture. No additional QEMU
installer is needed.

```yaml
runs-on: [self-hosted, Linux, ARM64, runski-linux-arm64, runski-rosetta]
steps:
  - uses: actions/checkout@v4
  - run: docker build --platform linux/amd64 -t app:ci .
  - run: test "$(docker image inspect app:ci --format '{{.Architecture}}')" = amd64
```

To opt out, drain the pool, remove the option and adjust any workflow
that requires the label. Do not advertise x64 for these workers.

## Prewarm a Rust pool

To install the compiler and its development libraries before registration,
create a pin on the operator Mac. Replace `build` with the fleet pool name.
Use the same full stable version as the workflow.

```bash
set -eu
umask 077
dir="$HOME/.local/share/runski/prewarm"
mkdir -p "$dir"
tmp=$(mktemp "$dir/.pin.XXXXXXXX")
printf '%s\n' '1.100.0' > "$tmp"
mv "$tmp" "$dir/build.rust-toolchain"
```

Runski reads the file for Linux `rust` workers named
`<pool>.<20 lowercase hexadecimal digits>`. Other profiles and names
ignore it. A missing pin uses stable Rust with Clippy and rustfmt as usual.
A valid pin selects that exact version and adds `rustc-dev`. Keep the
workflow's own toolchain check so existing guests and fallback hosts
still install what they need. Prewarming moves the download into VM
preparation and can increase the time needed to replace a worker.

The account must own every directory from its home through `prewarm`.
Keep them free of group and other write access. Set `prewarm` to 0700
and the regular file to 0600. Links, malformed versions and insecure
permissions stop provisioning. Remove the pin to restore the default for
new workers. No running guest or runner label is changed.

### Prepare the Rust driver and public crates

Optionally add a bundle to a pinned Rust pool running 1.95.0 or 1.100.0.
This moves driver compilation and public dependency preparation into
guest startup, before registration. It adds work to VM replacement.
Measure both job duration and queue time.

Build the bundle on a trusted machine with Python 3.11 or later from a
reviewed Runski checkout. Use the same revision for the Rust accelerator.
Populate a private Cargo home from the application's trusted lockfiles
first. Include Linux dependencies even if preparing on another platform.
Repeat `--lock` for additional workspaces.

```bash
umask 077
python3 -IB tools/rust-bundle.py --out "$HOME/rust-bundle.tgz" \
  --lock /absolute/path/to/Cargo.lock
shasum -a 256 "$HOME/rust-bundle.tgz"
```

The registry-only archive includes six reviewed driver inputs, checksummed public
crate archives and available crates.io index metadata. It contains no
application checkout, extracted host package tree or host Cargo config.
Missing crates can still be downloaded normally. Never install a PR
artifact, a used VM's files or a job cache as an operator bundle.

On the operator Mac, verify the transferred archive against the digest
recorded at creation and use the same private directory and pool name
as the toolchain pin. For example, with `expected` set to the trusted
digest and the toolchain pin installed for `build`, run the following.

```bash
set -eu
umask 077
dir="$HOME/.local/share/runski/prewarm"
cd "$HOME"
printf '%s  rust-bundle.tgz\n' "$expected" | shasum -a 256 -c -
tmp=$(mktemp "$dir/.archive.XXXXXXXX")
install -m 600 rust-bundle.tgz "$tmp"
mv "$tmp" "$dir/rust-bundle-$expected.tgz"
tmp=$(mktemp "$dir/.selector.XXXXXXXX")
printf '%s\n' "$expected" > "$tmp"
mv "$tmp" "$dir/build.rust-bundle"
```

The optional second line of the selector is `unpack`. This runs offline
`cargo info` for each exact version as the guest's job user to unpack
public archives before registration. If an exact version is unavailable
to offline lookup, its archive remains available for the locked build.
Omit that line for a faster archive-only bootstrap. Multiple pools may
use separate selector files pointing to the same digest. The selector
and bundle must be private, operator-owned regular files with no links.

The host verifies the digest of a private copy before starting the VM.
The unregistered guest verifies it again, builds and tests the driver
as `ciworker`, and makes the public registry available both to ordinary
Cargo commands and to the [Rust accelerator](../accelerators/rust/README.md).
Use `prebuilt: 'true'` to request the driver and `registry-seed: 'true'`
for the accelerator's prepared registry path. The job still validates
driver and toolchain identity. An absent selector keeps normal provisioning.
A selected but unreadable, mismatched or malformed bundle fails closed
before registration. To roll back, remove only the pool's `.rust-bundle`
selector. Keep its toolchain pin to continue prewarming the compiler.

### Optional local test dependencies

On Linux, a dedicated pool can place precompiled test dependencies in each
fresh VM. Set `cache: local` in the [Rust action](../accelerators/rust/README.md).
A matching guest moves its own prepared target into a clean checkout before
Cargo runs. A miss builds normally without downloading a remote target cache.
This adds transfer, disk and provisioning costs to *every* VM in that pool.
Measure replacement time too. Keep the registry-only bundle for rollback.

Every job in the pool can read the bundle. Dedicate the pool to one
repository and trust boundary. Treat the bundle as executable toolchain input. Only a trusted operator
should build it, in an isolated Linux ARM64 VM that has never accepted jobs.
Use the pool's exact OS packages, user, Rust tools and runner paths. Do not
provide any credentials or host mounts. Use a reviewed workspace with a
locked public dependency graph and no external path dependencies. Prefer
a skeleton with the same manifests, lock, toolchain, feature flags and
target names, replacing workspace code with inert source files. Do not
include application build scripts, secrets or customer data.

For example, in the unregistered builder install a registry-only seed first.
Set `RUNSKI` to a reviewed Runski checkout. Use an empty job temp directory
and a clean workspace at the same absolute paths as the future job. Match
the action inputs, profile environment and repository below to the caller.
The shell example assumes Bash, GNU tools and a fresh guest with the Rust
driver already prepared.

```bash
set -euo pipefail
umask 077
export GITHUB_REPOSITORY=example/project GITHUB_WORKSPACE=/opt/actions-runner/_work/project/project
export RUNNER_TEMP=/opt/actions-runner/_work/_temp
export GITHUB_ACTION_PATH="$RUNSKI/accelerators/rust"
export GITHUB_OUTPUT=$(mktemp) GITHUB_ENV=$(mktemp)
export DRIVER_CACHE=local DRIVER_CACHE_SCOPE=tests DRIVER_VERSION=1.100.0
export DRIVER_PACKAGE=example DRIVER_CRATE='' DRIVER_THREADS=16 DRIVER_JOBS=20
export DRIVER_TEST_CRATES='' DRIVER_TEST_THREADS=4
export DRIVER_LLD=true DRIVER_DEPS=true DRIVER_PREBUILT=true DRIVER_REGISTRY_SEED=true
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0
cd "$GITHUB_WORKSPACE"
bash "$GITHUB_ACTION_PATH/setup.sh"
grep -qx local-hit=false "$GITHUB_OUTPUT"
id=$(sed -n 's/^local-id=//p' "$GITHUB_OUTPUT")
while IFS= read -r setting; do export "$setting"; done < "$GITHUB_ENV"
cargo test --workspace --frozen --no-run
python3 -IB "$GITHUB_ACTION_PATH/cache.py" prune
# Verify that target/debug holds only dependencies before packaging.
python3 -IB "$RUNSKI/tools/rust-bundle.py" --out "$HOME/dependencies.tgz" \
  --lock "$PWD/Cargo.lock" --cargo-home "$HOME/.local/share/runski/cargo-seed" \
  --local-id "$id" --pruned-target "$PWD/target"
sha256sum "$HOME/dependencies.tgz"
```

The packer adds regular files below the explicitly supplied `target/debug`
and rejects links. It cannot determine which outputs belong to the project.
Review the pruned tree and the final archive. Pin it with the private selector
and digest procedure above. Never install an archive received from a workflow.
Refresh on input changes, and remove the selector or restore the previous
digest if the extra preparation cost outweighs the compile time saved.

## Browser and Redis jobs

Use `--profile web` (or `"profile": "web"` in a Linux fleet pool) to add
OpenSSL, Redis server and CLI binaries, Xvfb, fonts and the Ubuntu 24.04
ARM64 runtime libraries for Playwright Chromium. This profile includes
the Rust toolset. The dedicated `runski-web` label keeps these guests
separate from `runski-rust` capacity. Target the web pool explicitly.

```yaml
runs-on: [self-hosted, Linux, ARM64, runski-linux-arm64, runski-web]
```

Install the browser revision pinned by your project as the job user, for
example with `pnpm exec playwright install chromium` after installing
the locked dependencies. Reserve `--with-deps` for hosted runners that can
install system packages. The job user has no sudo grant. The web profile
does not install Firefox or WebKit dependencies.

The Redis system service is masked before package installation. Provisioning
checks that port 6379 is free. Start your own disposable `redis-server`
bound to loopback and stop it after the test. The VM is deleted after the job.

### Optional Yarn Classic mirror

For a web pool, prepare public dependency tarballs once on the trusted
operator machine. The [bundle builder](../tools/yarn-bundle.py) reads
reviewed Yarn v1 lockfiles, downloads only public npm registry packages
with SHA-512 integrity entries and verifies their contents. It does not
run an install or read npm credentials. Other sources, including private
registries, are fetched by the job as usual.

```bash
set -euo pipefail
umask 077
dir="$HOME/.local/share/runski/prewarm"
mkdir -p "$dir"
chmod 700 "$dir"
stage=$(mktemp -d "$dir/.yarn.XXXXXXXX")
python3 -IB tools/yarn-bundle.py --lock /trusted/app/yarn.lock --out "$stage/mirror.tar"
digest=$(shasum -a 256 "$stage/mirror.tar" | cut -d' ' -f1)
mv "$stage/mirror.tar" "$dir/yarn-bundle-$digest.tar"
printf '%s\n' "$digest" > "$stage/pin"
mv "$stage/pin" "$dir/web-ci.yarn-bundle"
rmdir "$stage"
```

Use the actual pool name in place of `web-ci`. The ownership and mode
requirements are the same as for Rust bundles. Repeat `--lock` to include
more workspaces. Never install a bundle, cache or pin supplied by a job.
Before registration each fresh guest receives a private copy, verifies
the bundle digest and unpacks only the outer archive. The extra transfer
counts toward VM replacement time. Nothing is mounted or written back.

In a workflow using the web pool, opt in to the mirror when present.
Yarn still checks the job's own lockfile. No offline-only flag is needed.

```bash
mirror="$HOME/.local/share/runski/yarn-mirror"
if [[ -d $mirror ]]; then export YARN_YARN_OFFLINE_MIRROR="$mirror"; fi
yarn install --frozen-lockfile
```

Remove the pool's `.yarn-bundle` pin to disable seeding for new workers.

## Limits and lifecycle

* Defaults are 4 CPUs, 8 GiB RAM and a 60 GiB sparse disk. Override with
  `--cpus`, `--memory` and `--disk` per VM. Budget across all local slots.
* `--lifetime` bounds listening plus execution in minutes, default 120.
  Allow enough time for dependencies and the workflow timeout. Provisioning
  happens before that limit. A timeout can interrupt a running job.
* The operator cache at `~/Library/Caches/dev.runski/linux` contains
  checksum-verified downloads. `--cache` accepts an absolute, private
  operator-owned directory. Guests never mount it. GitHub's cache service
  can reuse project dependencies through `actions/cache`. Include
  `runner.os`, `runner.arch`, toolchain and lockfile in compiled cache keys.
* Each guest has its own disk, Docker daemon and Linux workspace. No host
  directory, SSH agent, host Docker socket or automatic guest port forwards
  are provided. Inside the VM, Docker group access is privileged. The VM
  can reach the network. Keep internal services inaccessible to untrusted
  jobs. Protect the Mac and runner configuration from untrusted workflows.
* The VM uses a dedicated user and an ephemeral runner registration. The
  GitHub runner config receives the token via a transient environment variable,
  separate from the job process. A job result is authoritative in GitHub.
  The supervisor's status describes the listener and VM lifecycle.
* Normal exit and handled signals trigger shutdown and deletion. Check for
  the final cleanup acknowledgement. A machine crash, dropped SSH connection,
  or forced termination requires checking for leftover guests before reuse.
  If no job was assigned, an offline GitHub registration may remain. Verify
  the exact name and status before removing it through Actions settings.
  Inspect only the indicated private VM directory. Never prune other VMs.

The Ubuntu base image, Lima release and runner package have explicit digests
in `Sources/RunskiCore/Linux/Supervisor.swift`. Keep the runner current and
rotate image pins before upstream snapshots expire. Downloads fail closed
if their digests change.
