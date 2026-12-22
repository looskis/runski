# Choosing when to wait for a worker

To share one Mac between several repositories, use
[the Studio guide](STUDIO.md). Its workflow `studio-queue.yml` gets live
answers and replaces the scheduled rechecks on this page. The routers below
still work. Use them for independent pools, for pools spread over several
Macs, and for workflows that have not moved yet.

Use the [reusable router](../.github/workflows/route.yml) to decide whether a
short wait should reduce elapsed CI time. The caller supplies typical job
durations, in seconds, for a group of jobs that run in parallel. The Studio
publishes a signed estimate of the time remaining until each slot is idle.
The router compares the slowest parallel job under immediate dispatch with
the slowest job after each candidate delay, including the delay itself.
An idle Studio worker is preferred. If two jobs need one slot, the job with
the longer hosted duration gets priority.

## Operator setup

Use a private repository and its own discovery secret. Follow the
[local fleet guide](FLEET.md) to install the tools and provision the secret.
Use a recent Runski binary with `discovery sign-forecast`. Create an Actions
environment named `runski-routing` for the repository. Leave its secrets and
protection rules empty. The selector uses the environment only to read a
fresh variable, with deployment creation disabled.

Install `tools/publish-forecast.py` alongside `fleet.py`. Put all the
operator-owned pool configurations in one private directory and use a
private state directory. Files should have mode 0600 and directories 0700.
Keep the duration file outside the config glob. For example,
`{"build":320,"checks":45}` budgets 320 busy seconds for a worker from the
build pool. Add the publisher with the following flags when generating new
agents. For a fleet that is already running, install only the new forecast
plists after reviewing them.

```sh
cd ~/.runski-fleet/apps
/usr/bin/python3 -I -B local-agents.py --forecast --durations "$HOME/.runski-fleet/expected-seconds.json" \
  --recover-after-reboot --retire-expired --output ../staged ./*.json
```

The operator needs GitHub permission to read runner inventory and update the
environment variable `RUNSKI_FORECAST`. No operator credential is sent to CI.
The publisher verifies the repository, coordinator leases, platform, labels and
registration identities. A pool can use one local host or several SSH aliases.
Only leases with the exact repository and configured alias count. The publisher
checks each alias's slot limit before combining the estimates. It polls every
15 seconds and refreshes its report
at least every 45 seconds when healthy. Idle is zero. Positive values use
the observed job age and configured duration plus VM preparation, or the
remaining preparation time for an already booting slot. Missing or overdue
workers have an unknown ETA. Without a duration file, busy slots remain
unknown until replacement starts.

The report binds the canonical repository, timestamp and sorted pool
estimates to an HMAC generated using the coordinator's sealed key. A report
older than 75 seconds, a mismatched signature or a missing pool cannot
authorize a job. The original aggregate capacity publisher remains available
for older workflows. Include both publishers and all pools when budgeting
GitHub API calls.

## Workflow

Use a reviewed full commit in place of `REVIEWED_SHA`. Label the pool's
workers with a unique label and make the destination explicit in the
consuming workflow. The report contains no executable commands or labels
that become a runner target. Keep credentials out of checkout steps.

```yaml
jobs:
  route:
    if: >-
      github.event_name == 'pull_request' &&
      github.event.pull_request.head.repo.full_name == github.repository &&
      github.actor != 'dependabot[bot]' &&
      (vars.CI_PROVIDER || 'runski') == 'runski'
    permissions:
      contents: read
      actions: read
    uses: looskis/runski/.github/workflows/reserve.yml@REVIEWED_SHA
    with:
      group: builds
      plan: '{"test":{"pool":"build","studio":320,"hosted":700}}'
      max-wait: 180
    secrets:
      discovery-key: ${{ secrets.RUNSKI_DISCOVERY_KEY }}
  test:
    needs: route
    if: ${{ !cancelled() }}
    runs-on: ${{ fromJSON(fromJSON(needs.route.outputs.routes || '{}').test == true && '["self-hosted","Linux","ARM64","runski-rust","pool-build"]' || '["ubuntu-latest"]') }}
    steps:
      - run: echo "Selected worker $RUNNER_NAME"
```

A job may include a `pin` object with a repository-relative `path` and
`sha256`. The router verifies that exact file on the workflow SHA through
the GitHub Contents API. Mismatches and read errors keep the original runner.
No repository code executes during selection.

The router adds a 17-second reporting margin and budgets 12 seconds for the
second hosted job. It only waits for an estimated saving of at least 15
seconds. Set `max-wait` to zero for immediate dispatch, or up to 180 for a
single sleep. A fresh job then requires a strictly newer signed report and
admits only workers actually idle. If capacity never materializes, eligible
jobs retain their original runners. GitHub scheduling time is separate from
the sleep budget. The original `route.yml` works without reservations.
Short tasks can use equal duration
estimates to prefer idle slots without waiting.

## Studio-first queue

