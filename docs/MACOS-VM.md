# Single-job macOS guests

The [fleet coordinator](FLEET.md) can keep an idle macOS VM on an Apple
Silicon host. Each job runs on GitHub's official ARM64 runner in a disposable
Tart clone. Use a dedicated repository and an operator-owned host account.
The GitHub runner connects outbound from the guest. Developers need normal
repository access and no SSH login, runner admin token or local selector key.

## Host setup

`tools/studio.py install` from [the Studio guide](STUDIO.md) does these steps
for you. To set up a pool by hand, continue here.

Install Command Line Tools for the host Python 3 interpreter. Review the
[image publisher](https://github.com/cirruslabs/macos-image-templates) and
use a pinned non-vanilla image with the guest agent, Xcode, Homebrew and a
non-root user. Allow space for the base download, clone and build. Check
the applicable macOS virtualization terms and host VM limits. The example
uses a single slot. From a reviewed checkout on the host, run the following
once in a fresh operator directory.

```bash
set -eu
umask 077
root="$HOME/.local/share/runski"
export TART_HOME="$root/tart" TART_NO_AUTO_PRUNE=1
mkdir -p "$TART_HOME"
test ! -e "$root/tart.app"
tmp=$(mktemp -d)
curl -fsSL --retry 3 https://github.com/cirruslabs/tart/releases/download/2.43.0/tart.tar.gz -o "$tmp/tart.tar.gz"
echo "5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411  $tmp/tart.tar.gz" | shasum -a 256 -c -
tar -C "$tmp" -xzf "$tmp/tart.tar.gz"
codesign --verify --deep --strict "$tmp/tart.app"
ditto "$tmp/tart.app" "$root/tart.app"
install -m 700 tools/macos-worker.sh "$root/macos-worker.sh"
"$root/tart.app/Contents/MacOS/tart" pull ghcr.io/cirruslabs/macos-tahoe-xcode@sha256:923c98d32e40ffadb6e6815a9722124b7a57bdf7d7763a708a2b28d1970831bd
```

## Coordinator

Choose a separate pool name and JSON file for each platform. Run the same
`--check`, `--once` or `--serve` commands as for [Linux](FLEET.md).

```json
{
  "repository": "example/app",
  "pool": "mac-ci",
  "platform": "macos",
  "image": "ghcr.io/cirruslabs/macos-tahoe-xcode@sha256:923c98d32e40ffadb6e6815a9722124b7a57bdf7d7763a708a2b28d1970831bd",
  "profile": "rust",
  "labels": ["mac-vm"],
  "hosts": [{"alias": "builder", "slots": 1, "cpus": 8, "memory": 24}]
}
```

Target the guest with `runs-on: [self-hosted, macOS, ARM64, runski-macos-arm64, runski-rust, mac-vm]`.
Use the repository's [signed picker](../actions/pick-runner/README.md)
for hosted fallback. Signed discovery reports aggregate platform counts.
Give every worker in that repository's macOS pool the same capabilities and
keep persistent host runners in a separate repository. The Rust profile
checks rustup. Install the project's toolchain and components in the job
or use a [verified local image](PREPARED-MAC.md) for repeatable builds.
Choose a thread count within the VM CPU allocation.

## Isolation and recovery

The supervisor disables clipboard, USB and audio sharing, uses the guest
agent for commands and passes a short-lived registration token through
stdin only during configuration. Neither host mounts nor SSH agent forwarding
are required. The VM has network access. Review the base image, restrict
network reachability and allow only trusted workflows. Labels do not limit
who can write workflows. Disposable guests do not protect secrets included
in a job or replace repository access controls.

The supervisor stops and deletes its exact clone after the runner exits or
its time budget expires. It emits `RUNSKI_MACOS_CLEAN=1` after deletion.
The coordinator records the lease until GitHub drops the registration.
After a disconnect, inspect the specific guest with `tart list` under the
same `TART_HOME` and reconcile the [lease](FLEET.md#shutdown-and-recovery)
before restarting. Preserve unrelated VMs and the pinned base image.
