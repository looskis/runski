# One Mac for the CI of several repositories

A fast Mac can run the heavy CI jobs of several private repositories. Every
job gets a new virtual machine, and the jobs of one run work in parallel.
Runs take turns, or share the Mac when it has enough cores for them. Runs
that wait know how long the Mac stays busy, so each of them picks whatever
finishes first: the Mac, or GitHub's own runners. When the Mac is off, runs
use GitHub within seconds.

One reviewed file describes the whole setup. Installing it, updating it,
going back and moving to another Mac are each one command.

## Install

Use an Apple Silicon Mac with a signed-in operator account, Apple's Command
Line Tools and GitHub CLI. The account needs admin access to each repository,
because it registers runners and writes one Actions secret.

```bash
gh auth login
git clone https://github.com/looskis/runski ~/studio/runski
cd ~/studio/runski
git checkout REVIEWED_TAG
python3 tools/studio.py check ~/studio/studio.json     # changes nothing
python3 tools/studio.py install ~/studio/studio.json
```

`check` lists what would change and what this Mac still needs. `install`
builds Runski, creates a signing key for each repository, prepares the guest
disks, starts the services and waits until every pool is online. A macOS pool
also needs a large image. Its first download can take an hour.

You can run every command over SSH. `install`, `restore` and `remove` repeat
themselves in the Mac's desktop session, because only that session can open
the Keychain with the GitHub sign-in. Someone has to be signed in there. The
screen can be locked.

## The file

Keep `studio.json` in a private repository. It contains no secrets.

```json
{
  "pools": [
    {"repository": "example/api", "pool": "api-ci", "profile": "web", "labels": ["api-ci"],
     "idle": 3, "lifetime": 720, "prepared": true,
     "hosts": [{"alias": "localhost", "slots": 6, "cpus": 12, "memory": 24}]},
    {"repository": "example/client", "pool": "client-ci", "profile": "rust", "labels": ["client-ci"],
     "idle": 1, "lifetime": 720, "prepared": true,
     "hosts": [{"alias": "localhost", "slots": 2, "cpus": 30, "memory": 96}]}
  ],
  "turns": {
    "example/api": {"workflow": "test.yml", "seconds": 300, "cores": 12},
    "example/client": {"workflow": "ci.yml", "seconds": 240, "also": ["docs.yml"]}
  }
}
```

