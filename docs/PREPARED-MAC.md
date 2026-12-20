# Preparing a disposable Rust runner image

Start with the [single-job macOS guest setup](MACOS-VM.md) and a private
operator account. Keep the pool's original registry digest in its configuration.
The optional local image is specific to a Rust pool on one host. A different
upstream digest uses the stock path until the operator prepares it again.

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
