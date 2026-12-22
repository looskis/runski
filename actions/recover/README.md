# Recover a disconnected Linux or macOS worker

This action requests **one GitHub Actions retry** when GitHub records
an interrupted Runski step and a runner communication failure. Use it
only for a private repository's repeatable test workflow. Never apply
this policy to a deployment, publish, migration, or external side effect.

## Configure the test workflow

Use a fixed revision of the
[shared Studio workflow](../../docs/STUDIO.md#use-it-from-a-workflow) and
name the calling job `Studio selective attempt`. This identifies opted-in
runs by their hosted waiting job. Continue to gate tests on required
upstream jobs. Use a per-run concurrency group on retries to avoid
displacing pending work for newer commits.

### Retrying the failed jobs only

The default `retry: full` reruns the entire workflow, including the wait
for the Studio. To preserve completed work, set `retry: failed`. GitHub
reruns failed jobs and their dependents. It reuses the outputs of successful
jobs, including the original route. A route names the attempt that owns it,
so retried jobs use hosted runners when each destination compares the two:

~~~yaml
runs-on: >-
  ${{ fromJSON(fromJSON(needs.route.outputs.routes || '{}').build == github.run_attempt &&
      '["self-hosted","Linux","ARM64","runski-linux-arm64","build"]' ||
      '["ubuntu-latest"]') }}
~~~

Callers of the older [Studio-first workflow](../../docs/QUEUE.md) get `true`
instead of an attempt. They need `github.run_attempt == '1'` in the calling
job's eligibility check and in every destination. Older workflows named
`Studio first attempt` always receive a full rerun, even when the controller
requests selective recovery.

Preserve the original matrix keys on partial retries. Use the actual
`runner.environment` and `runner.arch` for setup and downstream checks.
Verify that artifacts needed by dependent jobs remain available. Use full
reruns if the retry cannot safely rebuild or reuse those prerequisites.

## Install a separate hosted workflow

Commit this workflow to the default branch. Replace both the workflow
name and file name with those of the test workflow, and pin the action
to a reviewed commit. Keep the write token out of test jobs. The example
requires no checkout, artifacts, caches, PAT, or repository secrets.

~~~yaml
name: Recover after a lost Studio worker
on:
  workflow_run:
    workflows: [Test]
    types: [completed]

permissions: {}

jobs:
  recover:
    if: >-
      github.run_attempt == '1' &&
      github.event.workflow_run.conclusion == 'failure' &&
      github.event.workflow_run.run_attempt == 1 &&
      github.event.workflow_run.head_repository.id == github.event.repository.id &&
      (github.event.workflow_run.event == 'pull_request' ||
       github.event.workflow_run.event == 'workflow_dispatch')
    runs-on: ubuntu-latest
    timeout-minutes: 4
    concurrency:
      group: recover-test-${{ github.event.workflow_run.id }}
      cancel-in-progress: false
    permissions:
      actions: write
      checks: read
      contents: read
      pull-requests: read
    steps:
      - uses: looskis/runski/actions/recover@REVIEWED_SHA
        with:
          workflow: test.yml
          run-id: ${{ github.event.workflow_run.id }}
          retry: failed
~~~

Additional inputs are optional. Keep them literal in the trusted workflow.

- `pool-aliases` maps a pool name to its specific routing label, e.g.
  `{"native":"mac-vm"}`. By default the job must request the pool name.
  The job also needs the matching platform, ARM64 and Runski platform labels.
- `dependent-checks` maps the displayed name of a hosted result check to
  a list of prerequisite job names, e.g. `{"tests":["Build"]}`. Use it
  only for checks on `ubuntu-slim` or `ubuntu-latest` that fail a dedicated
  step named `Report failed prerequisite` when the named dependency fails.
  At least one specified prerequisite must have disconnected. Failure in
  any other step still blocks the retry.
- `allow-main-push: 'true'` permits a test-only push to `main` if the
  commit is still on that branch. Also allow that event in the controller's
  job condition. PR and manual run freshness checks remain unchanged.
- `hosted: 'true'` also covers GitHub's own runners. It retries a job when
  GitHub reports that it stopped, lost or never started the runner, or that
  it could not download a service container before the first step. Every
  failed job of the run must have such a cause. A run without a waiting job,
  for example after a manual switch to hosted runners, then qualifies too.

The controller reads GitHub metadata using the job token. It checks the
private repository identity, exact workflow path and ID, original attempt,
worker labels, interrupted step, and failure annotations. The branch or
open PR must still point to the original head. A previous failed step,
any unrelated failure, cancellation, timeout, fork, superseded commit,
ambiguous status or incomplete job inventory prevents recovery. An API
error leaves the original verdict intact. The POST is never retried if
its result is uncertain.

GitHub must finish the original run before the controller acts. A runner
that disappears while a job is still queued, or between steps without
a recorded interruption, may need a manual full rerun. Recovery uses the
original event and revision. The previous attempt remains visible in Actions.

Run the offline tests with `python3 -IB actions/recover/test_recover.py`.