| Field | Meaning |
| --- | --- |
| `pools` | [Pool settings](FLEET.md#configuration), each with one host named `localhost`. |
| `remote-pools` | Optional [SSH pools](#share-work-with-other-macs) run separately by the same operator. The Studio reports their capacity. |
| `turns` | The heavy workflow of each repository, with its typical seconds on the Mac. Runs start in the order they were created. |
| `cores` | Cores that one of these runs keeps busy on average. Runs work at the same time while their sum fits on the Mac. Without this number, a run has the Mac to itself. |
| `also` | Small workflows. They never wait for a turn and take workers that are idle anyway. |
| `forecasts` | `true` also publishes the reports that the [older routers](QUEUE.md) read. |
| `seconds` | Typical job seconds for each pool. Only those reports use it. |
| `prewarm-macos` | A macOS pool that prepares its next guest [while a job runs](PREPARED-MAC.md#optional-standby-for-a-single-job-slot). |

Set `idle` to the number of workers that one run needs, and `slots` to twice
that. The next run's machines then start while the current run still works.
If one guest can use most of the cores, set `idle` to one more than a run needs
and [`spare`](FLEET.md) to 1. The next run then takes the extra guest, and the
replacements boot after the job and not beside it.
A guest's CPUs and memory are limits, not reservations, so pools may add up
to more than the Mac has.

Leave out `cores` at first. Later, watch a few runs in Activity Monitor. Many
test jobs mostly wait for a database or a disk, so two such runs side by side
take hardly longer than one. A build that uses every core is better off alone.

## Share work with other Macs

Keep a build pool on the Studio. Give independent jobs such as lint or
image builds a second pool of disposable Linux guests on other Macs.
Add this array to the Studio file alongside `pools`. The repository must
already have a local pool.

```json
{
  "remote-pools": [
    {"repository": "example/api", "pool": "satellites", "labels": ["satellites"],
     "profile": "rust", "prepared": true, "idle": 2,
     "hosts": [{"alias": "mini-a", "slots": 1, "cpus": 8, "memory": 10},
               {"alias": "mini-b", "slots": 1, "cpus": 8, "memory": 10}]}
  ]
}
```

1. Follow the [remote fleet prerequisites](FLEET.md). Set the login user
   and address for each SSH alias on the Studio. Verify host keys first.
   Install the same worker build under each login. Choose CPU and memory
   limits that leave room for macOS. Each host prepares its own guest disk.
2. Save the object inside the array as a private `satellites.json` file.
   Run the SSH supervisor on the Studio as the same operator. It must use
   the same `~/.runski-fleet` directory as the publisher. For a trial use
   `--once` in place of `--serve` and dispatch one job per slot.

   ```bash
   python3 -IB tools/fleet.py ~/studio/satellites.json --check
   python3 -IB tools/fleet.py ~/studio/satellites.json --serve --retire-expired
   ```

3. Check and install the Studio file. The coordinator reads both pools for
   live turns and forecasts. It never installs, drains, restarts or cleans
   up the SSH workers. Keep the SSH supervisor running independently.
4. Give each remote job a plan entry like
   `{"pool":"satellites","studio":180,"hosted":400,"wait":false}`.
   When selected, target
   `[self-hosted, Linux, ARM64, runski-linux-arm64, runski-rust, satellites]`.
   With `wait: false` a missing slot sends that job to its hosted fallback.
   Keep the main build in a required pool. The Studio's CPU budget still
   controls simultaneous runs. Count only work on the Studio in `cores`.

Use a unique pool name as the sole extra label of a remote pool. Keep the
same name out of local labels. Each pool supports up to 64 slots. A single
host cannot use another host's spare slots. A job still runs inside one VM,
including any local test partitions. Only pool counts reach the workflow.

To withdraw a pool, remove its routes first, let assigned jobs finish,
then [stop its SSH supervisor and reconcile leases](FLEET.md#shutdown-and-recovery).
Remove the entry from `remote-pools` and reinstall. Never reuse the name
of an unfinished SSH pool for local guests.

## Use it from a workflow

Give the first job this exact name. The Mac looks for it.

```yaml
jobs:
  route:
    name: Studio selective attempt
    uses: looskis/runski/.github/workflows/studio-queue.yml@REVIEWED_SHA
    permissions:
      contents: read
    with:
      plan: >-
        {"test":{"pool":"api-ci","studio":200,"hosted":900},
         "lint":{"pool":"api-ci","studio":60,"hosted":150,"wait":false}}
    secrets:
      discovery-key: ${{ secrets.RUNSKI_DISCOVERY_KEY }}
  test:
    needs: route
    if: ${{ !cancelled() }}
    runs-on: >-
      ${{ fromJSON(fromJSON(needs.route.outputs.routes || '{}').test == github.run_attempt &&
          '["self-hosted","Linux","ARM64","runski-linux-arm64","api-ci"]' || '["ubuntu-latest"]') }}
```

`studio` and `hosted` are typical seconds of that job in each place. The
waiting job compares the slowest hosted job with the remaining wait plus the
slowest job on the Mac. It goes to GitHub as soon as the Mac would not save
at least 20 seconds. That is why honest numbers matter more than exact ones.

A route contains the number of the attempt that owns it. "Re-run all jobs"
asks the Mac again. "Re-run failed jobs" uses GitHub, since the old workers
are gone by then.

Optional parts of a plan:

* `"wait": false` marks a short job that takes a spare worker or else runs
  on GitHub. It never holds up the others.
* `"pin": {"path": "Dockerfile", "sha256": "..."}` keeps a job on GitHub while
  that file differs from the version you prepared the Mac for. The run shows
  a warning that names the file.
* `share` lets [two jobs use one worker](QUEUE.md#fit-two-jobs-on-one-worker).

Every run shows one line about where its jobs went and why.

| Message | Meaning |
| --- | --- |
| Studio after 12s: lint, test. | The jobs run on the Mac. |
| The Studio is offline. | The Mac has not reported for 150 seconds. |
| The Studio is busy for about 400s more, after 0s in the queue. | GitHub finishes first. |
| No answer from the Studio after 45s. | The Mac is online but does not know this run. Check `turns`. |
| The Studio has too few idle workers. | A pool did not replace its workers in time. Check `status`. |

## Every day

```bash
python3 tools/studio.py status        # services, queue, last turns, pools, caches
python3 tools/studio.py pause 90      # hold new runs for 90 minutes
python3 tools/studio.py resume
```

`pause` never stops a run that already has its workers. New runs wait for the
pause to end when that is worthwhile, and use GitHub otherwise.

To update, check out a newer reviewed commit or edit the file, then run
`install` again. It prepares everything first and moves only the services
that changed. Each pool finishes its jobs before it moves. GitHub refuses to
remove a runner that has a job, so nothing is interrupted.

```bash
python3 tools/studio.py restore               # list installed versions
python3 tools/studio.py restore 1a2b3c4d5e6f   # go back to one
```

Each version is a complete copy in `~/.local/share/runski/releases`.

After a restart, the services start when the operator signs in. A Mac with
FileVault stays offline until then, and runs use GitHub meanwhile. Run
`sudo pmset -a autorestart 1` once so the Mac also turns on after a power cut.
A service that dies starts again within 90 seconds. A Linux pool first lets
the jobs of its earlier guests finish.

## Move to another Mac

1. On the old Mac, run `python3 tools/studio.py remove`. It finishes the
   running jobs and stops all services. New runs use GitHub from then on.
2. On the new Mac, follow [Install](#install) with the same `studio.json`,
   and add `--take-over` to `install`. This replaces the signing keys, so the
   old Mac cannot answer runs any more.
3. On the old Mac, run `python3 tools/studio.py remove --erase` and
   `gh auth logout` before you give it away. This deletes keys, caches and
   every installed version.

If the old Mac is already gone, skip its steps. `--take-over` removes the
offline workers it left behind. It refuses to continue while another Mac
still serves the same pools, so two Macs can never mix their turns.

Workflows stay as they are. Adjust CPUs, memory and slots in the file if the
new Mac is smaller. `check` reports a pool that does not fit.

## Keep caches between jobs

A new guest starts without the packages of the last one. A pool can keep one
cache disk and give every guest its own instant copy.

```json
{"pool": "api-ci", "prepared": true,
 "warm": {"disk": 60, "workflow": ".github/workflows/warm.yml", "branch": "main"}}
```

Guests find the folder in `$RUNSKI_WARM`. It is on the same volume as the
workspace, so a job can move a large folder into place at once. The disk also
keeps `~/.cache`, tools from the `actions/setup-*` actions, and Docker images
and build layers.

Changes disappear with the guest, unless a job asks to keep them:

```yaml
- run: echo "$GITHUB_RUN_ID $GITHUB_RUN_ATTEMPT" > "$RUNSKI_WARM/.offer"
```

The Mac checks with GitHub before it keeps that disk. Only a successful job
of the named workflow, on the named branch and not from a pull request, can
replace the pool's copy. A pull request can read the cache but never change
it for anyone else. Do not store credentials there, such as the token that
`actions/checkout` leaves in `.git/config`.

Run that workflow after changes to a lockfile and once a day. List it under
`also` in the file, and give its job a route like any other. Idle guests that
still have the old copy leave as soon as their replacements are online. The
job should start from an empty folder now and then, so old files do not pile
up.

## How it works

One [coordinator](../tools/shared-turn.py) on the Mac looks at the active runs
of all repositories every four seconds. It starts the oldest waiting run as
soon as the Mac has enough free cores for it. Nobody overtakes that run, so
one that needs the whole Mac gets it soon. The others learn when they can
start, based on recent runs. Two runs of the same repository use the same
pools, so the second one starts once every job of the first has its worker.

An answer is a signed Git reference below `refs/runski/turn/` in the
run's own repository. It names no secrets, expires after 90 seconds and is
deleted afterwards. Such references start no workflows and do not appear as
branches or tags.

The waiting job runs on GitHub's smallest runner and reads the answer with
its own read-only token. It uses the repository's key to check the signature.
It takes no code from the pull request. The Mac needs no open port, and no
GitHub credential ever enters a guest or a workflow.

A turn ends when the run's last job on the Mac is done, even if its hosted
jobs continue. Jobs on other self-hosted machines count as hosted here, as long
as they ask for a label that none of the Mac's pools has. A run that does not use its turn within three minutes loses it.

Another service keeps [every action that the workflows use](LINUX.md#actions-and-images-that-are-already-there),
so a job starts its own steps right away.

Test the whole system offline with the files in `Tests/CLI`,
`python3 -I -B actions/turn/test_turn.py` and
`python3 -B -m unittest discover -s actions/queue`.
