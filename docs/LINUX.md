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
