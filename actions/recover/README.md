# Recover a disconnected Linux worker

This action requests **one full GitHub Actions rerun** when GitHub records
an interrupted Runski step and a runner communication failure. Use it
only for a private repository's repeatable test workflow. Never apply
this policy to a deployment, publish, migration, or external side effect.

## Configure the test workflow

Use a fixed revision of the [Studio-first workflow](../../docs/QUEUE.md).
Set the calling job's name to `Studio first attempt` and include
`github.run_attempt == '1'` in its existing eligibility check. This
identifies opted-in runs by their hosted selector job and skips the
selector on a full rerun. Make sure workloads use their normal hosted
matrix when selection is skipped. Continue to gate tests on required
upstream jobs. Use a per-run concurrency group on retries to avoid
displacing pending work for newer commits.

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
~~~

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
a recorded interruption, may need a manual full rerun. Recovery starts
from scratch on the original event and revision. The previous attempt
remains visible in Actions. A partial retry may reuse old routing outputs,
so choose **Re-run all jobs** for manual recovery.

Run the offline tests with `python3 -IB actions/recover/test_recover.py`.