New callers should use [studio-queue.yml](STUDIO.md#use-it-from-a-workflow).

Use [studio-first.yml](../.github/workflows/studio-first.yml) to prefer
a complete allocation on the Studio even when GitHub has idle hosted
runners. It uses the same signed forecasts, input pins, short reservations
and optional job sharing as the reservation workflow. The existing
`reserve.yml` policy remains available for duration-based routing.

In the example above, change the reusable workflow and set these inputs.
Pin the reusable workflow to a reviewed commit. Configure the caller to
use its original runners when the route is missing.

```yaml
uses: looskis/runski/.github/workflows/studio-first.yml@REVIEWED_SHA
with:
  group: builds
  serial: true
  max-wait: ${{ vars.RUNSKI_MAX_WAIT_SECONDS || '600' }}
  plan: '{"test":{"pool":"build","studio":320,"hosted":700}}'
```

- **First capacity check.** Set `slim-initial: true` to run the first
  selector on GitHub's [single-CPU Linux runner](https://docs.github.com/en/actions/reference/runners/github-hosted-runners#single-cpu-runners).
  This can reduce dispatch time for short routing jobs. The default is
  `ubuntu-latest`. Pauses and later selectors always use `ubuntu-latest`
  so that a faster initial check does not move the post-build recheck
  ahead of the next published report. The caller's build runners, queue
  order, reservation protocol and wait budget are unchanged.
- **Confirm the Studio is online.** Set `require-new-report: true` to require
  a signed report created after the current run or rerun started. This covers
  shutdowns just after the coordinator reported idle workers. If the first
  valid report predates the attempt, the router allows one publisher cycle
  (up to 60 seconds within the existing wait budget) for another report.
  It releases the admission lock while waiting. Missing, expired, untrusted
  or unchanged reports select the caller's original runners. The default
  is `false`. A worker lost after assignment still requires a new run.
- **Ordering.** With `serial: true`, later attempts wait behind earlier
  active runs of the same caller workflow in the same repository. The
  selector orders by creation time and run ID. Explicit reruns use the
  attempt start time when available. The whole earlier workflow counts,
  including its final checks. A queued record inactive for at least an
  hour is ignored only after a fresh lookup confirms the same stale
  attempt with zero jobs. No run is cancelled or deleted. Use this on
  the main compute workflow.
  Different workflows and repositories can run concurrently unless they
  opt into the [shared turn](#one-build-host-across-repositories).
  New commits on one PR can still cancel superseded work when configured
  by the caller. Keep those cancellation groups separate from the short
  admission lock.
- **Independent jobs.** Leave `serial` off for other workflows. They
  prefer their own idle pools and wait for capacity independently. Name
  the same admission group in workflows sharing any worker pool.
- **Disposable workers.** For a serial workflow with one active worker,
  set `handoff-seconds: '26'` to allow a replacement to register and the
  publisher to refresh its signed report. Choose a value from 0 to 60
  based on the observed time from workflow completion to publication.
  The default of zero preserves the periodic recheck policy.
  When enabled, the waiting job keeps checking its predecessor outside
  the admission lock, within the original wait budget. Once the run
  completes, only the unused part of the handoff interval remains.
  A later rerun releases the waiter to rescan the queue. With no earlier
  workflow, there is no extra delay. The next selector still verifies
  order, signed idle capacity and reservations. A slow replacement can
  require another pass.
- **Worker allocation.** By default the planner requires idle slots for
  every compatible job in the plan. A reviewed pair can run together on one
  guest when necessary. A changed input pin continues to select the
  original runner for that job. A count of zero seconds in a valid
  report is the only positive evidence of an idle slot.
- **Short companion jobs.** In a Studio-first plan, set `"wait": false`
  on a job that should use a spare idle slot or start on its original
  runner alongside the main job. For example, a lint job can use
  `{"pool":"checks","studio":12,"hosted":40,"wait":false}`.
  The planner reserves required slots first, then gives spare slots to
  companions in descending order of hosted duration. Both jobs still run.
  Keep both members of a shared pair on the default wait policy.
- **Wait budget.** The default is 600 seconds from the start of the run.
  Set a decimal value from 0 through 600 in the caller's repository
  variable. Zero disables waiting and tries the current allocation once.
  The selector makes at most six attempts, each with a new environment
  report. A wait job releases the admission lock, polls a predecessor
  every 15 seconds and can wake early. Its only token permission is
  Actions read. Waiting uses GitHub-hosted minutes. Neither GitHub's
  dispatch overhead nor the time a job spends queued after assignment
  is under the selector's control.
- **Early recheck.** If a known busy estimate exceeds both 135 seconds
  and the longest required job's Studio duration plus 17 seconds, the
  first two waits are capped at 60 and 75 seconds respectively. The
  second also accounts for time spent starting the hosted jobs. A known
  short wait can trigger a first recheck after just 25 seconds. The
  selector leaves time for dispatch before the final deadline. This
  helps when a pool's forecast overestimates a shorter build. It can
  spend one retry earlier and leave a longer wait later in a busy queue.
  Every admission still requires a fresh signed report and reservation.
- **Fallback.** A stale or invalid report, an unsupported configuration,
  or an API error that persists after retries sends work to the caller's
  original runners. Capacity forecasts are never used as promises that
  a guest will come online. At the wait limit, work can proceed on
  hosted runners even if another Studio run is still active.

The operator does not need a second coordinator or new credentials.
Existing signed forecast publishers work unchanged. The scheduler never
changes CPU affinity or allocates dedicated physical cores. Worker vCPU
limits describe how much of the host a guest can use. Independent guests,
the host operating system and other workloads still share the CPU.

## One build host across repositories

Set `shared-turn: true` on a `studio-first.yml` caller for each heavy
workflow that uses the same physical host. The Mac then serves one of these
runs at a time. Jobs within the run still work in parallel. The
[Studio coordinator](STUDIO.md#how-it-works) answers these callers through the
environment variable `RUNSKI_TURN` and serves them in one queue with callers
of `studio-queue.yml`, so repositories can move one after the other.

~~~yaml
shared-turn: true
max-wait: '600'
~~~

These callers never say how many workers they take. The coordinator keeps
their turn until the run ends. List every job that could use the Mac, with
its exact displayed name and its hosted label, to free the Mac as soon as
GitHub confirms that all of them run elsewhere.

~~~json
{
  "example/client": {
    "workflow": "source-checks.yml",
    "seconds": 220,
    "hosted-jobs": {"build": "ubuntu-latest", "mac": "macos-15"}
  }
}
~~~

A missing, repeated or self-hosted job in that list keeps the turn. Remove
`hosted-jobs` once the caller uses `studio-queue.yml`.

## Coordinate competing workflows

Use [reserve.yml](../.github/workflows/reserve.yml) when multiple pull
requests share a pool. It uses the same forecasts and timing model as
`route.yml`. Give every workflow targeting the same workers the same
`group` string, even on different branches. Give unrelated pools different
groups so they can make decisions in parallel.

GitHub serializes the hosted selector and its optional recheck with
[concurrency queues](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#concurrency).
The lock ends before downstream compute. Time waiting for GitHub to start
the selector is additional to `max-wait`. The queue uses `queue: max` so
new runs can wait behind one another. GitHub accepts this syntax even
though actionlint 1.7.12 does not yet recognize that field.

Each positive decision creates a small Actions artifact with a signed
receipt in its name. Only pool counts, workflow identity, timestamp and
authentication tag are encoded. No build data is uploaded in this step.
The selector needs `actions: read` to check the repository artifact list.
It confirms its own receipt before releasing any self-hosted decisions.
A failed upload, invalid forecast, unreadable inventory or unconfirmed
reservation yields the original job runners. The selector never checks
out or executes the calling repository's code.

The next selector deducts holds from reported idle counts for 75 seconds.
The receipt bridges the gap between a routing decision and the operator
seeing the new job. A fresh report can already reflect some of the claimed
workers, so this can temporarily undercount available capacity. Cancellation
does not require a cleanup job. Holds expire even if an artifact remains
for its one-day retention. The inventory scan is bounded to three pages.
For a large history it requires descending IDs and a tail of at least 20
entries older than five minutes, or the end of the listing.
If the first page has fewer entries than the reported count requires,
the selector can use the same old-tail rule only after a second request
for exactly that many entries returns a full, identical first page with
the same total. A changed inventory, a missing recent entry on recheck,
or an incomplete later page still sends the job to its original runner.

Reservations cover cooperating workflows in one repository. Other workflows
can still use the same labels directly. A hold protects a count of interchangeable workers. A replacement VM can satisfy the same labels.
GitHub controls final assignment, and delays beyond the hold window can
still cause queueing. Keep the fallback path and protect the selector key.

### Fit two jobs on one worker

The optional `share` input lets the scheduler compare separate jobs with
one explicitly supported pair on the same pool. Supply the paired runtime
in seconds and pin the inputs that make the combined command safe.

```yaml
with:
  group: builds
  plan: |
    {
      "test":  {"pool":"build","studio":300,"hosted":900},
      "image": {"pool":"build","studio":260,"hosted":660},
      "lint":  {"pool":"build","studio":190,"hosted":610}
    }
  share: |
    {
      "job":"lint", "with":"image", "seconds":325,
      "pins":{"scripts/check.sh":"REVIEWED_SHA256"}
    }
```

When both jobs are admitted together, `routes.shared` is true and the
pair consumes one slot. With ample capacity, the router prefers independent
workers on a tie. If an input changed or a job failed its normal pin,
pairing is disabled. The caller must implement both paths. For a combined
image and lint job, use the [image action](../accelerators/image/README.md)
with `parallel-lint` and require the explicit `lint-passed` output along
with image job success. A skipped standalone job alone is never proof.

Use `python3 -B -m unittest discover -s actions/queue` and
`python3 -I -B Tests/CLI/forecast-test.py` to test the scheduler offline.
