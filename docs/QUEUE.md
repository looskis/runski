# Choosing when to wait for a worker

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
The publisher verifies the repository, local leases, platform, labels and
registration identities. It polls every 15 seconds and refreshes its report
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
    uses: looskis/runski/.github/workflows/route.yml@REVIEWED_SHA
    with:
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
the sleep budget. Forecasts are estimates and do not reserve a registration.
Simultaneous workflow runs may still race for a worker. GitHub controls
queueing once a job is assigned a target. Short tasks can use equal duration
estimates to prefer idle slots without waiting.

Run `python3 -I -B actions/queue/test_plan.py` and
`python3 -I -B Tests/CLI/forecast-test.py` for offline coverage.
