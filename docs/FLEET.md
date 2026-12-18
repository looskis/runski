# Disposable workers on multiple Macs

Run [fleet.py](../tools/fleet.py) on one trusted coordinator with Python 3.9+,
OpenSSH and an authenticated GitHub CLI. The coordinator needs permission to
list and register runners on a single GitHub.com repository. Each SSH alias
must already identify a trusted Apple Silicon Mac with a verified host key,
batch login, and a compatible Runski binary at `~/.local/bin/runski` under a
dedicated non-root account for Linux guests. Check the prerequisites of
`runski linux` on every Linux worker host. For [macOS guests](MACOS-VM.md)
install the Tart supervisor on each host and use a separate pool with
`"platform": "macos"` and a digest-pinned image. The default is Linux.

## Configuration

Keep an operator-controlled JSON file outside any job workspace. Only hosts
listed here can receive a VM. Use a different pool name for each distinct
pool. Do not put credentials in this file.

```json
{
  "repository": "example/app",
  "pool": "rust-ci",
  "profile": "rust",
  "labels": ["pool-rust"],
  "idle": 2,
  "lifetime": 120,
  "hosts": [
    {"alias": "studio-a", "slots": 2, "cpus": 4, "memory": 8},
    {"alias": "studio-b", "slots": 2, "cpus": 4, "memory": 8}
  ]
}
```

`slots` bounds simultaneous guest supervisors for one host in this pool.
`cpus` and `memory` (GiB) apply **per guest** and default to 4 and 8.
This example allows four VMs, using up to 8 vCPUs and 16 GiB per Mac, plus
the host OS, cache and guest disks. Reserve headroom for all other workloads.
`lifetime` sets the worker's time limit in minutes after provisioning,
including queue and execution. It defaults to 120. `profile` defaults to
`rust`. Choose `base` for the smaller toolset. The labels list is optional.

```bash
python3 tools/fleet.py ~/fleet.json --check
python3 tools/fleet.py ~/fleet.json --once
```

Optionally pass `--ssh-config /absolute/path/to/config` to any of these commands
to use a dedicated operator-owned SSH configuration. This setting is accepted
only on the command line.

`--check` validates locally, with no writes or network activity. `--once`
starts one VM per configured slot, alternating between hosts, and waits for
those supervisors without replacing them. A successful process exit means
the supervisor finished cleanly. Check GitHub Actions for job outcomes.

For a replenishing pool, run this instead of `--once`:

```bash
python3 tools/fleet.py ~/fleet.json --serve
```

`--serve` targets `idle` available runners (default 1). Every 15 seconds the
coordinator checks GitHub for busy workers. Once a worker is busy another can
boot, up to each host's slot limit. Starting, undiscovered and offline
workers count as occupied slots and pending idle capacity. An inventory
failure pauses launches. Failed provisioning backs off per slot, from
10 seconds up to 5 minutes. Each replacement has a fresh name and token.

Target the example pool with a job label shared by the two Macs:

```yaml
runs-on: [self-hosted, linux, ARM64, runski-linux, runski-rust, pool-rust]
```

The Linux runner also carries `runski-linux-arm64`. Each guest runs one
GitHub job, including any declared services, and owns its own Docker daemon.
A generic `self-hosted` job may still match. Limit this to trusted repositories.
Keep caches and artifacts scoped to compatible architectures and trust levels.
The coordinator pipes a short-lived registration token over SSH to each Mac.
It forwards neither the SSH agent nor GitHub CLI credentials. Private
supervisor output is suppressed. The Linux supervisor must emit the final
cleanup acknowledgement `RUNSKI_LINUX_CLEAN=1`.

## Optional idle expiration cleanup

By default, an expired idle registration requires operator review. If you
want the coordinator to remove verified leftovers from its own live launches,
enable this explicitly for a replenishing pool.

```bash
python3 tools/fleet.py ~/fleet.json --serve --retire-expired
```

This requires permission to remove repository runners. A per-launch
random label links an observed GitHub runner ID to the local pool slot.
Removal requires an observed online idle registration, a confirmed guest
teardown with timeout status 124 after the lifetime elapsed, two offline
and non-busy observations at least 15 seconds apart, and a final matching
repository runner lookup by ID. Only that ID can be removed. The coordinator
waits for GitHub to stop listing the registration before reusing the slot.

