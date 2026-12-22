# Disposable workers on one or more Macs

Run [fleet.py](../tools/fleet.py) on one trusted coordinator with Python 3.9+,
an authenticated GitHub CLI and, for remote workers, OpenSSH. The coordinator needs permission to
list and register runners on a single GitHub.com repository. Each SSH alias
must already identify a trusted Apple Silicon Mac with a verified host key,
batch login, and a compatible Runski binary at `~/.local/bin/runski` under a
dedicated non-root account for Linux guests. Check the prerequisites of
`runski linux` on every Linux worker host. For [macOS guests](MACOS-VM.md)
install the Tart supervisor on each host and use a separate pool with
`"platform": "macos"` and a digest-pinned image. The default is Linux.

To run all pools of one Mac from a single file, use [the Studio
guide](STUDIO.md). The same coordinator can also [include SSH pools in
live routing](STUDIO.md#share-work-with-other-macs).

To distribute one build output to fresh Linux test guests on a private
Thunderbolt network, see the experimental [artifact relay](RELAY.md).

## Run everything on one Mac

Use the [local fleet](../tools/fleet.py) on a trusted Apple Silicon Mac with
a signed-in operator, Command Line Tools and GitHub CLI access. A second
computer and an SSH connection to the coordinator are unnecessary. GitHub
queues the job. The guest runner connects outbound to GitHub. The operator
starts fresh VMs, publishes signed idle counts and cleans up after each job.

Install the [Linux worker](LINUX.md) at `~/.local/bin/runski`. For
[macOS jobs](MACOS-VM.md), also install the Tart supervisor and pinned
image. Keep the coordinator scripts and configuration outside the guests.
Use only trusted repositories and reviewed job sources. A guest can access
the network. Never share host directories, host credentials or a login
keychain with the guest.

Store one JSON file per pool under `~/.runski-fleet/apps` in a private
directory. Use the configuration below with a single host named `localhost`.
For example, replace the hosts array with
`[{"alias":"localhost","slots":2,"cpus":8,"memory":16}]`.
Make sure the idle target fits the slot count. The command-line flag
`--local` selects direct execution. Without it, even localhost uses SSH.

```bash
python3 -I -B tools/fleet.py ~/.runski-fleet/apps/build.json --local --check
python3 -I -B tools/fleet.py ~/.runski-fleet/apps/build.json --local --serve
```

The local fleet runs a supervisor with a minimal environment. Only a
short-lived registration token is passed on stdin. The coordinator checks
the supervisor's exit status and final cleanup marker and discards the
rest of its output. The same lease and expiry rules apply in both modes.

### Run at user login

Use the operator's macOS login keychain for GitHub CLI. Check authentication
and permissions under that account. Install `gh` and `runski` in
`~/.local/bin` and copy `fleet.py`, `publish-capacity.py` and
`local-agents.py` from this release into `~/.runski-fleet/apps`. Provision
[signed discovery](#signed-discovery-for-private-repositories) once per
repository first. Avoid running a manual fleet alongside these agents.

```bash
set -eu
umask 077
cd ~/.runski-fleet/apps
/usr/bin/python3 -I -B local-agents.py --output ../staged ./*.json
mkdir -p "$HOME/Library/LaunchAgents"
for file in ../staged/*.plist; do
  plutil -lint "$file"
  target="$HOME/Library/LaunchAgents/$(basename "$file")"
  test ! -e "$target"
  install -m 600 "$file" "$target"
  launchctl bootstrap "gui/$(id -u)" "$target"
done
```

The generator writes one LaunchAgent per pool and one publisher per
repository, with logs in `~/.runski-fleet/logs`. Add `--retire-expired` to
the generator to opt into [automatic replacement](#replace-idle-guests-automatically).
Add `--no-capacity` if no workflow uses the [runner picker](../actions/pick-runner/README.md).
Keep the host awake with the operator signed in. The agents can operate
with a locked screen if the login keychain and Secure Enclave remain available.

### Restart after a reboot

Add `--recover-after-reboot` to the generator for local pools on macOS.
For foreground operation, use
`python3 tools/fleet.py pool.json --local --serve --recover-after-reboot`.
The flag applies only to local serving pools.
The operator still needs to unlock FileVault and sign in after a restart.
The LaunchAgents start at login. They never store a login password or
change the Mac's security settings.

Enable this on a clean pool before its first start. The supervisor writes
a private boot marker that binds the pool to this Mac, repository and OS.
After a different boot on the same Mac it validates the old reservations
and renames them to `.prior`. Only an exact archived registration that
GitHub reports as offline, idle and on the expected platform is ignored
when starting replacements. The coordinator checks this on each inventory
refresh. Records from an earlier boot never authorize deleting a runner or
a disk image.

The same flag lets a Linux pool continue after its coordinator died, because
its guests keep running. The restarted pool stops the ones without a job. If
one still has a job, the pool ends and launchd starts it again 90 seconds
later. Each supervisor keeps its guest in a folder `/tmp/runski.*` with the
guest's name, and deletes that folder last. A guest counts as finished only
when no folder has its name.

A macOS guest that was interrupted on the same boot still needs [operator
review](#shutdown-and-recovery), and so does a Linux folder that stays.
The same applies to missing boot markers with outstanding leases, copied
state, uncertain timestamps and malformed records. When upgrading an
existing pool, drain its workers and reconcile old leases before first
enabling recovery. Preserve the boot marker and prior records across
reboots. A power loss can leave guest storage behind. Inspect each
abandoned VM separately before removing any files.

### Move a coordinator

1. Stage the new coordinator, validate the pool files and confirm GitHub
   access from the new login. Use the same repository and pool names.
2. Let existing jobs finish. Stop old pool agents when idle and reconcile
   their [leases](#shutdown-and-recovery). Never start competing coordinators
   or copy a hardware vault to a different machine.
3. Stop the old publisher. On the new Mac, run
   `runski discovery install --repo acme/app --replace-existing`.
   This updates the existing Actions secret in place. It uses the new
   coordinator's local sealed key, generating it if needed. To roll back,
   stop the new services and repeat the command on the original Mac with
   its original vault before restoring the old agents.
4. Start the new agents. Verify fresh timestamps, online slots, assignment
   of a real workflow and replacement workers after completion. During
   the transition, stale or mismatched snapshots select hosted fallback
   in workflows configured with the automatic picker. A workflow that
   has already selected a pool may wait for a matching runner.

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
including queue and execution. It defaults to 120. The limit also ends a job
that started late, so [replace idle guests automatically](#replace-idle-guests-automatically)
in a permanent pool. `profile` defaults to
`rust`. Choose `base` for the smaller toolset. The labels list is optional.
Linux pools may opt into [Rosetta for Linux](LINUX.md#build-amd64-images-on-apple-silicon)
with `"rosetta": true`. All hosts in that pool must have Rosetta installed.
The CLI sets the reserved `runski-rosetta` label automatically.
`"prepared": true` starts Linux guests in seconds from a
[prepared disk](LINUX.md#start-from-a-prepared-disk). `"warm"` adds a
[cache disk](STUDIO.md#keep-caches-between-jobs) to a prepared local pool.
To trial a worker build in one local pool, set `RUNSKI_BIN` for Linux or
`RUNSKI_MAC_WORKER` for macOS in that pool's operator environment to the
absolute path of a trusted CLI or supervisor script. The defaults are
`~/.local/bin/runski` and `~/.local/share/runski/macos-worker.sh`. Never
point them into a job workspace. Remote pools ignore these settings.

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

`--serve` targets `idle` available runners (default 1). The coordinator checks
GitHub every 15 seconds while provisioning or reconciling a pool. When all
local Linux slots are occupied and registered, it watches the supervisors
locally and refreshes the inventory every 60 seconds or on exit, whichever
comes first. A replacement still requires a clean VM teardown and a fresh
inventory showing that the old registration is gone. Once a worker is busy another can
boot, up to each host's slot limit. Starting, undiscovered and offline
workers count as occupied slots and pending idle capacity. An inventory
failure pauses launches. Failed provisioning backs off per slot, from
10 seconds up to 5 minutes. Each replacement has a fresh name and token.

Set `spare` for a pool whose guests have nearly as many CPUs as the Mac. While
one of its guests has a job, the pool then keeps only that many idle guests
and starts the others after the job. Otherwise the replacement boots just when
the job starts, and two such guests compete for the same cores. Without the
setting, a pool always keeps `idle` guests ready.
`spare` must be below `idle` to have an effect. With one job at a time, use
`"idle": 2, "spare": 1`.

Target the example pool with a job label shared by the two Macs:

```yaml
runs-on: [self-hosted, linux, ARM64, runski-linux, runski-rust, pool-rust]
```

The Linux runner also carries `runski-linux-arm64`. Each guest runs one
GitHub job, including any declared services, and owns its own Docker daemon.
A generic `self-hosted` job may still match. Limit this to trusted repositories.
Keep caches and artifacts scoped to compatible architectures and trust levels.
The coordinator pipes a short-lived registration token directly to the local
supervisor or over SSH to each remote Mac.
It forwards neither the SSH agent nor GitHub CLI credentials. Private
supervisor output is suppressed. The Linux supervisor must emit the final
cleanup acknowledgement `RUNSKI_LINUX_CLEAN=1`.

## Replace idle guests automatically

By default a guest runs until its lifetime ends, and its leftover runner on
GitHub needs an operator. A permanent pool can take care of both.

```bash
python3 tools/fleet.py ~/fleet.json --local --serve --retire-expired
```

This needs permission to remove repository runners.

- **Old guests.** A local pool replaces an idle guest after three quarters of
  its lifetime. A job that starts just before that still has the last quarter
  to finish. The new guest comes online first if a slot is free. Guests leave
  one at a time and only while the pool has no job. GitHub refuses to remove
  a runner that just received one, and that guest then stays.
- **Lost guests.** A guest whose runner stays offline for ten minutes is
  replaced the same way.
- **Leftover runners.** Every guest gets a random name that is never used
  again. Its `.retired` record exists only after the VM is confirmed gone.
  If GitHub still lists that exact name as offline and idle 15 seconds later,
  the pool removes that one runner and uses the slot again. This also works
  after a restart of the coordinator or an outage of GitHub.

A runner that is online, busy or under any other name is never removed.
The flag is unavailable with `--once` and cannot be enabled by the JSON file.

## Shutdown and recovery

Run one coordinator per pool. File locks are local. Different coordinator
accounts, aliases for the same Mac, or overlapping pools do not share a
physical capacity limit. Partition slots accordingly.

SIGINT, SIGHUP or SIGTERM stops launches and terminates local supervisors
or remote SSH connections. Interrupting
an active job may cancel it. A disconnected VM can still be running.
Local guests get 40 seconds, because launchd kills a service after 60.
The coordinator reserves each slot on disk before launching SSH. Any
unconfirmed shutdown leaves a private `~/.runski-fleet/<pool>.<id>.active`
file containing just the repository and SSH alias. Further starts for this
pool are blocked until reconciled. A registration under the same pool prefix
with no matching local record also blocks replenishment.

In `--serve` mode, confirmed VM cleanup renames the reservation to
`<pool>.<id>.retired`. GitHub can still list a registration, especially
if a worker timed out before receiving a job. Only that slot pauses, until
GitHub drops the runner or the pool [removes it](#replace-idle-guests-automatically).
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

If an SSH supervisor loses contact in a multi-host pool, the coordinator
stops launching new workers and lets the other supervisors finish. The
unconfirmed lease still blocks a restart. Idle guests can take until their
lifetime expires to exit.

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
to gh for the repository secret RUNSKI_DISCOVERY_KEY. By default, installation refuses to
overwrite an existing secret. Each repository uses its own key. These
keys authenticate snapshots only. They cannot call the GitHub API.
Run install only from a trusted account with an unlocked hardware vault.
Never mount that account's home in a job. For a [coordinator move](#move-a-coordinator),
use `--replace-existing` only after stopping the old publisher. This flag
requires an existing repository secret. Repeating the command on the same
host reuses its sealed key.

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
