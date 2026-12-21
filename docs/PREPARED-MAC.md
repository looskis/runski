# Preparing a disposable Rust runner image

Start with the [single-job macOS guest setup](MACOS-VM.md) and a private
operator account. Keep the pool's original registry digest in its configuration.
The optional local image is specific to a Rust pool on one host. A different
upstream digest uses the stock path until the operator prepares it again.

[The Studio installer](STUDIO.md) prepares and selects the base image of each
Rust pool by itself. Use this page for other setups and for the optional
Rust bundle.

## Prepare and verify

Use a host with room to run a temporary 6 CPU, 12 GiB guest during preparation.
If there is no spare capacity, drain the pool first. Run as the operator who
owns the Tart storage. Install the reviewed supervisor as described in the
setup guide. The example below uses the same registry pin as that guide.

```bash
umask 077
root="$HOME/.local/share/runski"
image=ghcr.io/cirruslabs/macos-tahoe-xcode@sha256:923c98d32e40ffadb6e6815a9722124b7a57bdf7d7763a708a2b28d1970831bd
"$root/macos-worker.sh" --prepare-image mac-ci "$image" </dev/null
```

The command creates a clean clone from the digest, installs Rust 1.95.0,
rustfmt, Clippy, rustc-dev, the iPhone target, Node 24, ripgrep and dpkg and
downloads the pinned GitHub runner archive. It stops that VM, boots a second
disposable clone, verifies the tools and runner archive, extracts the runner
and deletes the second clone. The base receives no repository checkout,
job, registration or operator token. Preparation prints a private JSON
receipt only after verification. Keep the base stopped and dedicated to
cloning. Never promote a used runner disk.

## Optional Rust driver and public crate archives

Select a verified Rust base using the instructions below before extending it.
On a trusted machine with Python 3.11 or later, prepare the bundle from a
reviewed Runski checkout. Fetch dependencies for the target platforms into
a trusted Cargo home using the application's locked manifests. Repeat
`--lock` for independent workspaces. The builder includes the six driver
inputs, public crates.io archives whose checksums match the lockfiles,
and available sparse index entries for all locked public names, including
dependencies for other targets. It excludes app source,
lockfiles, extracted crates, compiled targets, private registries and
Cargo credentials. Missing archives are ordinary cache misses.

```bash
umask 077
python3 -IB tools/rust-bundle.py --out "$HOME/rust-bundle.tgz" \
  --lock /absolute/path/to/Cargo.lock
shasum -a 256 "$HOME/rust-bundle.tgz"
```

Transfer only this private archive and the reviewed supervisor to the
operator Mac, verify the checksum and use an absolute path. The bundle
contains code that runs inside the image builder. Never accept a bundle
from a PR, a job artifact or a used VM. Allow capacity for one additional
guest during assembly. With the same pool and digest used to prepare the
original image, run the following with the matching supervisor.

```bash
chmod 600 "$HOME/rust-bundle.tgz"
"$root/macos-worker.sh" --extend-rust-image "$pool" "$image" "$HOME/rust-bundle.tgz" </dev/null
```

Append `--unpack` before the input redirection to unpack the public
archives on the build guest. Cargo 1.95 runs `cargo info --offline` once
per exact locked version in the seed directory. This takes additional
image storage and preparation time. It runs no package builds. A second
guest checks the recorded set of extracted manifests and Cargo's
completion markers. If Cargo cannot find a particular version offline
(for example, a yanked version in a lockfile), its verified archive
remains available to the locked build. The command reports that count
and fails if no archives could be unpacked. The ordinary job can still
go online to resolve new dependencies.

The command clones the selected stopped base, checks the transfer digest,
builds and verifies the driver, then checks reuse and archive count on a
second disposable boot. It emits a new receipt without changing the active
selection. Select that receipt as described below before the next standby
starts. Enable `prebuilt: 'true'` and/or `registry-seed: 'true'` in the
[Rust action](../accelerators/rust/README.md). Pin that action to the same
builder sources. Each job uses its own clone, and both options fall back
to normal preparation when unavailable. Rebuild the bundle after changing
the driver or to refresh the cached crates. Remove the staging archive when
installation is complete.

## Switch and revert

Use the exact receipt printed by the previous command. Set the pool identifier
to match the fleet configuration. The supervisor reads the selection for
each new lease. To change a selection, save its previous file first.

```bash
pool=mac-ci
receipt="$root/runski-base-REPLACE_WITH_THE_VERIFIED_ID.json"
selector="$root/prepared-$pool.json"
tmp=$(mktemp "$root/.selection.XXXXXXXX")
install -m 600 "$receipt" "$tmp" && mv -f "$tmp" "$selector"
```

A mismatched pool, invalid selector or missing local base blocks the launch.
Move the selector aside to return to the stock image or atomically restore
the previous selection. Leave any running clone to finish its lease. Rebuild
the image when changing the runner digest or toolchain. The stock path
continues to download and verify the runner on each launch.

The local macOS coordinator watches for a completed supervisor after the
initial provisioning interval. It still checks the cleanup acknowledgement
and remote registration before replacement. The pool retains its configured
capacity. A single slot runs one VM job at a time.

## Optional standby for a single job slot

A local Mac pool can prepare its next VM while the current job runs. Enable
this only on hosts that have room for two booted macOS guests, including the
extra guest's memory, storage and startup activity. Both guests use the pool's
configured CPU and memory settings. There is still only one job slot. The
default waits for teardown before booting the next VM.

Install the matching supervisor and coordinator together. For the example
pool above, add the following option to the coordinator invocation.

```bash
python3 -I -B tools/fleet.py "$HOME/.runski-fleet/apps/mac-ci.json" \
    --local --serve --retire-expired --prewarm-macos
```

When generating LaunchAgents, pass `--retire-expired --prewarm-macos mac-ci`
to `tools/local-agents.py`. Keep any existing reboot-recovery and publisher
settings. Switch the pool only after its current job completes.

1. A runner that GitHub reports as online and busy can start
   one fresh Tart clone under a private `.standby` reservation. It boots
   from the configured base and prepares the runner without a checkout,
   registration token or work listener. Discovery publishes active slots only.
2. The coordinator waits for the old supervisor's cleanup acknowledgement
   and for a fresh GitHub inventory without the previous registration. It
   checks the standby reservation and promotes that exact child using its
   original pipe. Only then can the new VM register and accept a job.
3. When the coordinator stops, an unpromoted guest is discarded. Closing
   the empty registration pipe cancels a waiting guest. A same-boot orphan
   reservation requires inspection before restart. After a verified host
   reboot, the optional reboot recovery path archives an old standby record
   separately. It never claims the old guest or grants it registration.

To return to serial boot, drain the job and remove the opt-in flag from the
pool's launch arguments. A prepared image can still be used without standby.