A busy observation, identity mismatch, lost SSH, interrupted inventory,
stale observations or coordinator restart disables automatic removal for
that registration. Keep the normal recovery procedure for these cases.
The flag is unavailable with `--once` and cannot be enabled by the JSON file.

## Shutdown and recovery

Run one coordinator per pool. File locks are local. Different coordinator
accounts, aliases for the same Mac, or overlapping pools do not share a
physical capacity limit. Partition slots accordingly.

SIGINT or SIGTERM stops launches and terminates SSH connections. Interrupting
an active job may cancel it. A disconnected VM can still be running.
The coordinator reserves each slot on disk before launching SSH. Any
unconfirmed shutdown leaves a private `~/.runski-fleet/<pool>.<id>.active`
file containing just the repository and SSH alias. Further starts for this
pool are blocked until reconciled. A registration under the same pool prefix
with no matching local record also blocks replenishment.

In `--serve` mode, confirmed VM cleanup renames the reservation to
`<pool>.<id>.retired`. GitHub can still list a registration, especially
if a worker timed out before receiving a job. Only that slot pauses.
Other slots can accept work and replenish. The coordinator keeps the
record during inventory outages and across restarts. Once a successful
inventory no longer lists the exact name, it clears the record and makes
that slot eligible again, subject to any provisioning backoff. A run of
`--once` requires the full pool and refuses to start with a paused slot.

For a lingering retired registration, check its full name in the Actions
settings of the repository listed in the record. If it remains offline,
verify the corresponding guest has stopped and remove that one registration
in GitHub. Never delete an online or busy runner to clear a reservation.
Leave the record in place for the next inventory check. Reconcile affected
records before changing the repository, aliases or slot counts.

For an unconfirmed shutdown:

1. Check that no coordinator is still running this pool. Match the exact
   runner name from the reservation filename or coordinator log to the
   repository's Actions runner settings.
2. Inspect that Mac under its operator account. Let active work finish.
   Verify the matching supervisor and its guest have stopped. Clean up
   only a confirmed orphan's dedicated VM and files. Never clear all Lima
   instances or delete runners by name prefix.
3. If an exact matching registration remains offline after teardown, remove
   it in the repository's runner settings. Unconfirmed shutdowns never trigger automatic deletion. Remove only the corresponding resolved `.active` file and
   restart the coordinator. The empty `.lock` file can stay in place.

Run `python3 -B Tests/CLI/fleet-test.py` for offline tests with mocked SSH and
GitHub calls.

## Signed discovery for private repositories

To keep GitHub administration tokens out of workflows, run a publisher on
a trusted Mac coordinator alongside the fleet. Use an authenticated GitHub
CLI with access to that private repository's runners, Actions secrets and
repository variables. Build the current Runski CLI and put it on the
coordinator PATH. Use the canonical repository spelling, including case.

```bash
runski discovery install --repo acme/app
python3 -I -B tools/publish-capacity.py acme/app
python3 -I -B tools/publish-capacity.py acme/app --serve
```

Installation provisions a random 256-bit key, seals it in a separate
Secure Enclave vault under ~/.runski-discovery, and streams it directly
to gh for the repository secret RUNSKI_DISCOVERY_KEY. It refuses to
overwrite an existing secret. Each repository uses its own key. These
keys authenticate snapshots only. They cannot call the GitHub API.
Run install only from a trusted account with an unlocked hardware vault.
Never mount that account's home in a job. For rotation, stop the publisher
and back up the existing sealed state. Re-provision from a fresh coordinator
home after removing the old repository secret. Removing only the GitHub
secret and installing from the original home reuses the original key.

The default command prints unsigned counts for diagnosis. Use --publish
for one signed report or --serve to check every 15 seconds, refresh every
90 seconds and back off after failures. The publisher updates only the
RUNSKI_CAPACITY repository variable. It contains the private repository
name, a timestamp, aggregate idle Linux/macOS ARM64 Rust slot counts and
an HMAC. The [picker](../actions/pick-runner/README.md) validates all
fields, including the repository binding, label set and time. In auto
mode, absent, stale, invalid or insufficient capacity selects the configured
hosted fallback. A snapshot can be up to 180 seconds old and cannot reserve
a worker. If the coordinator is offline the last snapshot expires. Only use
the discovery key in a trusted selector job with no checkout. Anyone who
can change a trusted workflow or obtain the key could misstate capacity.
